#!/usr/bin/env python3
"""Plan and run ModelScope downloads and HF → MS syncs."""

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx
from loguru import logger
from modelscope_hub import HubError

from . import __version__
from .download.downloader import ModelScopeDownloader
from .download.plan import repository_id, show_plan
from .plans import read_plan
from .sync import plan as sync_plan
from .sync.execute import Executor, check_sites
from .sync.hf import HuggingFace
from .sync.ms import ModelScope
from .sync.snapshot import DEFAULT_HASH_BUDGET, inspect_target, plan_from_sites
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
        "--no-skip-existing", action="store_true", help="不跳过已存在文件"
    )


def _sync_options(command: _CommandParser, request: argparse.ArgumentParser) -> None:
    plan = _planner(command, request, "只读生成 HF → MS 模型同步计划")
    plan.add_argument("source", help="hf://owner/repo")
    plan.add_argument("target", help="ms://owner/repo")
    plan.add_argument("-o", "--output", required=True, help="输出同步计划 JSON")
    plan.add_argument("--revision", help="源分支、标签或完整提交")
    plan.add_argument("--target-revision", help="目标分支")
    plan.add_argument(
        "--overwrite-path", action="append", help="允许覆盖指定冲突路径，可重复"
    )
    plan.add_argument(
        "--create-private",
        action="store_true",
        help="允许执行同步时创建确认不存在的私有目标",
    )
    plan.add_argument(
        "--license", dest="license_id", help="创建私有仓时的许可标识，需与源许可相符"
    )
    plan.add_argument(
        "--allow-lfs-attributes",
        action="store_true",
        help="允许 MS 在范围外的 .gitattributes 末尾为本批 LFS 路径追加精确规则",
    )
    plan.add_argument(
        "--allow-batches", action="store_true", help="允许分批发布，中间版本可见"
    )
    plan.add_argument(
        "--hash-budget",
        type=int,
        default=DEFAULT_HASH_BUDGET,
        metavar="BYTES",
        help="两端仅补算普通 Git 文件摘要，共用字节预算，默认 16 MiB",
    )

    status = command.add_operation(
        "status",
        request,
        "只读核对目标文件与计划，列出差异和锁。文件一致返回 0，有差异或无法核验返回 2。",
    )
    status.add_argument("plan_file", help="同步计划 JSON")
    status.add_argument(
        "--hash-budget",
        type=int,
        default=DEFAULT_HASH_BUDGET,
        metavar="BYTES",
        help="仅补算目标普通 Git 文件摘要，默认 16 MiB。LFS 文件只用平台摘要",
    )
    status.add_argument(
        "--rehash",
        action="store_true",
        help="重新读取普通 Git 文件计算 SHA-256，预算不足的普通文件标为不可核验",
    )

    command.add_argument("plan_file", help="同步计划 JSON")
    command.add_argument("--workers", type=int, help="并行传输线程数，默认 1")
    command.add_argument(
        "--hash-budget",
        type=int,
        metavar="BYTES",
        help="仅补算普通 Git 文件摘要，核验字节预算默认 16 MiB",
    )
    command.add_argument(
        "--transfer-budget",
        type=int,
        metavar="BYTES",
        help="本次源内容读取预算，含内联和重试。0 仅允许空文件或复用",
    )
    locks = command.add_argument_group(
        "中断处理", "先用 ms-io sync status 核对锁，确认旧进程已停止。"
    )
    mode = locks.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume", action="store_true", help="接管本计划的锁并按文件恢复"
    )
    mode.add_argument(
        "--abort",
        action="store_true",
        help="终止本计划并移除锁，保留已提交文件和旧基线",
    )
    locks.add_argument(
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
    parser.add_argument("--version", action="version", version=f"ms-io {__version__}")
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
        description="执行同步计划，目标分支有锁时停止。用 sync status 只读核对文件和锁。",
    )
    _sync_options(sync, request)

    show = commands.add_parser("show", help="离线审阅下载或同步计划")
    show.add_argument("plan_file")
    commands.add_parser("version", help="显示 ms-io 版本")
    return parser


def _validate_options(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    workers = getattr(args, "workers", None)
    if getattr(args, "timeout", 1) < 1 or (workers is not None and workers < 1):
        parser.error("--workers 和 --timeout 必须为正整数")
    if (getattr(args, "hash_budget", 0) or 0) < 0:
        parser.error("--hash-budget 不得为负")
    if (getattr(args, "transfer_budget", 0) or 0) < 0:
        parser.error("--transfer-budget 不得为负")
    if args.command == "sync" and args.operation == "run":
        if args.run_id is not None and not (args.resume or args.abort):
            parser.error("--run-id 只能与 --resume 或 --abort 一起使用")
        if args.abort and any(
            v is not None for v in (workers, args.hash_budget, args.transfer_budget)
        ):
            parser.error("--abort 只移除锁，不接受并发或传输、核验预算选项")


def _sync(args: argparse.Namespace) -> None:
    """Keep planning, execution and read-only checks separate."""
    with httpx.Client(timeout=args.timeout) as client:
        if args.operation == "plan":
            hf = HuggingFace(client, args.source)
            ms = ModelScope(client, args.target)
            result = plan_from_sites(
                hf,
                ms,
                ref=args.revision,
                branch=args.target_revision,
                allow=args.allow_pattern,
                ignore=args.ignore_pattern,
                overwrite=args.overwrite_path,
                create_private=args.create_private,
                license_id=args.license_id,
                allow_batches=args.allow_batches,
                allow_lfs_attributes=args.allow_lfs_attributes,
                hash_budget=args.hash_budget,
            )
            Path(args.output).write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            sync_plan.show(result)
            return

        plan = sync_plan.validate_plan(read_plan(args.plan_file))
        hf = HuggingFace(client, plan["source"]["uri"])
        ms = ModelScope(client, plan["target"]["uri"])
        if args.operation == "run":
            executor = Executor(
                hf,
                ms,
                plan,
                workers=args.workers or 1,
                transfer_budget=args.transfer_budget,
                hash_budget=args.hash_budget
                if args.hash_budget is not None
                else DEFAULT_HASH_BUDGET,
            )
            try:
                if args.abort:
                    print(json.dumps(executor.abort(expected_run_id=args.run_id)))
                    return
                report = executor.run(resume=args.resume, expected_run_id=args.run_id)
            except (ValueError, OSError, KeyboardInterrupt) as error:
                # An existing lock can reject this command before it attempts any write.
                transfer = getattr(executor, "transfer", None)
                if transfer is not None and transfer.metrics.commit_bytes:
                    partial = {
                        "plan_id": plan["plan_id"],
                        "incomplete": True,
                        **transfer.metrics.report(),
                    }
                    print(json.dumps(partial), file=sys.stderr)
                if isinstance(error, KeyboardInterrupt):
                    raise SystemExit(130) from None
                raise
        else:
            check_sites(hf, ms, plan)
            report = inspect_target(
                ms, plan, hash_budget=args.hash_budget, rehash=args.rehash
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["verified"]:
            raise SystemExit(2)


def _download(args: argparse.Namespace) -> None:
    downloader = ModelScopeDownloader(use_ipv4=args.operation == "run")
    if args.operation == "plan":
        try:
            plan_path = downloader.generate_plan(
                repo_type=args.repo_type,
                repo_id=repository_id(args.repo_id),
                output=args.output,
                token=args.token,
                allow_pattern=args.allow_pattern,
                ignore_pattern=args.ignore_pattern,
            )
        except (HubError, ValueError, OSError) as e:
            logger.error("计划生成失败 {}", e)
            raise SystemExit(1) from None
        logger.info("下载计划已生成 {}", plan_path)
    elif args.operation == "run":
        try:
            summary = downloader.download_from_plan(
                args.plan_file,
                local_dir=args.local_dir,
                workers=args.workers,
                overwrite=args.overwrite,
                skip_existing=not args.no_skip_existing,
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
        use_tqdm=args.command == "download" and args.operation == "run",
    )
    if args.command == "version":
        logger.info(f"ms-io {__version__}")
    elif args.command == "download":
        _download(args)
    else:
        try:
            if args.command == "show":
                plan = read_plan(args.plan_file)
                if plan.get("kind") == "sync":
                    sync_plan.show(sync_plan.validate_plan(plan))
                else:
                    show_plan(args.plan_file)
            else:
                _sync(args)
        except (ValueError, OSError) as e:
            print(f"{args.command} 失败 {e}", file=sys.stderr)
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
