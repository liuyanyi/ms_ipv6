"""Copyable next steps based on observed sync state, never on error text."""

import argparse
import os
import re
import shlex

from .console import console
from .sync.execute import Executor, TargetInitialized
from .sync.model import TOOLS
from .sync.plan import BatchConsentRequired
from .sync.snapshot import TargetLocked, TargetMissing, bind_snapshot
from .sync.transfer import AdoptionConflict, BudgetExceeded


def command_line(words: list[str], *, powershell: bool) -> str | None:
    """Quote each argument for the local shell. Never emit a partial command."""
    if any(not word.isprintable() for word in words):
        return None
    if not powershell:
        return shlex.join(words)
    # PowerShell treats smart quotes as delimiters. Embedded double quotes
    # also vary between native argument modes on Windows PowerShell and PS 7.
    if any(re.search('["‘’‚‛“”„‟]', word) for word in words):
        return None
    return " ".join(
        word
        if re.fullmatch(r"[a-zA-Z0-9_./:\\=+\-]+", word)
        else "'" + word.replace("'", "''") + "'"
        for word in words
    )


class NextSteps:
    """Write human guidance to stderr without changing the stdout JSON contract."""

    def __init__(self, args: argparse.Namespace, branch: str | None = None):
        self.args = args
        self.branch = branch or args.target_revision
        self.out = console(stderr=True)

    def _command(
        self,
        action: str,
        *,
        owner: str | None = None,
        overwrite: tuple[str, ...] = (),
        create: bool = False,
        batches: bool = False,
    ) -> None:
        args = self.args
        words = ["ms-io", "sync"]
        if action == "status":
            words.append("status")
        path = args.plan_file
        if path in ("plan", "status") or path.startswith("-"):
            path = "./" + path
        words.append(path)
        if args.target:
            words.append(args.target)
            if getattr(args, "branch", None) is not None:
                words.extend(["--branch", args.branch])
            elif self.branch:
                words.extend(["--target-revision", self.branch])
        if args.timeout != 60:
            words.extend(["--timeout", str(args.timeout)])
        if action in ("resume", "abort"):
            if not owner:
                return
            words.extend(["--" + action, "--run-id", owner])
        elif action in ("start", "preview"):
            if action == "preview":
                words.append("--dry-run")
            if create or args.create_private:
                words.append("--create-private")
                if args.license_id:
                    words.extend(["--license", args.license_id])
            if batches or args.allow_batches:
                words.append("--allow-batches")
            for path in dict.fromkeys([*(args.overwrite_path or []), *overwrite]):
                if path.startswith("-"):
                    words.append("--overwrite-path=" + path)
                else:
                    words.extend(["--overwrite-path", path])
        if action not in ("status", "abort") and args.operation == "run":
            if args.workers:
                words.extend(["--workers", str(args.workers)])
            if args.transfer_budget is not None:
                words.extend(["--transfer-budget", str(args.transfer_budget)])
        line = command_line(words, powershell=os.name == "nt")
        if line:
            self.out.print(line, style="cyan", soft_wrap=True)
        else:
            self.out.print("路径含无法安全复制的字符，请手动核对参数。", style="yellow")

    def _recovery(self, owner: str, *, resume: bool = True) -> None:
        self.out.print(
            "仅在确认旧进程已停止且锁 ID 未变后，选择以下操作。", style="yellow"
        )
        if resume:
            self.out.print(
                "预算只对本次调用生效。恢复前按剩余额度设置 --transfer-budget，追加 --dry-run 可先预演。"
            )
            self.out.print("按文件恢复")
            self._command("resume", owner=owner)
        self.out.print("终止同步并移除锁，保留已提交文件。此操作不会停止其他进程。")
        self._command("abort", owner=owner)

    def report(self, report: dict) -> None:
        """A completed status check is the source of truth for takeover advice."""
        if self.out.is_terminal:
            if report.get("branch_created"):
                self.out.print("已新建独立 MS 分支", self.branch, style="green")
            elif report.get("branch_exists") is False:
                if report["target"]["visibility"] is None:
                    self.out.print("目标仓库不存在，查询未建仓。", style="yellow")
                else:
                    self.out.print(
                        "目标分支不存在，查询未创建分支。", self.branch, style="yellow"
                    )
            self.out.print(
                f"匹配 {report['matched']}   缺失 {len(report['missing'])}   "
                f"不一致 {len(report['mismatch'])}   目标独有 {len(report['extra'])}   "
                f"无法核验 {len(report['unverifiable'])}"
            )
            reasons = {
                "missing_source_digest": "此计划尚无源文件摘要",
                "missing_target_digest": "MS 未返回目标文件摘要",
                "missing_both_digests": "缺少源文件和目标文件摘要",
            }
            for path, code in report["unverifiable_reasons"].items():
                self.out.print(path, reasons[code], style="yellow")
            if report["completed"]:
                self.out.print(
                    "同步已完成，文件与成功基线一致，当前无锁。", style="green"
                )
            elif report["verified"]:
                self.out.print(
                    "文件一致，尚未确认同步完成。请核对成功记录和锁。", style="yellow"
                )
        self.lock_advice(report)

    def lock_advice(self, report: dict) -> None:
        """Offer takeover only for a confirmed matching lock."""
        lock = report["lock"]
        if lock and lock.get("matches_plan", True):
            self._recovery(lock["run_id"], resume=not report["extra"])
        elif lock:
            self.out.print(
                "当前锁与此计划或目标状态不匹配。请用原计划核对仓库和分支。",
                style="yellow",
            )

    def review(
        self, rows: list[dict], *, batches: bool = False, initialized: bool = False
    ) -> None:
        """Only offer exact, actionable paths from a validated comparison."""
        if not self.args.target:
            self.out.print(
                "旧计划已固定目标与策略。更改策略前请用 sync plan 重新规划。"
            )
            return
        if any(r["publish"] in ("BLOCKED", "EXTRA") for r in rows):
            self.out.print(
                "请核对缺失的摘要或目标独有文件。需要调整范围时请用 sync plan 重新规划。"
            )
            return
        paths = tuple(r["path"] for r in rows if r["publish"] == "CONFLICT")
        if paths:
            self.out.print(
                "仅在逐个核对并确认允许覆盖以下冲突路径后使用", style="yellow"
            )
        elif initialized:
            self.out.print("确认初始化内容后，先预演普通同步。")
        elif not batches:
            return
        if batches:
            self.out.print("以下预演假定允许分批发布，中间版本可见。")
        self._command("preview", overwrite=paths, batches=batches)
        self.out.print("核对预演结果、范围和预算后，去掉 --dry-run 再正式启动。")

    def failure(self, error: BaseException, executor: Executor | None = None) -> None:
        """Use an existing snapshot only. Error handling must not initiate requests."""
        if isinstance(error, TargetMissing):
            self.out.print(
                "如需建仓，请核对源许可并先预演。许可未识别时需补充 --license。"
            )
            self._command("preview", create=True)
            return
        if isinstance(error, BatchConsentRequired):
            self.review([], batches=True)
            return
        if isinstance(error, TargetLocked):
            self.branch = error.branch
        snap = getattr(executor, "current", None)
        if snap is not None:
            self.branch = snap.head.branch
        if executor is not None and executor.branch_created:
            self.out.print("已保留本次新建的 MS 分支", self.branch, style="yellow")
        if (
            snap is None
            and not isinstance(error, (TargetLocked, KeyboardInterrupt))
            and not (self.args.resume or self.args.abort)
        ):
            return
        self.out.print("先核对目标文件、成功记录和锁")
        self._command("status")
        if (
            executor is None
            or snap is None
            or executor.write_pending
            or not hasattr(executor, "run_id")
        ):
            return
        if isinstance(error, TargetInitialized):
            if not self.args.target or TOOLS.intersection(snap.tree):
                return
            try:
                bound = bind_snapshot(
                    executor.ms, executor.original, snap, executor.options
                )
            except ValueError:
                self._command("preview")
            else:
                self.review(bound["files"], initialized=True)
            return
        if isinstance(error, BudgetExceeded):
            self.out.print(
                "重试前请核对并调整 --transfer-budget。示例保留原预算。", style="yellow"
            )
        lock = snap.control.lock
        if lock:
            if lock["run_id"] != executor.run_id or not snap.matches_lock(
                executor.plan
            ):
                return
            mismatch = isinstance(error, AdoptionConflict)
            self._recovery(lock["run_id"], resume=not mismatch)
            if isinstance(error, AdoptionConflict) and self.args.target:
                self.out.print("终止后，若确认要覆盖此路径，请先重新预演。")
                self._command("preview", overwrite=(error.path,))
            return
        if any(executor.plan["summary"][k] for k in ("conflicts", "blocked", "extra")):
            self.review(executor.plan["files"])
        elif isinstance(error, BudgetExceeded):
            self._command("preview")
        elif (
            isinstance(error, KeyboardInterrupt)
            and not executor.transfer.metrics.commit_count
            and not (self.args.resume or self.args.abort)
        ):
            self.out.print("确认没有锁且尚未完成时，重新开始普通同步。")
            self._command("start")
