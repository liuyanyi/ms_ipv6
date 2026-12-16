"""Single-writer publishing and remote reconciliation, with no local progress database."""

import secrets
import time

from ..plans import canonical, selected
from .actions import check_budget, inline
from .attributes import ATTRIBUTES, check_append
from .hf import HuggingFace
from .http import RemoteError
from .model import LOCK, STATE, File
from .ms import ModelScope
from .plan import outside_hash, validate_plan
from .snapshot import (
    DEFAULT_HASH_BUDGET,
    HashBudget,
    Snapshot,
    compare,
    observe,
    snapshot_at,
)
from .state import final_actions, lock_data, records, user_files
from .transfer import Transfer


def check_sites(hf: HuggingFace, ms: ModelScope, plan: dict) -> None:
    """Never send credentials to a site selected only by a plan file."""
    if (hf.uri, hf.site, ms.uri, ms.site) != (
        plan["source"]["uri"],
        plan["source"]["site"],
        plan["target"]["uri"],
        plan["target"]["site"],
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
        hash_budget: int = DEFAULT_HASH_BUDGET,
        transfer_budget: int | None = None,
    ):
        self.plan = validate_plan(plan)
        check_sites(hf, ms, self.plan)
        self.ms = ms
        self.target = self.plan["target"]
        self.branch = self.target["branch"]
        self.current: Snapshot
        self.budget = HashBudget(hash_budget)
        self.transfer = Transfer(
            hf, ms, self.plan, workers, self._guard, transfer_budget=transfer_budget
        )
        self.run_id = secrets.token_hex(16)
        self.batches = self.plan["summary"]["batches"]
        self.completed = 0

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
        tree = self.budget.fill(self.ms, snap.commit, user_files(snap.tree), scope)
        changes = {p for p in tree if selected(p, scope)}
        for row in self.plan["files"]:
            path = row["path"]
            if row["baseline"] != baseline.get(path):
                raise ValueError(f"历史基线不一致 {path}")
            published = row["batch"] and row["batch"] <= completed
            expected = row["source"] if published else row["target"]
            actual = tree.get(path)
            if expected is None:
                continue
            if actual and (
                File(**expected).matches(actual)
                or (row["publish"] == "EXTRA" and expected == actual.json())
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
        if outside_hash(tree, scope) == expected:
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
            return
        raise ValueError("范围外目标文件发生变化 " + ", ".join(sorted(changed)))

    def _commit(
        self,
        actions: list[dict],
        label: str,
        marker: dict | None,
        *,
        take_over: str | None = None,
    ) -> None:
        """Write once, then find the exact resulting marker even after a lost reply."""
        message = f"ms-io {label} " + self.plan["plan_id"]
        check_budget(actions, message)
        self._guard(take_over)
        before = self.current.commit
        start = time.monotonic()
        metrics = self.transfer.metrics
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
        for pause in (0, 0.5, 1, 2, 4, 6, 10, 12):
            time.sleep(pause)
            metrics.commit_polls += 1
            try:
                head = self.ms.head(self.branch)
                if head.visibility != self.target["visibility"]:
                    raise ValueError("发布期间仓库可见性已变化")
                if head.commit == before:
                    continue
                if expected and head.commit != expected:
                    raise ValueError("提交后出现计划外分支头")
                snap = snapshot_at(self.ms, head)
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
            elif label == "release":
                if snap.tree != {
                    p: f for p, f in self.current.tree.items() if p != LOCK
                }:
                    continue
            elif not self._success(snap, before):
                continue
            self.current = snap
            metrics.commit_wait_seconds += time.monotonic() - sent
            return
        raise ValueError("提交结果未确认，禁止盲重试。请使用 status 核对目标和锁")

    def _success(self, snap: Snapshot, content_commit: str) -> bool:
        state, manifest = records(self.plan, content_commit)
        return (
            snap.control.lock is None
            and snap.control.state == state
            and snap.control.manifest == manifest
            and snap.tree[STATE].last_change == snap.commit
        )

    def _checkpoint(
        self, number: int, actions: list[dict], *, take_over: str | None = None
    ) -> None:
        old = self.current.control.lock
        marker = lock_data(
            self.plan,
            self.run_id,
            self.current.commit,
            number,
            old["created_at"] if old and old["run_id"] == self.run_id else None,
        )
        actions.append(inline(LOCK, canonical(marker), "update" if old else "create"))
        self._commit(
            actions,
            f"batch {number}" if len(actions) > 1 else "lock",
            marker,
            take_over=take_over,
        )
        self.completed = number

    def _acquire(self, take_over: str | None) -> bool:
        target = self.target
        self.current = observe(
            self.ms, self.branch, allow_missing=target["commit"] is None
        )
        if self.current.head.visibility != target["visibility"]:
            raise ValueError("目标可见性与计划不同")
        if self.current.head.commit is None:
            if (
                take_over
                or not self.plan["policy"]["create_private"]
                or self.ms.head(self.branch, allow_missing=True) != self.current.head
            ):
                raise ValueError("不允许创建目标仓库")
            self.ms.create_private(self.plan["policy"]["license"])
            self.current = observe(self.ms, self.branch)
            if self.current.head.visibility != "private" or self.current.tree:
                raise ValueError("新建仓库含初始化内容或权限不符，请重新规划")
        else:
            snap = self.current
            state = snap.control.state
            if state and self._success(snap, state["content_commit"]):
                self.completed = self.batches
                return False
            lock = snap.control.lock
            if lock:
                self._validate_lock()
                if take_over != lock["run_id"]:
                    raise ValueError(
                        "目标已锁定，请先确认旧进程停止，再用 --take-over "
                        + lock["run_id"]
                    )
                self.completed = lock["completed"]
            elif take_over or snap.commit != target["commit"]:
                self._check_tree(0)
                raise ValueError("目标起始提交与计划不同，或接管锁不存在")
        self._check_tree(self.completed)
        self._checkpoint(self.completed, [], take_over=take_over)
        return True

    def _validate_lock(self) -> None:
        snap = self.current
        lock = snap.control.lock
        if (
            not lock
            or lock["plan_id"] != self.plan["plan_id"]
            or lock["source_commit"] != self.plan["source"]["commit"]
            or lock["target_start"] != self.target["commit"]
            or lock["completed"] > self.batches
            or snap.head.visibility != self.target["visibility"]
            or snap.control.fingerprint() != self.target["prior_state"]
            or snap.tree[LOCK].last_change != snap.commit
        ):
            raise ValueError("其他计划持锁，或锁与当前分支头不符")

    def release(self, run_id: str, *, single_writer: bool) -> dict:
        """Explicitly abandon a failed run. Preserve model bytes and the prior baseline."""
        if not single_writer or not self.ms.headers:
            raise ValueError("释放锁需令牌和显式 --single-writer")
        self.current = observe(self.ms, self.branch)
        self._validate_lock()
        if (self.current.control.lock or {}).get("run_id") != run_id:
            raise ValueError("锁持有者与指定的 RUN_ID 不符")
        self._commit([inline(LOCK, b"", "delete")], "release", None, take_over=run_id)
        self._guard()
        return {
            "released": run_id,
            "plan_id": self.plan["plan_id"],
            "commit": self.current.commit,
        }

    def _verify(self) -> dict:
        """Re-list, including all SKIP and REUSE files. Read only fixed content."""
        tree = self.ms.tree(self.current.commit)
        tree = self.budget.fill(self.ms, self.current.commit, tree, self.plan["scope"])
        report = compare(self.plan, tree)
        for mismatch in report["mismatch"]:
            if self.transfer.lf_digests.get(mismatch["path"]) == mismatch["actual"]:
                mismatch["matches_after_crlf_to_lf"] = True
        report["hash_bytes"] = self.budget.used
        self._check_outside(tree, self.completed)
        self._guard()
        return report

    def run(self, *, single_writer: bool, take_over: str | None = None) -> dict:
        """Reconcile a reviewed plan. Refuse to write without explicit exclusion."""
        wall = time.monotonic()
        cpu = time.process_time()
        if not single_writer or not self.ms.headers:
            raise ValueError("同步写入需 MODELSCOPE_API_TOKEN 和显式 --single-writer")
        summary = self.plan["summary"]
        if summary["blocked"] or summary["conflicts"]:
            raise ValueError("存在未解决的冲突或缺失证据，无法执行")
        active = self._acquire(take_over)
        if active:
            for number in range(self.completed + 1, self.batches + 1):
                self._checkpoint(number, self.transfer.batch(number))
                if number < self.batches:
                    self._check_tree(number)
        report = self._verify()
        content_commit = (
            self.current.commit
            if active
            else (self.current.control.state or {})["content_commit"]
        )
        if active and report["verified"]:
            self._commit(final_actions(self.plan, content_commit), "verified", None)
            self._guard()
        elapsed = time.monotonic() - wall
        metrics = self.transfer.metrics
        return {
            **report,
            "plan_id": self.plan["plan_id"],
            "content_commit": content_commit,
            "commit": self.current.commit,
            "baseline_recorded": self.current.control.lock is None,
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
