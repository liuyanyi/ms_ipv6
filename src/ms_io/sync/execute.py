"""Single-writer publishing and remote reconciliation, with no local progress database."""

import secrets
import time

from ..plans import canonical, selected
from .actions import check_budget, inline
from .attributes import ATTRIBUTES, check_append
from .hf import HuggingFace
from .http import CHUNK, RemoteError
from .model import LOCK, STATE, TOOLS, File, Head
from .ms import ModelScope
from .plan import SCHEMA_VERSION, outside_hash, validate_plan
from .snapshot import (
    Snapshot,
    TargetOptions,
    bind_snapshot,
    bind_target,
    compare,
    observe,
    snapshot_at,
)
from .state import Control, final_actions, lock_data, records, source_file, user_files
from .transfer import Transfer

# Keep the original 35.5 s total sleep allowance, limiting the longest
# gap between branch observations to four seconds. Never retry the POST.
POLL_DELAYS = (0, 0.5, 1, 2) + (4,) * 8


def check_sites(hf: HuggingFace, ms: ModelScope, plan: dict) -> None:
    """Never send credentials to a site selected only by a plan file."""
    if (hf.uri, hf.site) != (plan["source"]["uri"], plan["source"]["site"]) or (
        "target" in plan
        and (ms.uri, ms.site) != (plan["target"]["uri"], plan["target"]["site"])
    ):
        raise ValueError("执行站点或仓库与计划不符，请重新规划")


class Executor:
    """A remote lock detects stale writers. This is not compare-and-swap."""

    def __init__(
        self,
        hf: HuggingFace,
        ms: ModelScope,
        plan: dict,
        *,
        workers: int = 1,
        transfer_budget: int | None = None,
        options: TargetOptions | None = None,
    ):
        self.original = validate_plan(plan)
        check_sites(hf, ms, self.original)
        self.options = options or TargetOptions()
        if "target" in self.original and self.options != TargetOptions():
            raise ValueError("旧同步计划已固定目标和策略，不接受执行时修改")
        self.hf = hf
        self.ms = ms
        self.current: Snapshot
        self.workers = workers
        self.transfer_budget = transfer_budget

    def _begin_attempt(self, *, recovery: bool) -> None:
        """Only the remote checkpoint survives a previous run, including cancellation."""
        if not self.ms.headers:
            raise ValueError("同步写入需要 MODELSCOPE_API_TOKEN")
        if self.original["schema_version"] == SCHEMA_VERSION:
            if recovery and self.options != TargetOptions(branch=self.options.branch):
                raise ValueError("恢复或终止时不能改动原同步策略")
            self.plan, self.current = bind_target(
                self.ms, self.original, self.options, recovery=recovery
            )
        else:
            self.plan = self.original
            target = self.plan["target"]
            self.current = observe(
                self.ms,
                target["branch"],
                allow_missing=target["commit"] is None,
                require_private=self.plan["policy"]["create_private"] and not recovery,
            )
            if self.current.head.visibility != target["visibility"]:
                raise ValueError("目标可见性与计划不同")
        self._configure_transfer()
        self.run_id = secrets.token_hex(16)
        self.completed = 0
        self._validated_outside: str | None = None

    def _configure_transfer(self) -> None:
        """Use the resolved target actions for all source and PUT budgets."""
        self.target = self.plan["target"]
        self.branch = self.target["branch"]
        self.batches = self.plan["summary"]["batches"]
        self.transfer = Transfer(
            self.hf,
            self.ms,
            self.plan,
            self.workers,
            self._guard,
            transfer_budget=self.transfer_budget,
        )

    def _guard(self, expected_owner: str | None = None) -> None:
        # A full commit ID also pins the exact previously read lock bytes.
        head = self.ms.head(self.branch)
        if head != self.current.head:
            changes = []
            if head.commit and head.visibility == self.current.head.visibility:
                tree = self.ms.tree(head.commit)
                changes = sorted(
                    p
                    for p in tree.keys() | self.current.tree.keys()
                    if tree.get(p) != self.current.tree.get(p)
                )
            raise ValueError("目标分支头或可见性变化，已停止写入 " + ", ".join(changes))
        lock = self.current.control.lock
        if expected_owner is not None and not lock:
            raise ValueError("目标分支已无锁")
        if lock and lock["run_id"] != (expected_owner or self.run_id):
            raise ValueError("已失去锁")

    def _check_tree(self, completed: int) -> None:
        snap = self.current
        previous = snap.control
        if previous.fingerprint() != self.target["prior_state"]:
            raise ValueError("目标成功基线发生变化")
        baseline = previous.baseline(
            self.plan["source"]["uri"], self.plan["source"]["site"]
        )
        scope = self.plan["scope"]
        tree = user_files(snap.tree)
        changes = {p for p in tree if selected(p, scope)}
        for row in self.plan["files"]:
            path = row["path"]
            if row["baseline"] != baseline.get(path):
                raise ValueError(f"历史基线不一致 {path}")
            published = row["batch"] and row["batch"] <= completed
            if not published and row["target"] is None:
                continue
            expected = (
                source_file(row, self.transfer.git_sha256)
                if published
                else File(**row["target"])
            )
            actual = tree.get(path)
            if actual and (
                expected.matches(actual)
                or (row["publish"] == "EXTRA" and expected == actual)
            ):
                changes.discard(path)
            else:
                changes.add(path)
        if changes:
            raise ValueError("目标路径已变化或证据不足 " + ", ".join(sorted(changes)))
        self._check_outside(tree, completed)

    def _check_outside(self, tree: dict[str, File], completed: int) -> None:
        """Revalidate permitted additions cumulatively, including after takeover."""
        scope = self.plan["scope"]
        expected = self.target["outside"]
        actual = outside_hash(tree, scope)
        if actual == expected or actual == self._validated_outside:
            return
        start = self.target["commit"]
        original = user_files(self.ms.tree(start)) if start else {}
        if outside_hash(original, scope) != expected:
            raise ValueError("无法确认同步范围外的起始状态")
        current = user_files(tree)
        changed = {
            p
            for p in original.keys() | current.keys()
            if not selected(p, scope) and original.get(p) != current.get(p)
        }
        if changed == {ATTRIBUTES} and self.plan["policy"].get("allow_lfs_attributes"):
            paths = {
                row["path"]
                for row in self.plan["files"]
                if row["batch"]
                and row["batch"] <= completed
                and row["storage"] == "lfs"
            }
            check_append(
                self.ms,
                start,
                original.get(ATTRIBUTES),
                self.current.commit,
                current.get(ATTRIBUTES),
                paths,
            )
            self._validated_outside = actual
            return
        raise ValueError("范围外目标文件发生变化 " + ", ".join(sorted(changed)))

    def _commit(
        self,
        actions: list[dict],
        label: str,
        marker: dict | None,
        *,
        expected_owner: str | None = None,
    ) -> None:
        """Write once, then find the exact resulting marker even after a lost reply."""
        message = f"ms-io {label} " + self.plan["plan_id"]
        check_budget(actions, message)
        metrics = self.transfer.metrics
        start = time.monotonic()
        try:
            self._guard(expected_owner)
        finally:
            metrics.commit_guard_seconds += time.monotonic() - start
        before = self.current.commit
        start = time.monotonic()
        metrics.commit_count += 1
        metrics.commit_bytes += len(
            canonical({"actions": actions, "commit_message": message})
        )
        try:
            expected = self.ms.commit(self.branch, actions, message)
        except RemoteError as exc:
            if not exc.transient:
                raise
            expected = None
        finally:
            metrics.commit_seconds += time.monotonic() - start
        sent = time.monotonic()
        try:
            self._reconcile(actions, label, marker, before, expected)
        finally:
            metrics.commit_wait_seconds += time.monotonic() - sent

    def _poll_head(self, pause: float) -> Head:
        """Account for deliberate backoff independently of provider latency."""
        metrics = self.transfer.metrics
        if pause:
            start = time.monotonic()
            try:
                time.sleep(pause)
            finally:
                metrics.commit_sleep_seconds += time.monotonic() - start
        metrics.commit_polls += 1
        start = time.monotonic()
        try:
            return self.ms.head(self.branch)
        finally:
            metrics.commit_head_seconds += time.monotonic() - start

    def _reconcile(
        self,
        actions: list[dict],
        label: str,
        marker: dict | None,
        before: str,
        expected: str | None,
    ) -> None:
        """Accept only the observed new tip and its matching immutable records."""
        previous = self.current.control
        intended = (
            Control(*records(self.plan, before, self.transfer.git_sha256))
            if label == "verified"
            else Control(previous.state, previous.manifest, marker)
        )
        for pause in POLL_DELAYS:
            try:
                head = self._poll_head(pause)
                if head.visibility != self.target["visibility"]:
                    raise ValueError("发布期间仓库可见性已变化")
                if head.commit == before:
                    self.transfer.metrics.commit_stale_polls += 1
                    continue
                if expected and head.commit != expected:
                    raise ValueError("提交后出现计划外分支头")
                # Only a matching full commit ID permits digest-based readback.
                # Recover a lost reply by fetching the actual control records.
                snap = snapshot_at(self.ms, head, known=intended if expected else None)
            except RemoteError as exc:
                if exc.status != 404 and not exc.transient:
                    raise
                continue
            touched = {action["path"] for action in actions}
            unexpected = sorted(
                p
                for p in (snap.tree.keys() | self.current.tree.keys()) - touched
                if snap.tree.get(p) != self.current.tree.get(p)
            )
            if (
                unexpected == [ATTRIBUTES]
                and self.plan["policy"].get("allow_lfs_attributes")
                and ATTRIBUTES in snap.tree
                and snap.tree[ATTRIBUTES].last_change == snap.commit
            ):
                paths = {a["path"] for a in actions if a["type"] == "lfs"}
                check_append(
                    self.ms,
                    before,
                    self.current.tree.get(ATTRIBUTES),
                    snap.commit,
                    snap.tree[ATTRIBUTES],
                    paths,
                )
            elif unexpected:
                raise ValueError("提交期间存在计划外变化 " + ", ".join(unexpected))
            if marker is not None:
                if (
                    snap.control.lock != marker
                    or snap.tree[LOCK].last_change != snap.commit
                ):
                    continue
                if snap.control.fingerprint() != self.target["prior_state"]:
                    raise ValueError("发布期间成功基线已变化")
            elif label == "abort":
                if snap.tree != {
                    p: f for p, f in self.current.tree.items() if p != LOCK
                }:
                    continue
            elif (
                snap.control != intended or snap.tree[STATE].last_change != snap.commit
            ):
                continue
            if unexpected == [ATTRIBUTES]:
                # If the previous outside tree was the reviewed start, the
                # byte check above also proves the full cumulative append.
                # Later additions still require comparison with the start.
                scope = self.plan["scope"]
                if outside_hash(self.current.tree, scope) == self.target["outside"]:
                    self._validated_outside = outside_hash(snap.tree, scope)
            self.current = snap
            return
        raise ValueError(
            "提交结果未确认，禁止盲重试。请使用 ms-io sync status 核对目标和锁"
        )

    def _checkpoint(
        self, number: int, actions: list[dict], *, expected_owner: str | None = None
    ) -> None:
        old = self.current.control.lock
        marker = lock_data(
            self.plan,
            self.run_id,
            self.current.commit,
            number,
            old["created_at"] if old and old["run_id"] == self.run_id else None,
            # A PUT may require locking partway through preparing batch one.
            # Its staged hashes are not proof of published files.
            git_sha256=self.transfer.git_sha256 if number else {},
        )
        actions.append(inline(LOCK, canonical(marker), "update" if old else "create"))
        self._commit(
            actions,
            f"batch {number}" if len(actions) > 1 else "lock",
            marker,
            expected_owner=expected_owner,
        )
        self.completed = number

    def _require_lock(self, expected_run_id: str | None) -> dict:
        """Bind the operation to a validated lock at the observed branch head."""
        lock = self.current.control.lock
        if not lock:
            raise ValueError(
                "目标分支没有锁，不能恢复或终止。请用 ms-io sync status 核对文件与基线"
            )
        if not self.current.matches_lock(self.plan):
            raise ValueError("其他计划持锁，或锁与当前分支头或成功基线不符")
        if expected_run_id is not None and lock["run_id"] != expected_run_id:
            raise ValueError(
                "锁持有者与指定的 RUN_ID 不符，请重新查询 ms-io sync status"
            )
        return lock

    def _can_defer_lock(self) -> bool:
        """Bound preparation without a lock to one chunk of serial Git reads."""
        summary = self.plan["summary"]
        return (
            self.plan["schema_version"] == 2
            and self.target["commit"] is not None
            and self.batches <= 1
            and not summary["extra"]
            and not self.plan["policy"]["overwrite"]
            and summary["read_upper_bytes"] <= CHUNK
            and all(
                row["source"]["storage"] == "git" and not row.get("require_match")
                for row in self.plan["files"]
                if row["batch"]
            )
        )

    def _create_private(self) -> None:
        """Recheck absence. Never overwrite provider initialization on creation."""
        if (
            not self.plan["policy"]["create_private"]
            or self.ms.head(self.branch, allow_missing=True) != self.current.head
        ):
            raise ValueError("不允许创建目标仓库")
        self.ms.create_private(self.plan["policy"]["license"])
        self.current = observe(self.ms, self.branch)
        if self.current.head.visibility != "private":
            raise ValueError("新建仓库权限不符，请先核对目标仓库")
        if not self.current.tree:
            return
        if self.original["schema_version"] != SCHEMA_VERSION or any(
            path in TOOLS or selected(path, self.original["scope"])
            for path in self.current.tree
        ):
            raise ValueError("新建仓库含初始化内容，请先用 ms-io sync status 核对")
        # Only excluded initialization files exist. Pin the actual initial
        # commit so that outside-scope changes are checked even after takeover.
        self.plan = bind_snapshot(self.ms, self.original, self.current, self.options)
        self._configure_transfer()

    def _preflight(self, *, resume: bool, expected_run_id: str | None) -> bool:
        """Check the pinned start, recovery marker or existing success before writing."""
        target = self.target
        snap = self.current
        if resume or snap.control.lock:
            lock = self._require_lock(expected_run_id)
            if not resume:
                raise ValueError(
                    "目标分支已锁定。请先用 ms-io sync status 核对，确认旧进程已停止后"
                    "用 --resume 恢复或用 --abort 终止"
                )
            self.completed = lock["completed"]
            self.transfer.git_sha256.update(lock.get("git_sha256", {}))
        elif snap.head.commit is None:
            self._create_private()
        else:
            previous = (
                snap.control.recorded_digests(self.plan)
                if STATE in snap.tree and snap.tree[STATE].last_change == snap.commit
                else None
            )
            if previous is not None:
                self.transfer.git_sha256.update(previous)
                self.completed = self.batches
                return False
            if snap.commit != target["commit"]:
                self._check_tree(0)
                raise ValueError("目标起始提交与计划不同，请重新规划")
        self._check_tree(self.completed)
        return True

    def abort(self, *, expected_run_id: str | None = None) -> dict:
        """End the interrupted sync without rolling back files or advancing state."""
        self._begin_attempt(recovery=True)
        owner = self._require_lock(expected_run_id)["run_id"]
        self._commit([inline(LOCK, b"", "delete")], "abort", None, expected_owner=owner)
        self._guard()
        return {
            "aborted": True,
            "completed": False,
            "released": owner,
            "plan_id": self.plan["plan_id"],
            "commit": self.current.commit,
        }

    def _verify(self) -> dict:
        """Verify every file using the full listing just read at this exact commit."""
        tree = self.current.tree
        report = compare(self.plan, tree, self.transfer.git_sha256)
        for mismatch in report["mismatch"]:
            if self.transfer.lf_digests.get(mismatch["path"]) == mismatch["actual"]:
                mismatch["matches_after_crlf_to_lf"] = True
        self._check_outside(tree, self.completed)
        return report

    def run(self, *, resume: bool = False, expected_run_id: str | None = None) -> dict:
        """Start an unlocked plan or explicitly resume a matching checkpoint."""
        wall = time.monotonic()
        cpu = time.process_time()
        if expected_run_id is not None and not resume:
            raise ValueError("指定 RUN_ID 时必须明确恢复或终止")
        self._begin_attempt(recovery=resume)
        summary = self.plan["summary"]
        if summary["blocked"] or summary["conflicts"]:
            details = "，".join(
                f"{row['path']} ({row['reason']})"
                for row in self.plan["files"]
                if row["publish"] in ("BLOCKED", "CONFLICT")
            )
            raise ValueError("存在未解决的冲突或缺失证据，无法执行 " + details)
        active = self._preflight(resume=resume, expected_run_id=expected_run_id)
        metrics = self.transfer.metrics
        summary = self.plan["summary"]
        metrics.preflight_seconds = time.monotonic() - wall
        if active:
            lock = self.current.control.lock
            if lock or not self._can_defer_lock():
                self._checkpoint(
                    self.completed, [], expected_owner=lock["run_id"] if lock else None
                )
            elif self.batches:
                # An inline update or confirmed pointer can create the lock and
                # record the entire first batch in the same guarded commit.
                self.transfer.lock_before_put = lambda: self._checkpoint(0, [])
            for number in range(self.completed + 1, self.batches + 1):
                self._checkpoint(number, self.transfer.batch(number))
                if number < self.batches:
                    self._check_tree(number)
        start = time.monotonic()
        report = self._verify()
        metrics.verify_seconds = time.monotonic() - start
        content_commit = (
            self.current.commit
            if active
            else (self.current.control.state or {})["content_commit"]
        )
        if active and report["verified"]:
            self._commit(
                final_actions(
                    self.plan,
                    content_commit,
                    self.transfer.git_sha256,
                    release_lock=self.current.control.lock is not None,
                ),
                "verified",
                None,
            )
        # The final commit already guards the head before writing. Also check
        # the returned tip on verification failure and on read-only replay.
        start = time.monotonic()
        self._guard()
        metrics.final_check_seconds = time.monotonic() - start
        elapsed = time.monotonic() - wall
        return {
            **report,
            "plan_id": self.plan["plan_id"],
            "target": {
                k: self.target[k] for k in ("uri", "site", "branch", "visibility")
            },
            "content_commit": content_commit,
            "commit": self.current.commit,
            "baseline_recorded": self.current.control.lock is None,
            "completed": report["verified"] and self.current.control.lock is None,
            "lock": self.current.control.lock,
            "committed_batches": self.completed,
            "seconds": elapsed,
            "cpu_seconds": time.process_time() - cpu,
            "effective_bytes_per_second": (
                metrics.uploaded_bytes + metrics.inline_bytes
            )
            / elapsed
            if elapsed and active
            else 0,
            "skipped_bytes": summary["skip_bytes"],
            "transfers": self.transfer.realized,
            **metrics.report(),
        }
