"""Read-only planning, status and independent verification."""

import hashlib
from dataclasses import dataclass, replace

from ..plans import patterns, selected
from .hf import HuggingFace
from .model import LOCK, STATE, TOOLS, File, Head, Tree, hex_id, revision
from .ms import ModelScope
from .plan import make_plan
from .state import Control, read_control, records, user_files

DEFAULT_HASH_BUDGET = 16 * 1024 * 1024


@dataclass
class HashBudget:
    """A cumulative cap for optional file reads, excluding tree and tool metadata."""

    remaining: int
    used: int = 0

    def fill(
        self,
        site: HuggingFace | ModelScope,
        commit: str,
        tree: Tree,
        scope: dict,
        *,
        rehash: bool = False,
    ) -> Tree:
        """Fill in missing digests first for small files, leaving the rest unknown."""
        out = tree.copy()
        for path in sorted(tree, key=lambda p: (tree[p].size, p)):
            f = tree[path]
            if path in TOOLS or not selected(path, scope) or (f.sha256 and not rehash):
                continue
            if f.size > self.remaining:
                if rehash:
                    out[path] = replace(f, sha256=None, evidence="unknown")
                continue
            self.remaining -= f.size
            self.used += f.size
            sha = hashlib.sha256()
            for chunk in site.read(commit, path, f.size):
                sha.update(chunk)
            out[path] = replace(f, sha256=sha.hexdigest(), evidence="computed")
        return out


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


def observe(
    ms: ModelScope, branch: str | None, *, allow_missing: bool = False
) -> Snapshot:
    """List files and state at the same pinned target commit."""
    return snapshot_at(ms, ms.head(branch, allow_missing=allow_missing))


def snapshot_at(ms: ModelScope, head: Head) -> Snapshot:
    """Read one already resolved immutable head without re-resolving the branch."""
    if head.commit is None:
        return Snapshot(head, {}, Control())
    tree = ms.tree(head.commit)
    return Snapshot(head, tree, read_control(ms, tree, head.commit, head.branch))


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
    allow_lfs_attributes: bool = False,
    hash_budget: int = DEFAULT_HASH_BUDGET,
) -> dict:
    """Collect metadata and limited raw hashes. Never POST or acquire locks."""
    if branch is not None:
        revision(branch)
    scope = {"allow": patterns(allow), "ignore": patterns(ignore)}
    commit, source = hf.snapshot(ref)
    user_files(source, source=True)
    target = observe(ms, branch, allow_missing=create_private)
    if target.control.lock:
        raise ValueError("目标已有锁，请先用原计划查询 status 并恢复")
    budget = HashBudget(hash_budget)
    source = budget.fill(hf, commit, source, scope)
    tree = target.tree
    if target.head.commit:
        tree = budget.fill(ms, target.commit, tree, scope)
        if ms.head(target.head.branch) != target.head:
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
        target=tree,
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


def compare(plan: dict, tree: Tree) -> dict:
    """Compare the entire declared scope, including skipped files, with fresh evidence."""
    expected = {r["path"]: File(**r["source"]) for r in plan["files"] if r["source"]}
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


def inspect_target(
    ms: ModelScope, plan: dict, *, hash_budget: int = 0, rehash: bool = False
) -> dict:
    """Read-only report. Never infer uncommitted upload progress from missing paths."""
    target = plan["target"]
    snap = observe(ms, target["branch"], allow_missing=target["commit"] is None)
    if snap.head.visibility != target["visibility"]:
        raise ValueError("目标可见性已变化")
    budget = HashBudget(hash_budget)
    tree = snap.tree
    if snap.head.commit:
        tree = budget.fill(ms, snap.commit, snap.tree, plan["scope"], rehash=rehash)
    report = compare(plan, tree)
    lock = snap.control.lock
    state = snap.control.state
    recorded = bool(
        state
        and not lock
        and state["plan_id"] == plan["plan_id"]
        and snap.tree[STATE].last_change == snap.head.commit
        and records(plan, state["content_commit"]) == (state, snap.control.manifest)
    )
    completed = None
    if (
        lock
        and lock["plan_id"] == plan["plan_id"]
        and lock["completed"] <= plan["summary"]["batches"]
        and snap.tree[LOCK].last_change == snap.head.commit
    ):
        completed = lock["completed"]
    elif recorded:
        completed = plan["summary"]["batches"]
    elif snap.head.commit == target["commit"]:
        completed = 0
    if ms.head(target["branch"], allow_missing=target["commit"] is None) != snap.head:
        raise ValueError("核验期间目标分支已移动")
    return {
        **report,
        "plan_id": plan["plan_id"],
        "commit": snap.head.commit,
        "hash_bytes": budget.used,
        "tools": sorted(TOOLS.intersection(snap.tree)),
        "lock": (
            {"run_id": lock["run_id"], "plan_id": lock["plan_id"]} if lock else None
        ),
        "committed_batches": completed,
        "visible_files": report["matched"]
        + len(report["mismatch"])
        + len(report["unverifiable"]),
        "target_moved": snap.head.commit != target["commit"],
        "uncommitted_blobs": "unknown",
        "baseline_recorded": recorded,
    }
