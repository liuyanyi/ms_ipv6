"""Read-only planning and file comparison against a pinned target snapshot."""

from dataclasses import dataclass

from modelscope_hub.constants import License

from ..plans import selected
from .hf import HuggingFace
from .model import LOCK, STATE, TOOLS, Head, Tree, hex_id, revision
from .ms import ModelScope
from .plan import make_plan
from .state import Control, git_digest_paths, read_control, source_file, user_files

# Never choose an SDK default or translate a custom license into "Other".
_CREATION_LICENSES = {
    item.value.lower(): item.value for item in License if item != License.OTHER
}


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

    def matches_lock(self, plan: dict) -> bool:
        """Accept the same checkpoint for status, resume and abort."""
        lock = self.control.lock
        target = plan["target"]
        return (
            lock is not None
            and lock["plan_id"] == plan["plan_id"]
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


def observe(
    ms: ModelScope, branch: str | None, *, allow_missing: bool = False
) -> Snapshot:
    """List files and state at the same pinned target commit."""
    return snapshot_at(ms, ms.head(branch, allow_missing=allow_missing))


def snapshot_at(
    ms: ModelScope, head: Head, *, known: Control | None = None
) -> Snapshot:
    """Read one already resolved immutable head without re-resolving the branch."""
    if head.commit is None:
        return Snapshot(head, {}, Control())
    tree = ms.tree(head.commit)
    return Snapshot(head, tree, read_control(ms, tree, head.commit, head.branch, known))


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
    target = observe(ms, branch, allow_missing=create_private)
    if target.control.lock:
        raise ValueError(
            "目标分支已锁定，请用原计划查询 ms-io sync status，确认旧进程已停止后再恢复或终止"
        )
    commit, source, declared = hf.snapshot_with_license(ref)
    if target.head.commit is None and create_private and license_id is None:
        license_id = _CREATION_LICENSES.get(declared or "")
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
        else:
            report["matched"] += 1
        if dst:
            report["evidence"][path] = dst.evidence
    report["verified"] = not any(
        report[k] for k in ("missing", "extra", "mismatch", "unverifiable")
    )
    return report


def inspect_target(ms: ModelScope, plan: dict) -> dict:
    """Compare files against the plan and report the lock without changing it."""
    target = plan["target"]
    snap = observe(ms, target["branch"], allow_missing=target["commit"] is None)
    if snap.head.visibility != target["visibility"]:
        raise ValueError("目标可见性已变化")
    lock = snap.control.lock
    matches = snap.matches_lock(plan)
    hashes = snap.control.recorded_digests(plan)
    recorded = bool(
        hashes is not None
        and not lock
        and snap.tree[STATE].last_change == snap.head.commit
    )
    completed = None
    if lock:
        completed = lock["completed"] if matches else None
        if matches:
            hashes = lock.get("git_sha256", {})
    elif recorded:
        completed = plan["summary"]["batches"]
    elif snap.head.commit == target["commit"]:
        completed = 0
    report = compare(plan, snap.tree, hashes)
    if ms.head(target["branch"], allow_missing=target["commit"] is None) != snap.head:
        raise ValueError("核验期间目标分支已移动")
    return {
        **report,
        "plan_id": plan["plan_id"],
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
        "committed_batches": completed,
        "visible_files": report["matched"]
        + len(report["mismatch"])
        + len(report["unverifiable"]),
        "target_moved": snap.head.commit != target["commit"],
        "uncommitted_blobs": "unknown",
        "baseline_recorded": recorded,
    }
