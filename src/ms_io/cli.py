#!/usr/bin/env python3
"""
Command Line Interface for ModelScope IO Download Assistant
"""

import argparse
import json
import sys
from pathlib import Path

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


def create_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器，允许全局参数置于子命令之前或之后。"""
    # 公共父解析器：仅包含通用日志选项
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--verbose", "-v", action="store_true", help="启用详细日志输出")

    # 主解析器不再包含公共参数，禁止在子命令前书写全局选项
    parser = argparse.ArgumentParser(
        description="ModelScope IO 下载与模型同步",
        prog="ms-io",
    )

    parser.add_argument("--version", action="version", version=f"ms-io {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # 子命令：plan（生成下载计划）——不支持配置 IPv6
    plans = subparsers.add_parser("plan", help="生成计划").add_subparsers(
        dest="kind", required=True
    )
    plan_parser = plans.add_parser(
        "download", parents=[common], help="生成 ModelScope 下载计划"
    )
    plan_parser.add_argument(
        "repo_type",
        nargs="?",
        default="auto",
        choices=["auto", "model", "dataset"],
        help="仓库类型，省略时自动识别；可指定 model 或 dataset",
    )
    plan_parser.add_argument("repo_id", help="ms://owner/repo 或 owner/repo")
    plan_parser.add_argument(
        "-o",
        "--output",
        required=False,
        help="计划文件输出路径（.json）。未提供时，默认输出到 repo_type__<repo_id替换为__>.json",
    )
    plan_parser.add_argument(
        "--token",
        required=False,
        help="ModelScope API token（可选）。默认使用 MODELSCOPE_API_TOKEN 或 Hub 客户端保存的凭据",
    )
    plan_parser.add_argument(
        "--allow-pattern",
        action="append",
        help="允许下载的通配模式，可多次使用，例如 --allow-pattern 'weights/*'",
    )
    plan_parser.add_argument(
        "--ignore-pattern",
        action="append",
        help="忽略下载的通配模式，可多次使用，例如 --ignore-pattern '*.tmp'",
    )

    sync = plans.add_parser(
        "sync", parents=[common], help="生成只读的 HF → MS 模型同步计划"
    )
    sync.add_argument("source", help="hf://owner/repo")
    sync.add_argument("target", help="ms://owner/repo")
    sync.add_argument("-o", "--output", required=True)
    sync.add_argument("--revision", help="源分支、标签或完整提交")
    sync.add_argument("--target-revision", help="目标分支")
    sync.add_argument("--allow-pattern", action="append")
    sync.add_argument("--ignore-pattern", action="append")
    sync.add_argument(
        "--overwrite-path", action="append", help="允许覆盖指定冲突路径，可重复"
    )
    sync.add_argument(
        "--create-private",
        action="store_true",
        help="允许 apply 创建确认不存在的私有目标",
    )
    sync.add_argument(
        "--license", dest="license_id", help="创建私有仓时的许可标识，需与源许可相符"
    )
    sync.add_argument(
        "--allow-lfs-attributes",
        action="store_true",
        help="允许 MS 在范围外的 .gitattributes 末尾为本批 LFS 路径追加精确规则",
    )
    sync.add_argument(
        "--allow-batches", action="store_true", help="允许分批发布，中间版本可见"
    )
    sync.add_argument("--timeout", type=int, default=60)
    sync.add_argument(
        "--hash-budget",
        type=int,
        default=DEFAULT_HASH_BUDGET,
        help="规划时两端补算摘要的总字节预算，默认 16 MiB",
    )

    for command, help_text in (
        ("status", "只读同步进度"),
        ("verify", "独立核验同步目标"),
    ):
        check = subparsers.add_parser(command, parents=[common], help=help_text)
        check.add_argument("plan_file")
        check.add_argument("--timeout", type=int, default=60)
        if command == "verify":
            check.add_argument(
                "--hash-budget",
                type=int,
                default=DEFAULT_HASH_BUDGET,
                help="补算摘要的总字节预算",
            )
            check.add_argument(
                "--rehash",
                action="store_true",
                help="忽略平台摘要，预算不足的文件标为不可核验",
            )

    show = subparsers.add_parser("show", help="离线审阅计划")
    show.add_argument("plan_file")

    # 子命令：apply（根据计划下载）——raw 文件默认强制 IPv6
    dl_parser = subparsers.add_parser(
        "apply", parents=[common], help="执行下载计划或同步计划"
    )
    dl_parser.add_argument(
        "--allow-raw-direct",
        action="store_true",
        help="raw_url 跳过 AAAA 检查和 IPv6 强制，直接下载",
    )
    dl_parser.add_argument(
        "--raw-dns",
        default="auto",
        help="raw_url AAAA 解析使用的 DNS：auto/system/aliyun/tencent/cloudflare/google/quad9 或自定义DNS地址，默认 auto",
    )
    dl_parser.add_argument("plan_file", help="计划文件路径（.json）")
    dl_parser.add_argument("--local-dir", help="文件保存的本地根目录（下载必填）")
    dl_parser.add_argument(
        "--workers", type=int, help="并发线程数，下载默认 4，同步默认 1"
    )
    dl_parser.add_argument(
        "--single-writer",
        action="store_true",
        help="确认只有本次同步会写目标分支。可用 --workers 并行传文件",
    )
    locks = dl_parser.add_mutually_exclusive_group()
    locks.add_argument(
        "--take-over",
        metavar="RUN_ID",
        help="确认旧进程已停止后接管本计划的锁，按文件恢复，未传完的文件从头重传",
    )
    locks.add_argument(
        "--release-lock",
        metavar="RUN_ID",
        help="放弃已停止的本次同步，仅移除对应锁，保留文件和旧基线",
    )
    dl_parser.add_argument(
        "--hash-budget", type=int, help="同步核验补算摘要字节预算，默认 16 MiB"
    )
    dl_parser.add_argument(
        "--transfer-budget",
        type=int,
        metavar="BYTES",
        help="同步 apply 的源内容读取预算，含内联和重试，每次按整文件预留。0 仅允许零字节或复用",
    )
    dl_parser.add_argument("--overwrite", action="store_true", help="覆盖已存在文件")
    dl_parser.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="不跳过已存在文件（与 --overwrite 互斥时以覆盖为准）",
    )
    dl_parser.add_argument(
        "--timeout", type=int, default=60, help="HTTP 超时秒数，默认 60"
    )

    # 子命令：test（测试 raw_url DNS AAAA 解析）
    test_parser = subparsers.add_parser(
        "test", parents=[common], help="测试计划中 raw_url 的 AAAA 解析"
    )
    test_parser.add_argument("plan_file", help="计划文件路径（.json）")
    test_parser.add_argument(
        "--raw-dns",
        action="append",
        help="指定测试 DNS，可多次使用，支持 auto/system/aliyun/tencent/cloudflare/google/quad9 或自定义DNS地址；未指定时测试全部内置DNS",
    )

    # 子命令：version（显示版本信息）
    subparsers.add_parser("version", help="显示 ms-io 版本")

    return parser


def _sync(args: argparse.Namespace, plan: dict | None = None) -> None:
    """Dispatch sync commands after validation, before creating download clients."""
    if args.command == "show":
        sync_plan.show(sync_plan.validate_plan(plan or {}))
        return
    with httpx.Client(timeout=args.timeout) as client:
        if args.command == "plan":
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
        plan = sync_plan.validate_plan(plan or {})
        hf = HuggingFace(client, plan["source"]["uri"])
        ms = ModelScope(client, plan["target"]["uri"])
        check_sites(hf, ms, plan)
        if args.command == "apply":
            if (
                args.local_dir is not None
                or args.raw_dns != "auto"
                or args.overwrite
                or args.no_skip_existing
                or args.allow_raw_direct
            ):
                raise ValueError("同步计划不接受下载选项")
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
            if args.release_lock is not None:
                print(
                    json.dumps(
                        executor.release(
                            args.release_lock, single_writer=args.single_writer
                        )
                    )
                )
                return
            try:
                report = executor.run(
                    single_writer=args.single_writer, take_over=args.take_over
                )
            except (ValueError, OSError, KeyboardInterrupt) as error:
                partial = {
                    "plan_id": plan["plan_id"],
                    "incomplete": True,
                    **executor.transfer.metrics.report(),
                }
                print(json.dumps(partial), file=sys.stderr)
                if isinstance(error, KeyboardInterrupt):
                    raise SystemExit(130) from None
                raise
        else:
            report = inspect_target(
                ms,
                plan,
                hash_budget=getattr(args, "hash_budget", 0),
                rehash=getattr(args, "rehash", False),
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.command != "status" and not report["verified"]:
            raise SystemExit(2)


def main() -> None:
    """主入口点"""
    parser = create_parser()
    args = parser.parse_args()

    if getattr(args, "timeout", 1) < 1 or (
        args.command == "apply" and args.workers is not None and args.workers < 1
    ):
        parser.error("--workers 和 --timeout 必须为正整数")
    if (getattr(args, "hash_budget", 0) or 0) < 0:
        parser.error("--hash-budget 不得为负")
    if (getattr(args, "transfer_budget", 0) or 0) < 0:
        parser.error("--transfer-budget 不得为负")

    # --verbose 控制日志级别（DEBUG）
    enable_debug = bool(getattr(args, "verbose", False))
    # 在 apply 子命令下启用 tqdm 兼容的日志 sink，避免覆盖进度条
    setup_logging(enable_debug, use_tqdm=(args.command == "apply"))

    if args.command == "version":
        logger.info(f"ms-io {__version__}")
        return

    try:
        if args.command == "plan" and args.kind == "sync":
            return _sync(args)
        if args.command in ("show", "status", "verify", "apply"):
            if args.command != "apply" or Path(args.plan_file).is_file():
                data = read_plan(args.plan_file)
                if data.get("kind") == "sync" or args.command in ("status", "verify"):
                    return _sync(args, data)
            if args.command == "show":
                return show_plan(args.plan_file)
            if (
                not args.local_dir
                or args.take_over is not None
                or args.release_lock is not None
                or args.single_writer
                or args.hash_budget is not None
                or args.transfer_budget is not None
            ):
                parser.error("下载计划需要 --local-dir 且不接受同步选项")
    except (ValueError, OSError) as e:
        logger.error("计划或执行失败: {}", e)
        raise SystemExit(1) from None

    downloader = ModelScopeDownloader(use_ipv4=(args.command == "apply"))

    if args.command == "plan":
        try:
            plan_path = downloader.generate_plan(
                repo_type=args.repo_type,
                repo_id=repository_id(args.repo_id),
                output=args.output,
                token=getattr(args, "token", None),
                allow_pattern=args.allow_pattern,
                ignore_pattern=args.ignore_pattern,
            )
        except (HubError, ValueError, OSError) as e:
            logger.error("计划生成失败: {}", e)
            raise SystemExit(1) from None
        logger.info(f"下载计划已生成: {plan_path}")
    elif args.command == "apply":
        try:
            summary = downloader.download_from_plan(
                args.plan_file,
                local_dir=args.local_dir,
                workers=args.workers or 4,
                overwrite=args.overwrite,
                skip_existing=not args.no_skip_existing,
                timeout=args.timeout,
                allow_raw_direct=args.allow_raw_direct,
                raw_dns=args.raw_dns or "auto",
            )
        except Exception as e:  # noqa: BLE001
            logger.error("下载失败: {}", e)
            raise SystemExit(1) from None
        logger.info(
            "下载结果: total={total}, success={success}, skipped={skipped}, failed={failed}".format(
                **summary
            )
        )
        if summary["failed"]:
            raise SystemExit(1)
    elif args.command == "test":
        try:
            downloader.test_raw_dns_from_plan(
                args.plan_file,
                raw_dns=args.raw_dns,
            )
        except Exception as e:  # noqa: BLE001
            logger.error("DNS测试失败: {}", e)
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
