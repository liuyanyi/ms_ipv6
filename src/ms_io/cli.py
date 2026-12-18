#!/usr/bin/env python3
"""Plan and run ModelScope downloads and HF → MS syncs."""

import argparse
import json
import re
import sys
from collections.abc import Iterable
from copy import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
from loguru import logger
from modelscope_hub import HubError

from . import __version__
from .console import (
    console,
    show_branch_interruption,
    show_branch_report,
    show_download_preview,
    show_preview,
)
from .download.downloader import ModelScopeDownloader
from .download.plan import preview_download, repository_id, show_plan
from .guidance import NextSteps
from .plans import plan_filename, read_plan, revision
from .sync import plan as sync_plan
from .sync.execute import Executor, TargetInitialized, check_sites
from .sync.hf import HuggingFace
from .sync.model import repo_id
from .sync.ms import ModelScope
from .sync.multi import BranchSync
from .sync.preview import preview
from .sync.snapshot import (
    TargetMissing,
    TargetOptions,
    inspect_target,
    plan_from_branches,
    plan_from_hf,
)
from .utils import setup_logging


class _CommandParser(argparse.ArgumentParser):
    """Dispatch an explicit subcommand or execute a plan file by default."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)
        self.operations: dict[str, argparse.ArgumentParser] = {}

    def add_operation(
        self, name: str, parent: argparse.ArgumentParser, description: str
    ) -> argparse.ArgumentParser:
        """Register a nested command and include it in the group's help."""
        parser = argparse.ArgumentParser(
            prog=f"{self.prog} {name}",
            parents=[parent],
            description=description,
            allow_abbrev=False,
        )
        parser.set_defaults(operation=name)
        self.operations[name] = parser
        self.epilog = "子命令\n" + "\n".join(
            f"  {op.prog:<22} {op.description}" for op in self.operations.values()
        )
        return parser

    def parse_known_args(
        self, args: Iterable[str] | None = None, namespace: Any = None
    ) -> tuple[Any, list[str]]:
        """Only a leading command name is reserved. Use ./name for a literal path."""
        argv = list(sys.argv[1:] if args is None else args)
        if argv and argv[0] in self.operations:
            return self.operations[argv[0]].parse_known_args(argv[1:], namespace)
        return super().parse_known_args(argv, namespace)


class _TargetBranch(argparse.Action):
    """Repeated destinations must not silently select the last branch."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            parser.error(f"一次只可指定一个 {option_string}。请按分支分别执行")
        setattr(namespace, self.dest, values)


def _planner(
    command: _CommandParser, common: argparse.ArgumentParser, description: str
) -> argparse.ArgumentParser:
    parser = command.add_operation("plan", common, description)
    parser.add_argument(
        "--allow-pattern", action="append", help="包含的路径通配模式，可重复"
    )
    parser.add_argument(
        "--ignore-pattern", action="append", help="排除的路径通配模式，可重复，排除优先"
    )
    return parser


def _download_options(command: _CommandParser, common: argparse.ArgumentParser) -> None:
    plan = _planner(command, common, "生成 ModelScope 下载计划")
    plan.add_argument(
        "repo_type",
        nargs="?",
        default="auto",
        choices=["auto", "model", "dataset"],
        help="仓库类型，省略时自动识别",
    )
    plan.add_argument("repo_id", help="ms://owner/repo 或 owner/repo")
    plan.add_argument(
        "--revision",
        action="append",
        metavar="REF",
        help="MS 模型分支或完整提交，数据集版本。默认 master。可重复，每个版本生成独立计划",
    )
    plan.add_argument(
        "-o", "--output", help="计划文件路径，默认按仓库类型和仓库 ID 命名"
    )
    plan.add_argument(
        "--token", help="默认使用 MODELSCOPE_API_TOKEN 或 Hub 客户端保存的凭据"
    )

    test = command.add_operation("test", common, "测试下载计划的 AAAA 解析")
    test.add_argument("plan_file", help="下载计划 JSON")
    test.add_argument(
        "--raw-dns",
        action="append",
        help="指定测试 DNS，可重复，未指定时测试全部内置 DNS",
    )

    command.add_argument("plan_file", help="下载计划 JSON")
    command.add_argument("--local-dir", required=True, help="文件保存的本地根目录")
    command.add_argument("--workers", type=int, default=4, help="下载线程数，默认 4")
    command.add_argument(
        "--allow-raw-direct",
        action="store_true",
        help="raw_url 跳过 AAAA 检查和 IPv6 强制，直接下载",
    )
    command.add_argument(
        "--raw-dns",
        default="auto",
        help="auto/system/aliyun/tencent/cloudflare/google/quad9 或自定义 DNS 地址，默认 auto",
    )
    command.add_argument("--overwrite", action="store_true", help="覆盖已存在文件")
    command.add_argument(
        "--dry-run",
        action="store_true",
        help="离线检查本地路径和大小，估算待下载量，不写文件",
    )


def _transfer_budget(value: str) -> int:
    """Parse binary units exactly. Never round a fractional byte up."""
    if re.fullmatch(r"[0-9]+", value):
        return int(value)
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KkMmGg])", value)
    if not match:
        raise argparse.ArgumentTypeError(
            "请输入非负整数字节数或带 K、M、G 的容量，例如 512K、64M、1.5G"
        )
    number, unit = match.groups()
    scale = {"K": 1024, "M": 1024**2, "G": 1024**3}
    return int(Fraction(number) * scale[unit.upper()])


def _sync_filename(plan: dict) -> str:
    """Keep separate plans available for review and recovery."""
    source = plan["source"]
    return plan_filename(
        "sync",
        source["uri"].removeprefix("hf://"),
        source.get("revision"),
        plan["plan_id"],
    )


def _sync_options(command: _CommandParser, request: argparse.ArgumentParser) -> None:
    plan = _planner(
        command,
        request,
        "只读取 HF 源仓元数据，固定版本、文件范围和许可。执行 sync 时再指定 MS 目标。",
    )
    plan.add_argument("source", help="hf://owner/repo")
    plan.add_argument(
        "-o", "--output", help="输出同步计划 JSON，默认按源仓和计划 ID 命名"
    )
    selection = plan.add_mutually_exclusive_group()
    selection.add_argument(
        "--revision",
        action="append",
        metavar="REF",
        help="HF 分支、标签或完整提交。可重复，每个版本生成独立计划",
    )
    selection.add_argument(
        "--branches",
        nargs="+",
        action="extend",
        metavar="HF[:MS]",
        help="多个 HF 分支合成一份计划。main 对应 master，其余同名，可用 源:目标 改名",
    )
    selection.add_argument(
        "--all-branches",
        action="store_true",
        help="把当前全部 HF 分支合成一份计划，不含标签",
    )

    status = command.add_operation(
        "status",
        request,
        "只读核对 MS 文件与锁。文件一致返回 0，有差异或无法核验返回 2。同步完成看 completed。",
    )
    for parser in (command, status):
        parser.add_argument("plan_file", help="同步计划 JSON")
        parser.add_argument(
            "target", nargs="?", help="目标 ms://owner/repo。仅 v1/v2 旧计划省略"
        )
        pick = parser.add_mutually_exclusive_group()
        pick.add_argument(
            "--branch",
            action=_TargetBranch,
            metavar="HF",
            help="多分支计划中只操作指定的 HF 源分支。"
            + ("终止、指定锁 ID 和逐路径覆盖时必填" if parser is command else ""),
        )
        pick.add_argument(
            "--target-revision",
            action=_TargetBranch,
            help="单版本计划的 MS 目标分支，省略时用 MS 默认分支。"
            + (
                "中国站正式启动时自动创建显式指定的缺失分支。"
                if parser is command
                else "查询不会创建分支。"
            ),
        )

    command.add_argument(
        "--overwrite-path",
        action="append",
        help="允许覆盖指定冲突路径或首次接管时的同名文件，可重复",
    )
    command.add_argument(
        "--create-private",
        action="store_true",
        help="仅允许私有目标。确认缺仓后新建私有仓，已有公开或内部仓时停止",
    )
    command.add_argument(
        "--license",
        dest="license_id",
        help="与 --create-private 一起指定建仓许可。省略时使用计划中的 HF 许可",
    )
    command.add_argument(
        "--allow-batches", action="store_true", help="允许分批发布，中间版本可见"
    )
    command.add_argument("--workers", type=int, help="并行传输线程数，默认 1")
    command.add_argument(
        "--transfer-budget",
        type=_transfer_budget,
        metavar="SIZE",
        help="本次源读取预算，含内联和重试。填字节数或 K/M/G（1024 进位，如 1.5G）。0 仍可写入",
    )
    modes = command.add_argument_group(
        "执行模式",
        "默认正式同步。中断后先用 ms-io sync status 核对锁，确认旧进程已停止。",
    )
    modes.add_argument(
        "--dry-run",
        action="store_true",
        help="只读预演文件动作和 HF 读取量。与 --resume 合用只估算剩余批次。-v 列出所有文件",
    )
    mode = modes.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume",
        action="store_true",
        help="接管匹配的锁并按文件恢复。整份多分支计划还会复核已完成分支、继续未启动分支",
    )
    mode.add_argument(
        "--abort",
        action="store_true",
        help="终止本计划并移除锁，保留已提交文件和旧基线",
    )
    modes.add_argument(
        "--run-id",
        help="恢复或终止时可指定 sync status 中的 lock.run_id，持有者变化时停止",
    )


def create_parser() -> argparse.ArgumentParser:
    """Build independent plan and execution options for each operation."""
    common = _CommandParser(add_help=False)
    common.add_argument("--verbose", "-v", action="store_true", help="启用详细日志输出")
    request = _CommandParser(add_help=False, parents=[common])
    request.add_argument(
        "--timeout", type=int, default=60, help="HTTP 超时秒数，默认 60"
    )

    parser = argparse.ArgumentParser(
        description="ModelScope IO 下载与模型同步",
        prog="ms-io",
        allow_abbrev=False,
        epilog="先用 ms-io download plan 或 ms-io sync plan 生成计划，再用对应命令执行。",
    )
    parser.add_argument(
        "--version", action="version", version=f"ms-io {__version__}", help="显示版本"
    )
    parser.set_defaults(operation="run")
    commands = parser.add_subparsers(
        dest="command", required=True, parser_class=_CommandParser
    )

    download = commands.add_parser(
        "download",
        parents=[request],
        help="下载到本地，生成计划或测试 DNS",
        description="执行下载计划。用 download plan 生成计划，用 download test 检查 DNS。",
    )
    _download_options(download, common)

    sync = commands.add_parser(
        "sync",
        parents=[request],
        help="同步模型到 ModelScope，生成计划或核对目标文件",
        description="使用 ms-io sync PLAN ms://owner/repo [选项]。加 --dry-run 只读预演。"
        "有锁时停止，使用 sync status 只读核对文件和锁。",
    )
    _sync_options(sync, request)

    show = commands.add_parser("show", help="离线审阅下载或同步计划")
    show.add_argument("plan_file")
    show.add_argument(
        "-v", "--verbose", action="store_true", help="展开多分支计划的逐文件清单"
    )
    return parser


def _validate_options(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    workers = getattr(args, "workers", None)
    if getattr(args, "timeout", 1) < 1 or (workers is not None and workers < 1):
        parser.error("--workers 和 --timeout 必须为正整数")
    if args.operation == "plan" and args.revision:
        if len(args.revision) > 1 and args.output is not None:
            parser.error(
                "指定多个 --revision 时请省略 -o/--output，每个版本自动生成独立计划"
            )
        if len(set(args.revision)) != len(args.revision):
            parser.error("请勿重复指定同一个 --revision")
        for ref in args.revision:
            try:
                revision(ref)
            except ValueError as exc:
                parser.error(str(exc))
    if args.command == "sync" and getattr(args, "target", None) is not None:
        try:
            repo_id(args.target, "ms")
        except ValueError:
            parser.error("目标仓库应使用 ms://owner/repo")
    if args.command == "sync":
        try:
            if getattr(args, "branches", None):
                sync_plan.branch_mapping(args.branches)
            if getattr(args, "branch", None) is not None:
                revision(args.branch)
        except ValueError as exc:
            parser.error(str(exc))
    if args.command == "sync" and args.operation == "run":
        if args.abort and args.dry_run:
            parser.error("--abort 不接受 --dry-run。核对锁请用 sync status")
        if args.license_id is not None and not args.create_private:
            parser.error("--license 需与 --create-private 一起使用")
        if (args.resume or args.abort) and (
            args.create_private
            or args.overwrite_path
            or (args.abort and args.allow_batches)
        ):
            parser.error("恢复或终止时不能改变建仓、覆盖或分批策略")
        if args.run_id is not None and not (args.resume or args.abort):
            parser.error("--run-id 只能与 --resume 或 --abort 一起使用")
        if args.abort and (workers is not None or args.transfer_budget is not None):
            parser.error("--abort 只移除锁，不接受并发或传输预算选项")


def _run_sync(
    args: argparse.Namespace, client: httpx.Client, ms: ModelScope, plan: dict
) -> dict | None:
    """Keep a preview independent of writer credentials and transfer setup."""
    options = TargetOptions(
        branch=args.target_revision,
        overwrite=args.overwrite_path,
        create_private=args.create_private,
        license_id=args.license_id,
        allow_batches=args.allow_batches,
    )
    executor = None
    try:
        if args.dry_run:
            result = preview(
                ms,
                plan,
                options,
                transfer_budget=args.transfer_budget,
                resume=args.resume,
                expected_run_id=args.run_id,
            )
            show_preview(result, verbose=args.verbose)
            if not result["ready"]:
                if result["summary"]["conflicts"] or result["needs_allow_batches"]:
                    NextSteps(args, result["target"]["branch"]).review(
                        result["files"], batches=result["needs_allow_batches"]
                    )
                raise SystemExit(2)
            return None
        hf = HuggingFace(client, plan["source"]["uri"])
        executor = Executor(
            hf,
            ms,
            plan,
            workers=args.workers or 1,
            transfer_budget=args.transfer_budget,
            options=options,
        )
        if args.abort:
            print(json.dumps(executor.abort(expected_run_id=args.run_id)))
            out = console(stderr=True)
            if out.is_terminal:
                out.print(
                    "已终止同步并移除锁。已提交文件和原成功基线均保留。", style="yellow"
                )
            return None
        return executor.run(resume=args.resume, expected_run_id=args.run_id)
    except (ValueError, OSError, KeyboardInterrupt) as error:
        # A small batch may read HF before its first remote write.
        transfer = getattr(executor, "transfer", None)
        branch_created = executor is not None and executor.branch_created
        if transfer is not None and (
            branch_created
            or transfer.metrics.commit_count
            or transfer.metrics.transfer_reserved_bytes
        ):
            partial = {
                "plan_id": plan["plan_id"],
                "incomplete": True,
                "completed": False,
                "branch_created": branch_created,
                **transfer.metrics.report(),
            }
            print(json.dumps(partial), file=sys.stderr)
        interrupted = isinstance(error, KeyboardInterrupt)
        console(stderr=True).print(
            "同步已中断" if interrupted else f"sync 失败 {error}",
            style="bold red",
            soft_wrap=True,
        )
        NextSteps(args).failure(error, executor)
        raise SystemExit(130 if interrupted else 1) from None


def _member_args(args: argparse.Namespace, source: str | None) -> argparse.Namespace:
    scoped = copy(args)
    scoped.branch = source
    return scoped


def _run_branches(
    args: argparse.Namespace, client: httpx.Client, ms: ModelScope, plan: dict
) -> None:
    """Select members by HF name and keep commands consistent with their mapping."""
    if args.target_revision is not None:
        raise ValueError("多分支计划已固定目标映射。请用 --branch 选择 HF 源分支")
    group = BranchSync(ms, plan, args.branch)
    try:
        if args.operation == "status":
            report = group.status()
        elif args.abort:
            report = group.abort(
                HuggingFace(client, plan["source"]["uri"]), args.run_id
            )
        else:
            options = TargetOptions(
                overwrite=args.overwrite_path,
                create_private=args.create_private,
                license_id=args.license_id,
                allow_batches=args.allow_batches,
            )
            if args.dry_run:
                report = group.preview(
                    options,
                    transfer_budget=args.transfer_budget,
                    resume=args.resume,
                    expected_run_id=args.run_id,
                )
            else:
                report = group.run(
                    HuggingFace(client, plan["source"]["uri"]),
                    options,
                    workers=args.workers or 1,
                    transfer_budget=args.transfer_budget,
                    resume=args.resume,
                    expected_run_id=args.run_id,
                )
    except (ValueError, OSError, KeyboardInterrupt) as error:
        partial = group.partial()
        out = console(stderr=True)
        if partial:
            show_branch_interruption(out, partial)
        current = group.current
        if current:
            out.print(current.source, "→", current.target, style="bold yellow")
        interrupted = isinstance(error, KeyboardInterrupt)
        out.print(
            "同步已中断" if interrupted else f"sync 失败 {error}",
            style="bold red",
            soft_wrap=True,
        )
        if args.operation == "run":
            # Creation is repository-wide. Preserve the original selection in the
            # suggested preview, even if the first member triggered the error.
            advice = NextSteps(
                _member_args(args, current.source)
                if current and not isinstance(error, TargetMissing)
                else args
            )
            if isinstance(error, TargetInitialized):
                advice.review([], initialized=True)
            else:
                advice.failure(error, group.executor)
        raise SystemExit(130 if interrupted else 1) from None

    show_branch_report(report, verbose=args.verbose)
    if report.get("aborted"):
        return
    if report.get("dry_run"):
        for row in report["branches"]:
            if row["summary"]["conflicts"] or row["needs_allow_batches"]:
                NextSteps(_member_args(args, row["source_branch"])).review(
                    row["files"], batches=row["needs_allow_batches"]
                )
        if not report["ready"]:
            raise SystemExit(2)
        return
    for row in report["branches"]:
        if row["lock"]:
            NextSteps(_member_args(args, row["source_branch"])).lock_advice(row)
    if not report["verified"]:
        raise SystemExit(2)


def _save_sync(args: argparse.Namespace, plan: dict, *, compact: bool) -> None:
    """Publish one complete plan after every requested snapshot was collected."""
    output = Path(args.output if args.output is not None else _sync_filename(plan))
    output.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    sync_plan.show(plan, compact=compact and not args.verbose)
    console().print("同步计划已保存", str(output), style="green", soft_wrap=True)


def _sync(args: argparse.Namespace) -> None:
    """Keep planning, execution and read-only checks separate."""
    with httpx.Client(timeout=args.timeout) as client:
        if args.operation == "plan":
            hf = HuggingFace(client, args.source)
            if args.branches or args.all_branches:
                result = plan_from_branches(
                    hf,
                    args.branches,
                    allow=args.allow_pattern,
                    ignore=args.ignore_pattern,
                )
                _save_sync(args, result, compact=True)
                return
            refs = args.revision or [None]
            for ref in refs:
                result = plan_from_hf(
                    hf,
                    ref=ref,
                    allow=args.allow_pattern,
                    ignore=args.ignore_pattern,
                )
                _save_sync(args, result, compact=len(refs) > 1)
            return

        plan = sync_plan.validate_plan(read_plan(args.plan_file))
        if (
            getattr(args, "resume", False)
            and args.allow_batches
            and (
                plan["schema_version"] != sync_plan.BRANCH_VERSION
                or args.branch is not None
            )
        ):
            console(stderr=True).print(
                "已有同步的分批策略不能改变。恢复整份多分支计划时 --allow-batches 只适用于未启动分支。",
                style="red",
            )
            raise SystemExit(2)
        if plan["schema_version"] in (
            sync_plan.SCHEMA_VERSION,
            sync_plan.BRANCH_VERSION,
        ):
            if args.target is None:
                console(stderr=True).print(
                    "请在同步计划后指定目标仓库 ms://owner/repo", style="red"
                )
                raise SystemExit(2)
            target = args.target
        else:
            if args.target is not None or args.target_revision is not None:
                raise ValueError("旧同步计划已固定目标仓库和分支，请省略目标参数")
            target = plan["target"]["uri"]
        ms = ModelScope(client, target)
        if plan["schema_version"] == sync_plan.BRANCH_VERSION:
            _run_branches(args, client, ms, plan)
            return
        if args.branch is not None:
            raise ValueError(
                "--branch 仅适用于多分支计划。单版本计划请用 --target-revision"
            )
        if args.operation == "run":
            report = _run_sync(args, client, ms, plan)
            if report is None:
                return
        else:
            if "target" in plan:
                check_sites(HuggingFace(client, plan["source"]["uri"]), ms, plan)
            report = inspect_target(ms, plan, branch=args.target_revision)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        NextSteps(args, report["target"]["branch"]).report(report)
        if not report["verified"]:
            raise SystemExit(2)


def _download(args: argparse.Namespace) -> None:
    if args.operation == "run" and args.dry_run:
        report = preview_download(
            args.plan_file, args.local_dir, overwrite=args.overwrite
        )
        show_download_preview(report, verbose=args.verbose)
        if not report["ready"]:
            raise SystemExit(2)
        return
    downloader = ModelScopeDownloader(use_ipv4=args.operation == "run")
    if args.operation == "plan":
        try:
            for ref in args.revision or [None]:
                plan_path = downloader.generate_plan(
                    repo_type=args.repo_type,
                    repo_id=repository_id(args.repo_id),
                    revision=ref,
                    output=args.output,
                    token=args.token,
                    allow_pattern=args.allow_pattern,
                    ignore_pattern=args.ignore_pattern,
                )
                logger.info("下载计划已生成 {}", plan_path)
        except (HubError, ValueError, OSError) as e:
            logger.error("计划生成失败 {}", e)
            raise SystemExit(1) from None
    elif args.operation == "run":
        try:
            summary = downloader.download_from_plan(
                args.plan_file,
                local_dir=args.local_dir,
                workers=args.workers,
                overwrite=args.overwrite,
                timeout=args.timeout,
                allow_raw_direct=args.allow_raw_direct,
                raw_dns=args.raw_dns or "auto",
            )
        except Exception as e:
            logger.error("下载失败 {}", e)
            raise SystemExit(1) from None
        logger.info(
            "下载结果 total={total}, success={success}, skipped={skipped}, failed={failed}".format(
                **summary
            )
        )
        if summary["failed"]:
            raise SystemExit(1)
    elif args.operation == "test":
        try:
            downloader.test_raw_dns_from_plan(args.plan_file, raw_dns=args.raw_dns)
        except Exception as e:
            logger.error("DNS 测试失败 {}", e)
            raise SystemExit(1) from None


def main() -> None:
    """Execute only the requested operation, regardless of the input file name."""
    parser = create_parser()
    args = parser.parse_args()
    _validate_options(parser, args)
    setup_logging(
        verbose=getattr(args, "verbose", False),
        use_tqdm=args.command == "download"
        and args.operation == "run"
        and not args.dry_run,
    )
    try:
        if args.command == "download":
            _download(args)
        elif args.command == "show":
            plan = read_plan(args.plan_file)
            if plan.get("kind") == "sync":
                sync_plan.show(
                    sync_plan.validate_plan(plan),
                    compact=plan.get("schema_version") == sync_plan.BRANCH_VERSION
                    and not args.verbose,
                )
            else:
                show_plan(args.plan_file)
        else:
            _sync(args)
    except (ValueError, OSError) as e:
        console(stderr=True).print(
            f"{args.command} 失败 {e}", style="bold red", soft_wrap=True
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
