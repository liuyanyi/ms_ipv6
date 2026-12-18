"""Read-only planning and file comparison against a pinned target snapshot."""

from dataclasses import dataclass, replace

from ..plans import selected
from .hf import HuggingFace
from .model import LOCK, STATE, TOOLS, File, Head, Tree, hex_id, revision
from .ms import ModelScope
from .plan import (
    CREATION_LICENSES,
    SCHEMA_VERSION,
    BatchConsentRequired,
    make_plan,
    make_source_plan,
)
from .state import Control, git_digest_paths, read_control, source_file, user_files


@dataclass
class Snapshot:
    """One immutable target observation."""

    head: Head
    tree: Tree
    control: Control

    @property
    def commit(self) -> str:
        """A required commit for existing targets."""
        return hex_id(self.head.commit, 40)

    def replay_digests(self, plan: dict) -> dict[str, str] | None:
        """Only an unchanged success at the branch tip suppresses all transfers."""
        if (
            self.control.lock
            or STATE not in self.tree
            or self.tree[STATE].last_change != self.commit
        ):
            return None
        return self.control.recorded_digests(plan)

    def matches_lock(self, plan: dict) -> bool:
        """Accept the same checkpoint for status, resume and abort."""
        lock = self.control.lock
        target = plan["target"]
        return (
            lock is not None
            and lock["plan_id"] == plan["plan_id"]
            and lock.get("binding") == plan.get("binding")
            and lock["source_commit"] == plan["source"]["commit"]
            and lock["target_start"] == target["commit"]
            and lock["completed"] <= plan["summary"]["batches"]
            and lock.get("git_sha256", {}).keys()
            == git_digest_paths(plan, lock["completed"])
            and self.head.branch == target["branch"]
            and self.head.visibility == target["visibility"]
            and self.control.fingerprint() == target["prior_state"]
            and self.tree[LOCK].last_change == self.commit
        )


class TargetLocked(ValueError):
    """Expose the observed branch without treating its owner as a valid match."""

    def __init__(self, branch: str):
        self.branch = branch
        super().__init__(
            "目标分支已锁定。请先用 ms-io sync status 核对，确认旧进程已停止后"
            "用 --resume 恢复或用 --abort 终止"
        )


class TargetMissing(ValueError):
    """An authenticated lookup confirmed the target does not exist."""


def observe(
    ms: ModelScope,
    branch: str | None,
    *,
    allow_missing: bool = False,
    require_private: bool = False,
) -> Snapshot:
    """List files and state at the same pinned target commit."""
    head = ms.head(branch, allow_missing=allow_missing)
    if require_private and head.visibility != "private":
        raise ValueError(
            f"--create-private 仅允许私有目标。{ms.uri} 已存在且可见性为 "
            f"{head.visibility}，已停止。请核对仓库地址和可见性"
        )
    return snapshot_at(ms, head)


def snapshot_at(
    ms: ModelScope, head: Head, *, known: Control | None = None
) -> Snapshot:
    """Read one already resolved immutable head without re-resolving the branch."""
    if head.commit is None:
        return Snapshot(head, {}, Control())
    tree = ms.tree(head.commit)
    return Snapshot(head, tree, read_control(ms, tree, head.commit, head.branch, known))


def plan_from_hf(
    hf: HuggingFace,
    *,
    ref: str | None = None,
    allow: list[str] | None = None,
    ignore: list[str] | None = None,
) -> dict:
    """Resolve only HF metadata. The caller does not need an MS client or token."""
    commit, source, declared = hf.snapshot_with_license(ref)
    return make_source_plan(
        source_uri=hf.uri,
        source_site=hf.site,
        ref=ref,
        commit=commit,
        source=source,
        license_id=CREATION_LICENSES.get(declared or ""),
        allow=allow,
        ignore=ignore,
    )


@dataclass(frozen=True)
class TargetOptions:
    """Execution choices which cannot be inferred from an HF source listing."""

    branch: str | None = None
    overwrite: list[str] | None = None
    create_private: bool = False
    license_id: str | None = None
    allow_batches: bool = False

    def __post_init__(self) -> None:
        if self.branch is not None:
            revision(self.branch)
        if self.license_id is not None and not self.create_private:
            raise ValueError("--license 需与 --create-private 一起使用")


def bind_snapshot(
    ms: ModelScope, plan: dict, start: Snapshot, options: TargetOptions
) -> dict:
    """Use the same three-way comparison on first start and cross-machine recovery."""
    if start.control.lock:
        raise ValueError("目标起点已存在锁，不能开始同步")
    source = plan["source"]
    missing = start.head.commit is None
    if missing and not options.create_private:
        raise TargetMissing("目标仓库不存在，需要新建私有仓库时请使用 --create-private")
    license_id = (
        options.license_id if options.license_id is not None else plan["license"]
    )
    return make_plan(
        source_uri=source["uri"],
        source_site=source["site"],
        ref=source["revision"],
        commit=source["commit"],
        source={r["path"]: File(**r["source"]) for r in plan["files"]},
        target_uri=ms.uri,
        target_site=ms.site,
        head=start.head,
        target=start.tree,
        baseline=start.control.baseline(source["uri"], source["site"]),
        prior_state=start.control.fingerprint(),
        allow=plan["scope"]["allow"],
        ignore=plan["scope"]["ignore"],
        overwrite=options.overwrite,
        create_private=missing,
        license_id=license_id if missing else None,
        allow_batches=options.allow_batches,
        source_plan_id=plan["plan_id"],
    )


def _restore(ms: ModelScope, plan: dict, snap: Snapshot) -> dict | None:
    """Restore only a matching execution. Never infer recovery from today's diff."""
    record = snap.control.lock or snap.control.state
    if not record or record["plan_id"] != plan["plan_id"] or "binding" not in record:
        return None
    binding = record["binding"]
    target = binding["target"]
    if (target["uri"], target["site"], target["branch"], target["visibility"]) != (
        ms.uri,
        ms.site,
        snap.head.branch,
        snap.head.visibility,
    ):
        return None
    policy = binding["policy"]
    start = snapshot_at(
        ms,
        Head(target["branch"], target["visibility"], target["commit"]),
        known=snap.control,
    )
    restored = bind_snapshot(
        ms,
        plan,
        start,
        TargetOptions(
            overwrite=policy["overwrite"],
            create_private=policy["create_private"],
            license_id=policy.get("license"),
            allow_batches=policy["publication"] == "batched",
        ),
    )
    if restored["binding"] != binding:
        raise ValueError("无法复现原同步的目标起点、策略或文件动作")
    return restored


def bind_target(
    ms: ModelScope,
    plan: dict,
    options: TargetOptions,
    *,
    recovery: bool,
    preview: bool = False,
) -> tuple[dict, Snapshot]:
    """Pin MS once per invocation, before creation, transfers or lock acquisition."""
    if "target" in plan:
        if options != TargetOptions():
            raise ValueError("旧同步计划已固定目标和策略，不接受执行时修改")
        target = plan["target"]
        if (ms.uri, ms.site) != (target["uri"], target["site"]):
            raise ValueError("执行站点或仓库与计划不符，请重新规划")
        snap = observe(
            ms,
            target["branch"],
            allow_missing=target["commit"] is None,
            require_private=plan["policy"]["create_private"] and not recovery,
        )
        if snap.head.visibility != target["visibility"]:
            raise ValueError("目标可见性与计划不同")
        return plan, snap
    snap = observe(
        ms, options.branch, allow_missing=True, require_private=options.create_private
    )
    if snap.control.lock:
        if not recovery:
            raise TargetLocked(snap.head.branch)
        restored = _restore(ms, plan, snap)
        if restored is None:
            raise ValueError("其他计划持锁，或锁与当前目标仓库、分支或可见性不符")
        return restored, snap
    if recovery:
        raise ValueError(
            "目标分支没有锁，不能恢复或终止。请用 ms-io sync status 核对文件与基线"
        )
    state = snap.control.state
    if (
        state
        and state["plan_id"] == plan["plan_id"]
        and snap.tree[STATE].last_change == snap.commit
    ):
        restored = _restore(ms, plan, snap)
        if restored is None:
            raise ValueError("目标分支或可见性与成功记录不符")
        return restored, snap
    try:
        return bind_snapshot(ms, plan, snap, options), snap
    except BatchConsentRequired:
        if not preview:
            raise
        # Only a read-only projection may show the hypothetical split before
        # consent. Use the same snapshot and never persist this binding.
        return bind_snapshot(ms, plan, snap, replace(options, allow_batches=True)), snap


def plan_from_sites(
    hf: HuggingFace,
    ms: ModelScope,
    *,
    ref: str | None = None,
    branch: str | None = None,
    allow: list[str] | None = None,
    ignore: list[str] | None = None,
    overwrite: list[str] | None = None,
    create_private: bool = False,
    license_id: str | None = None,
    allow_batches: bool = False,
    allow_lfs_attributes: bool | None = None,
) -> dict:
    """Read only provider listings and control records, never model payloads."""
    if ref is not None:
        revision(ref)
    if branch is not None:
        revision(branch)
    target = observe(
        ms, branch, allow_missing=create_private, require_private=create_private
    )
    if target.control.lock:
        raise ValueError(
            "目标分支已锁定，请用原计划查询 ms-io sync status，确认旧进程已停止后再恢复或终止"
        )
    commit, source, declared = hf.snapshot_with_license(ref)
    if target.head.commit is None and create_private and license_id is None:
        license_id = CREATION_LICENSES.get(declared or "")
        if not license_id:
            raise ValueError(
                "无法从 HF 元数据确定唯一且可识别的建仓许可，请核对源仓库后用 --license 指定"
            )
    user_files(source, source=True)
    if target.head.commit and ms.head(target.head.branch) != target.head:
        raise ValueError("规划期间目标发生变更")
    return make_plan(
        source_uri=hf.uri,
        source_site=hf.site,
        ref=ref,
        commit=commit,
        source=source,
        target_uri=ms.uri,
        target_site=ms.site,
        head=target.head,
        target=target.tree,
        baseline=target.control.baseline(hf.uri, hf.site),
        prior_state=target.control.fingerprint(),
        allow=allow,
        ignore=ignore,
        overwrite=overwrite,
        create_private=create_private,
        license_id=license_id,
        allow_batches=allow_batches,
        allow_lfs_attributes=allow_lfs_attributes,
    )


def compare(plan: dict, tree: Tree, git_sha256: dict[str, str] | None = None) -> dict:
    """Compare the entire declared scope, including skipped files, with fresh evidence."""
    hashes = git_sha256 or {}
    expected = {r["path"]: source_file(r, hashes) for r in plan["files"] if r["source"]}
    actual = {p: f for p, f in user_files(tree).items() if selected(p, plan["scope"])}
    report: dict = {
        "missing": [],
        "extra": [],
        "mismatch": [],
        "unverifiable": [],
        "unverifiable_reasons": {},
        "matched": 0,
        "evidence": {},
    }
    for path in sorted(expected.keys() | actual.keys()):
        src, dst = expected.get(path), actual.get(path)
        if not src:
            report["extra"].append(path)
        elif not dst:
            report["missing"].append(path)
        elif src.size != dst.size or (
            src.sha256 and dst.sha256 and not src.matches(dst)
        ):
            report["mismatch"].append(
                {"path": path, "expected": src.identity(), "actual": dst.identity()}
            )
        elif not src.sha256 or not dst.sha256:
            report["unverifiable"].append(path)
            if not src.sha256 and not dst.sha256:
                reason = "missing_both_digests"
            elif not src.sha256:
                reason = "missing_source_digest"
            else:
                reason = "missing_target_digest"
            report["unverifiable_reasons"][path] = reason
        else:
            report["matched"] += 1
        if dst:
            report["evidence"][path] = dst.evidence
    report["verified"] = not any(
        report[k] for k in ("missing", "extra", "mismatch", "unverifiable")
    )
    return report


def inspect_target(ms: ModelScope, plan: dict, *, branch: str | None = None) -> dict:
    """Compare files against the plan and report the lock without changing it."""
    if plan["schema_version"] == SCHEMA_VERSION:
        if branch is not None:
            revision(branch)
        snap = observe(ms, branch, allow_missing=True)
        if snap.control.lock:
            plan = _restore(ms, plan, snap) or plan
        elif (
            (state := snap.control.state)
            and state["plan_id"] == plan["plan_id"]
            and "binding" in state
        ):
            # The successful manifest already attests the complete source
            # scope. A file comparison does not need the historical MS tree.
            binding = state["binding"]
            plan = {**plan, "target": binding["target"], "binding": binding}
    else:
        if branch is not None:
            raise ValueError("旧同步计划已固定目标分支")
        target = plan["target"]
        snap = observe(ms, target["branch"], allow_missing=target["commit"] is None)
    target = plan.get("target")
    if target and snap.head.visibility != target["visibility"]:
        raise ValueError("目标可见性已变化")
    lock = snap.control.lock
    matches = target is not None and snap.matches_lock(plan)
    hashes = snap.control.recorded_digests(plan) if target else None
    recorded = bool(
        hashes is not None
        and not lock
        and snap.tree[STATE].last_change == snap.head.commit
    )
    committed_batches = None
    if lock:
        if matches:
            committed_batches = lock["completed"]
            hashes = lock.get("git_sha256", {})
    elif recorded:
        committed_batches = plan.get("binding", plan["summary"])["batches"]
    elif target is None or snap.head.commit == target["commit"]:
        committed_batches = 0
    report = compare(plan, snap.tree, hashes)
    if ms.head(snap.head.branch, allow_missing=snap.head.commit is None) != snap.head:
        raise ValueError("核验期间目标分支已移动")
    return {
        **report,
        "plan_id": plan["plan_id"],
        "target": {
            "uri": ms.uri,
            "site": ms.site,
            "branch": snap.head.branch,
            "visibility": snap.head.visibility if snap.head.commit else None,
        },
        "commit": snap.head.commit,
        "tools": sorted(TOOLS.intersection(snap.tree)),
        "lock": (
            {
                "run_id": lock["run_id"],
                "plan_id": lock["plan_id"],
                "matches_plan": matches,
            }
            if lock
            else None
        ),
        "committed_batches": committed_batches,
        "visible_files": report["matched"]
        + len(report["mismatch"])
        + len(report["unverifiable"]),
        "target_moved": snap.head.commit != target["commit"] if target else None,
        "uncommitted_blobs": "unknown",
        "baseline_recorded": recorded,
        "completed": report["verified"] and recorded and lock is None,
    }
