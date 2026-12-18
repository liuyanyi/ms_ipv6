"""Human-readable CLI output. Keep redirected reports machine-readable."""

import json
import sys
from collections.abc import Iterable

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text


def console(*, stderr: bool = False) -> Console:
    """Treat repository names, paths, and command arguments as literal text."""
    stream = sys.stderr if stderr else sys.stdout
    return Console(
        file=stream,
        # FORCE_COLOR must not change a redirected report from JSON to a table.
        force_terminal=None if stream.isatty() else False,
        highlight=False,
        markup=False,
        emoji=False,
    )


def plan_rows(
    out: Console,
    columns: tuple[str, ...],
    rows: Iterable[tuple[object, ...]],
    *,
    min_width: int | None = None,
) -> None:
    """Show full paths in a terminal, and keep the existing tab-separated rows on pipes."""
    if not out.is_terminal:
        for row in rows:
            print(*row, sep="\t", file=out.file)
        return
    if out.width < (min_width or 12 * len(columns) + 8):
        out.print("  ".join(columns), style="bold cyan")
        for row in rows:
            out.print("  ".join(str(x) for x in row if x != ""))
        return
    table = Table(
        box=box.SIMPLE, padding=(0, 1), pad_edge=False, header_style="bold cyan"
    )
    for column in columns:
        table.add_column(
            column, overflow="fold", justify="right" if column == "字节" else "left"
        )
    for row in rows:
        table.add_row(*(Text(str(value)) for value in row))
    out.print(table)


def _size(size: int) -> str:
    for power, unit in ((4, "TiB"), (3, "GiB"), (2, "MiB"), (1, "KiB")):
        if size >= 1024**power:
            return f"{size / 1024**power:.2f} {unit}"
    return f"{size} B"


def show_branch_plan(plan: dict, *, verbose: bool) -> None:
    """Display mappings and source sizes without opening a target repository."""
    out = console()
    summary = plan["summary"]
    out.print("sync", plan["plan_id"], "v4", style="bold cyan", soft_wrap=True)
    out.print(plan["source"]["uri"], plan["source"]["site"], soft_wrap=True)
    out.print("范围", json.dumps(plan["scope"], ensure_ascii=False), soft_wrap=True)
    plan_rows(
        out,
        ("HF 分支", "MS 分支", "源提交", "文件", "LFS", "大小", "许可"),
        (
            (
                b["source_branch"],
                b["target_branch"],
                b["commit"][:12] if out.is_terminal else b["commit"],
                b["summary"]["files"],
                sum(f["source"]["storage"] == "lfs" for f in b["files"]),
                _size(b["summary"]["logical_bytes"])
                if out.is_terminal
                else b["summary"]["logical_bytes"],
                b["license"] or "未识别",
            )
            for b in plan["branches"]
        ),
        min_width=76,
    )
    out.print(
        f"{summary['branches']} 个分支，{summary['files']} 个文件，共 {summary['logical_bytes']:,} 字节。"
        f"首轮读取上界 {summary['read_upper_bytes']:,} 字节。"
    )
    out.print(
        "建仓许可", plan["license"] or "分支许可不一致或未识别，建仓时需指定 --license"
    )
    out.print("正式同步将按表中映射写入，中国站会创建缺失分支。先用 --dry-run 核对。")
    if verbose:
        for branch in plan["branches"]:
            out.print(
                branch["source_branch"],
                "→",
                branch["target_branch"],
                branch["commit"],
                style="bold cyan",
            )
            plan_rows(
                out,
                ("传输", "HF 存储", "字节", "路径"),
                (
                    (
                        r["transfer"],
                        r["source"]["storage"],
                        r["source"]["size"],
                        r["path"],
                    )
                    for r in branch["files"]
                ),
            )


def show_download_preview(result: dict, *, verbose: bool) -> None:
    """Report planned local actions without exposing signed download URLs."""
    out = console()
    if not out.is_terminal:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    summary = result["summary"]
    out.print("离线预演 · 只检查本地路径和大小，未校验内容", style="bold cyan")
    out.print(
        result["source"] or "-", result["revision"] or "-", "→", result["local_dir"]
    )
    if result["commit"]:
        out.print("固定提交", result["commit"])
    out.print(
        f"DOWNLOAD {summary['download']}   OVERWRITE {summary['overwrite']}   "
        f"SKIP {summary['skip']}   BLOCKED {summary['blocked']}"
    )
    out.print(
        f"需下载 {_size(summary['known_download_bytes'])}，另有 {summary['unknown_download_sizes']} 个文件大小未知（不含重试）。"
    )
    rows = result["files"]
    if not verbose and len(rows) > 12:
        rows = [r for r in rows if r["reason"]]
        out.print("仅列出需核对的路径。加 -v 查看全部文件。", style="dim")
    if rows:
        plan_rows(
            out,
            ("动作", "计划字节", "本地字节", "路径与原因"),
            (
                (
                    r["action"],
                    r["size"] if r["size"] is not None else "?",
                    r["local_size"] if r["local_size"] is not None else "-",
                    (r["path"] + "  " + r["reason"]).rstrip(),
                )
                for r in rows
            ),
        )
    for warning in result["warnings"]:
        out.print(warning, style="yellow")


def _actions(out: Console, files: list[dict]) -> None:
    styles = {
        "CREATE": "green",
        "UPDATE": "cyan",
        "SKIP": "dim",
        "BLOCKED": "bold red",
        "CONFLICT": "bold red",
        "EXTRA": "yellow",
    }
    table = Table(box=box.SIMPLE, padding=(0, 1), pad_edge=False)
    table.add_column("动作", no_wrap=True)
    table.add_column("传输", no_wrap=True)
    table.add_column("大小", justify="right", no_wrap=True)
    table.add_column("路径与原因", overflow="fold")
    for row in files:
        action = Text(row["publish"], style=styles[row["publish"]])
        transfer = row["transfer"] or "-"
        size = _size(row["size"])
        if out.width < 64:
            out.print(action, transfer, size)
            out.print(row["path"])
            out.print(row["reason"], style="dim")
        else:
            path = Text(row["path"])
            path.append("  " + row["reason"], style="dim")
            table.add_row(action, transfer, size, path)
    if table.row_count:
        out.print(table)


def show_preview(result: dict, *, verbose: bool) -> None:
    """Display a decision summary at a terminal, or the full JSON on a pipe."""
    out = console()
    if not out.is_terminal:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    source, target = result["source"], result["target"]
    summary, baseline = result["summary"], result["baseline"]
    out.print("只读预演 · 未写入目标，未读取模型正文", style="bold cyan")
    out.print("HF", source["uri"], source["revision"] or "default", source["commit"])
    out.print("MS", target["uri"], target["branch"], target["visibility"])
    if result["create_private"]:
        out.print("待建私有仓 · 许可", result["license"])
    if result["create_branch"]:
        out.print("待新建 MS 分支", target["branch"], style="bold yellow")
    elif not result["create_private"]:
        out.print("目标提交", target["commit"])
    out.print("同源基线", baseline["source_commit"] if baseline else "无")
    if result["resume"]:
        out.print("恢复预演 · 锁 ID", result["lock"]["run_id"], style="bold yellow")
        out.print(f"已提交 {result['committed_batches']} 批，以下仅估算剩余读取量。")
    out.print(
        f"CREATE {summary['create']}   UPDATE {summary['update']}   SKIP {summary['skip']}   "
        f"内容提交 {summary['batches']} 批"
    )
    out.print(
        f"CONFLICT {summary['conflicts']}   BLOCKED {summary['blocked']}   "
        f"EXTRA {summary['extra']}   执行时核对 {summary['require_match']}"
    )
    out.print(
        f"HF 首轮必读 {_size(summary['required_read_bytes'])}   "
        f"LFS 待协商 {_size(summary['pending_lfs_bytes'])}   "
        f"读取上限 {_size(summary['read_upper_bytes'])}（不含重试）"
    )
    if result["transfer_budget"] is not None:
        status = {
            "sufficient": "可覆盖首轮上界",
            "insufficient": "不足以覆盖必读量",
            "uncertain": "需复用部分 LFS 对象",
        }[result["budget_status"]]
        out.print(
            f"预算 {result['transfer_budget']:,} 字节（含重试），"
            f"首轮需 {summary['required_read_bytes']:,} 至 {summary['read_upper_bytes']:,} 字节。"
            + status,
            style="green" if result["budget_status"] == "sufficient" else "yellow",
        )
    files = result["files"]
    if not verbose and len(files) > 12:
        files = [
            r
            for r in files
            if r["publish"] in ("CONFLICT", "BLOCKED", "EXTRA")
            or r.get("require_match")
        ]
        out.print("仅列出需核对的路径。加 -v 查看全部文件。", style="dim")
    _actions(out, files)
    for warning in result["warnings"]:
        out.print(warning, style="yellow")
    for issue in result["issues"]:
        out.print(issue, style="bold red")
    if result["ready"] and result["budget_status"] != "uncertain":
        out.print("元数据检查通过。执行时会重新检查目标。", style="green")


def _branch_label(row: dict) -> str:
    return f"{row['source_branch']} → {row['target_branch']}"


def _branch_preview(out: Console, report: dict, verbose: bool) -> None:
    out.print("多分支只读预演 · 未建仓、建分支或接管锁", style="bold cyan")
    if report["create_private"]:
        out.print("待建私有仓 · 许可", report["license"], style="yellow")
    rows = []
    for item in report["branches"]:
        s = item["summary"]
        if item["resume"]:
            state = "待恢复"
        elif item["replay"]:
            state = "已完成"
        elif item["create_branch"]:
            state = "待新建分支"
        else:
            state = "新仓默认分支" if item["create_private"] else "已存在"
        rows.append(
            (
                _branch_label(item),
                state,
                s["create"],
                s["update"],
                s["skip"],
                s["conflicts"],
                s["blocked"],
                s["extra"],
                s["batches"],
            )
        )
    if out.width < 100:
        plan_rows(
            out,
            ("HF → MS", "目标状态", "新增/更新/跳过", "冲突/阻断/独有", "批次"),
            (
                (
                    r[0],
                    r[1],
                    "/".join(map(str, r[2:5])),
                    "/".join(map(str, r[5:8])),
                    r[8],
                )
                for r in rows
            ),
            min_width=72,
        )
    else:
        plan_rows(
            out,
            (
                "HF → MS",
                "目标状态",
                "新增",
                "更新",
                "跳过",
                "冲突",
                "阻断",
                "独有",
                "批次",
            ),
            rows,
            min_width=100,
        )
    totals = report["summary"]
    out.print(
        f"HF 首轮必读 {_size(totals['required_read_bytes'])}   LFS 待协商 {_size(totals['pending_lfs_bytes'])}   读取上界 {_size(totals['read_upper_bytes'])}（不含重试）"
    )
    if report["transfer_budget"] is not None:
        out.print(f"全分支共享预算 {report['transfer_budget']:,} 字节，包含重试。")
    warnings: dict[str, list[str]] = {}
    for item in report["branches"]:
        for warning in item["warnings"]:
            warnings.setdefault(warning, []).append(item["source_branch"])
        files = [
            row
            for row in item["files"]
            if verbose
            or row["publish"] in ("CONFLICT", "BLOCKED", "EXTRA")
            or row.get("require_match")
        ]
        if files or item["lock"]:
            out.print(_branch_label(item), style="bold cyan")
            if item["lock"]:
                out.print("锁 ID", item["lock"]["run_id"])
            if files:
                _actions(out, files)
    for warning, branches in warnings.items():
        if len(branches) < len(report["branches"]):
            out.print("、".join(branches), warning, style="yellow")
        else:
            out.print(warning, style="yellow")
    for warning in report["warnings"]:
        out.print(warning, style="yellow")
    for issue in report["issues"]:
        out.print(issue, style="bold red")
    if report["ready"]:
        out.print("预检通过。正式同步时再次核对各分支。", style="green")


def show_branch_interruption(out: Console, report: dict) -> None:
    """Keep the single-line accounting record on redirected stderr."""
    if not out.is_terminal:
        print(json.dumps(report, ensure_ascii=False), file=out.file)
        return
    if report["repository_created"]:
        out.print("本次已创建私有仓库。", style="yellow")
    completed = [b["source_branch"] for b in report["branches"] if b["completed"]]
    if completed:
        out.print("已完成", "、".join(completed), style="green")
    if report["pending_branches"]:
        out.print("待核对或继续", "、".join(report["pending_branches"]), style="yellow")
    out.print(
        f"HF 已读取 {report['read_bytes'] + report['retry_read_bytes']:,} 字节，"
        f"本次已预留 {report['transfer_reserved_bytes']:,} 字节，"
        f"已复用 {_size(report['reused_bytes'])}。"
    )


def show_branch_report(report: dict, *, verbose: bool) -> None:
    """Keep one redirectable JSON report even when multiple branches have locks."""
    out = console()
    if not out.is_terminal:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    out.print(report["source"]["uri"], "→", report["target"]["uri"], style="bold cyan")
    if report.get("dry_run"):
        _branch_preview(out, report, verbose)
        return
    if report.get("aborted"):
        out.print(
            _branch_label(report["branches"][0]),
            "已终止并移除锁，保留已提交文件。",
            style="yellow",
        )
        return
    rows = []
    for item in report["branches"]:
        state = "未完成"
        if item["completed"]:
            state = "新建并完成" if item.get("branch_created") else "已完成"
        elif item.get("branch_exists") is False:
            state = "缺少分支" if item["target"]["visibility"] else "缺少仓库"
        elif item["lock"]:
            state = "已锁定"
        rows.append(
            (
                _branch_label(item),
                item["matched"],
                len(item["missing"]),
                len(item["mismatch"]),
                len(item["extra"]),
                len(item["unverifiable"]),
                state,
            )
        )
    plan_rows(
        out,
        ("HF → MS", "匹配", "缺失", "不一致", "独有", "无法核验", "状态"),
        rows,
        min_width=72,
    )
    for item in report["branches"]:
        if verbose or item["lock"] or not item["verified"]:
            out.print(
                _branch_label(item), item["commit"] or "未创建", style="bold cyan"
            )
            if item["lock"]:
                out.print("锁 ID", item["lock"]["run_id"], style="yellow")
            for field, label in (
                ("missing", "缺失"),
                ("mismatch", "不一致"),
                ("extra", "独有"),
                ("unverifiable", "无法核验"),
            ):
                for entry in item[field] if verbose else item[field][:5]:
                    out.print(
                        label,
                        entry["path"] if isinstance(entry, dict) else entry,
                        style="yellow",
                    )
                if not verbose and len(item[field]) > 5:
                    out.print("加 -v 查看其余路径。", style="dim")
    out.print(
        f"已完成 {report['summary']['completed']} / {len(report['branches'])} 个分支"
    )
    if "read_bytes" in report:
        out.print(
            "HF 读取（含重试）",
            _size(report["read_bytes"] + report["retry_read_bytes"]),
            "LFS 复用",
            _size(report["reused_bytes"]),
        )
    if report.get("pending_branches"):
        out.print("未执行", ", ".join(report["pending_branches"]), style="yellow")
