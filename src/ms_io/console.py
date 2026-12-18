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
    out: Console, columns: tuple[str, ...], rows: Iterable[tuple[object, ...]]
) -> None:
    """Show full paths in a terminal, and keep the existing tab-separated rows on pipes."""
    if not out.is_terminal:
        for row in rows:
            print(*row, sep="\t", file=out.file)
        return
    if out.width < 12 * len(columns) + 8:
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


def show_branches(result: dict) -> None:
    """List actual branch names. Never infer a default from a shared commit."""
    out = console()
    if not out.is_terminal:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    branches = result["branches"]
    out.print(result["uri"], f"共 {len(branches)} 个分支", style="bold cyan")
    plan_rows(out, ("分支", "提交"), ((r["name"], r["commit"]) for r in branches))
    if result["uri"].startswith("hf://"):
        out.print("用 sync plan --revision 选择 HF 分支。执行时单独指定 MS 目标分支。")
    else:
        out.print("下载用 download plan --revision，同步及核对用 --target-revision。")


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
