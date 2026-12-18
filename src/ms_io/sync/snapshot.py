"""Read-only planning and file comparison against a pinned target snapshot."""

from dataclasses import dataclass, field, replace

from ..plans import selected
from .attributes import ATTRIBUTES, is_initial_template, permits_rules
from .git_refs import EMPTY_COMMIT
from .hf import HuggingFace
from .model import LOCK, STATE, TOOLS, File, Head, Tree, hex_id, revision
from .ms import EmptyAfterAbort, ModelScope, NewBranch
from .plan import (
    CREATION_LICENSES,
    SCHEMA_VERSION,
    BatchConsentRequired,
    branch_mapping,
    make_branch_plan,
    make_plan,
    make_source_plan,
    outside_hash,
)
from .state import (
    Control,
    creation_license,
    git_digest_paths,
    read_control,
    source_file,
    user_files,
)


@dataclass
class Snapshot:
    """One immutable target observation."""

    head: Head
    tree: Tree
    control: Control
    new_branch: NewBranch | None = None
    _origin: "Snapshot | None" = field(
        default=None, init=False, repr=False, compare=False
    )

    def origin(self, ms: ModelScope, head: Head) -> "Snapshot":
        """Reuse only the fixed historical tree for this observed lock or success."""
        if self._origin is None or self._origin.head != head:
            self._origin = snapshot_at(ms, head, known=self.control)
        return self._origin

    @property
    def missing_repo(self) -> bool:
        return self.new_branch.new_repo if self.new_branch else self.head.commit is None

    @property
    def observed_commit(self) -> str | None:
        """Never expose the proposed empty root as an observed remote commit."""
        return None if self.new_branch else self.head.commit

    def unchanged(self, ms: ModelScope) -> bool:
        if self.new_branch:
            return (
                ms.branch_start(self.head.branch, allow_missing=self.missing_repo)
                == self.new_branch
            )
        return ms.head(self.head.branch, allow_missing=self.missing_repo) == self.head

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

    def require_lock(self, plan: dict, expected_run_id: str | None) -> dict:
        """Bind the operation to a validated lock at the observed branch head."""
        lock = self.control.lock
        if not lock:
            raise ValueError(
                "目标分支没有锁，不能恢复或终止。请用 ms-io sync status 核对文件与基线"
            )
        if not self.matches_lock(plan):
            raise ValueError("其他计划持锁，或锁与当前分支头或成功基线不符")
        if expected_run_id is not None and lock["run_id"] != expected_run_id:
            raise ValueError(
                "锁持有者与指定的 RUN_ID 不符，请重新查询 ms-io sync status"
            )
        return lock

    def check_files(
        self, plan: dict, completed: int, git_sha256: dict[str, str]
    ) -> None:
        """Validate the prior baseline and every path at a publication checkpoint."""
        previous = self.control
        if previous.fingerprint() != plan["target"]["prior_state"]:
            raise ValueError("目标成功基线发生变化")
        baseline = previous.baseline(plan["source"]["uri"], plan["source"]["site"])
        scope = plan["scope"]
        tree = user_files(self.tree)
        changes = {p for p in tree if selected(p, scope)}
        for row in plan["files"]:
            path = row["path"]
            if row["baseline"] != baseline.get(path):
                raise ValueError(f"历史基线不一致 {path}")
            published = row["batch"] and row["batch"] <= completed
            if not published and row["target"] is None:
                continue
            expected = (
                source_file(row, git_sha256) if published else File(**row["target"])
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

    def pending_attributes(
        self,
        ms: ModelScope,
        plan: dict,
        completed: int,
        *,
        validated: str | None = None,
    ) -> tuple[File | None, File | None, set[str]] | None:
        """Allow only a candidate LFS append. Only execution may inspect its bytes."""
        tree = self.tree
        scope = plan["scope"]
        expected = plan["target"]["outside"]
        actual = outside_hash(tree, scope)
        if actual == expected or actual == validated:
            return None
        start = plan["target"]["commit"]
        original = (
            user_files(_branch_tree(ms, self.head.branch, start)) if start else {}
        )
        if outside_hash(original, scope) != expected:
            raise ValueError("无法确认同步范围外的起始状态")
        current = user_files(tree)
        changed = {
            p
            for p in original.keys() | current.keys()
            if not selected(p, scope) and original.get(p) != current.get(p)
        }
        if changed == {ATTRIBUTES} and permits_rules(plan, original.get(ATTRIBUTES)):
            paths = {
                row["path"]
                for row in plan["files"]
                if row["batch"]
                and row["batch"] <= completed
                and row["storage"] == "lfs"
            }
            if paths and current.get(ATTRIBUTES):
                if ATTRIBUTES not in original and is_initial_template(
                    current[ATTRIBUTES]
                ):
                    return None
                return original.get(ATTRIBUTES), current[ATTRIBUTES], paths
        raise ValueError("范围外目标文件发生变化 " + ", ".join(sorted(changed)))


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
    allow_new_branch: bool = False,
) -> Snapshot:
    """List files and state at the same pinned target commit."""
    head = (
        ms.branch_start(branch, allow_missing=allow_missing)
        if branch is not None and allow_new_branch
        else ms.head(branch, allow_missing=allow_missing)
    )
    if require_private and head.visibility != "private":
        raise ValueError(
            f"--create-private 仅允许私有目标。{ms.uri} 已存在且可见性为 "
            f"{head.visibility}，已停止。请核对仓库地址和可见性"
        )
    if isinstance(head, NewBranch):
        return Snapshot(head.initial_head, {}, Control(), new_branch=head)
    return snapshot_at(ms, head)


def _branch_tree(ms: ModelScope, branch: str, commit: str) -> Tree:
    """An abort can leave no files. Verify its sole parent without recursing."""
    try:
        return ms.tree(commit)
    except EmptyAfterAbort as error:
        parent = ms.tree(error.parent)
        if set(parent) != {LOCK} or parent[LOCK].last_change != error.parent:
            raise
        lock = read_control(ms, parent, error.parent, branch).lock
        if not lock or lock["completed"] or lock.get("git_sha256"):
            raise
        target = lock.get("binding", {}).get("target", {})
        if (
            lock["plan_id"] != error.plan_id
            or target.get("uri") != ms.uri
            or target.get("site") != ms.site
            or target.get("branch") != branch
        ):
            raise
        return {}


def snapshot_at(
    ms: ModelScope, head: Head, *, known: Control | None = None
) -> Snapshot:
    """Read one already resolved immutable head without re-resolving the branch."""
    if head.commit is None:
        return Snapshot(head, {}, Control())
    tree = _branch_tree(ms, head.branch, head.commit)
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


def plan_from_branches(
    hf: HuggingFace,
    specs: list[str] | None = None,
    *,
    allow: list[str] | None = None,
    ignore: list[str] | None = None,
) -> dict:
    """Pin all requested heads from one advertisement, then read by full commit."""
    selected_branches = branch_mapping(specs) if specs is not None else None
    tips = hf.branches()
    if selected_branches is None:
        selected_branches = branch_mapping(sorted(tips, key=lambda s: (s != "main", s)))
    missing = [name for name, _ in selected_branches if name not in tips]
    if missing:
        raise ValueError("HF 分支不存在，请核对 --branches " + ", ".join(missing))
    members: list[tuple[str, dict]] = []
    snapshots: dict[str, tuple[str, Tree, str | None]] = {}
    for name, destination in selected_branches:
        tip = tips[name]
        try:
            if tip not in snapshots:
                snapshots[tip] = hf.snapshot_with_license(tip)
            commit, tree, declared = snapshots[tip]
            child = make_source_plan(
                source_uri=hf.uri,
                source_site=hf.site,
                ref=name,
                commit=commit,
                source=tree,
                license_id=CREATION_LICENSES.get(declared or ""),
                allow=allow,
                ignore=ignore,
                created_at=members[0][1]["created_at"] if members else None,
            )
        except ValueError as exc:
            raise ValueError(f"HF 分支 {name} 规划失败，{exc}") from exc
        members.append((destination, child))
    return make_branch_plan(members)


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

    def license_for(self, plan: dict) -> str:
        return creation_license(
            self.license_id if self.license_id is not None else plan["license"]
        )


def bind_snapshot(
    ms: ModelScope,
    plan: dict,
    start: Snapshot,
    options: TargetOptions,
    *,
    initialize_rules: bool = True,
) -> dict:
    """Use the same three-way comparison on first start and cross-machine recovery."""
    if start.control.lock:
        raise ValueError("目标起点已存在锁，不能开始同步")
    source = plan["source"]
    if start.missing_repo and not options.create_private:
        raise TargetMissing("目标仓库不存在，需要新建私有仓库时请使用 --create-private")
    license_id = options.license_for(plan) if start.missing_repo else None
    # A new custom branch binds to the empty Git commit after creation. Only
    # the default-branch workflow must handle provider initialization files.
    missing = start.head.commit is None
    baseline = start.control.baseline(source["uri"], source["site"])
    # A fresh start after aborting a zero-file run, or a same-source update
    # after publishing only Git files, can still be the branch's first LFS use.
    initial_rules = (
        initialize_rules
        and ms.supports_branch_creation
        and not missing
        and start.head.commit != EMPTY_COMMIT
        and (
            not start.tree
            or (bool(baseline) and start.tree[STATE].last_change == start.commit)
        )
        and ATTRIBUTES not in start.tree
        and not selected(ATTRIBUTES, plan["scope"])
        and any(row["storage"] == "lfs" for row in plan["files"])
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
        baseline=baseline,
        prior_state=start.control.fingerprint(),
        allow=plan["scope"]["allow"],
        ignore=plan["scope"]["ignore"],
        overwrite=options.overwrite,
        create_private=missing,
        license_id=license_id if missing else None,
        allow_batches=options.allow_batches,
        allow_lfs_attributes=True if initial_rules else None,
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
    start = snap.origin(
        ms,
        Head(target["branch"], target["visibility"], target["commit"]),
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
        # Never silently expand a previously recorded policy on recovery.
        initialize_rules=policy.get("allow_lfs_attributes", False),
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
    observed: Snapshot | None = None,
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
    snap = observed or observe(
        ms,
        options.branch,
        allow_missing=True,
        require_private=options.create_private,
        allow_new_branch=not recovery,
    )
    if observed is not None and (
        options.branch != snap.head.branch
        or (options.create_private and snap.head.visibility != "private")
        or (recovery and snap.new_branch)
    ):
        raise ValueError("预检分支与同步选项不一致")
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
        snap = observe(ms, branch, allow_missing=True, allow_new_branch=True)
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
    if not snap.unchanged(ms):
        raise ValueError("核验期间目标分支已移动")
    return {
        **report,
        "plan_id": plan["plan_id"],
        "target": {
            "uri": ms.uri,
            "site": ms.site,
            "branch": snap.head.branch,
            "visibility": None if snap.missing_repo else snap.head.visibility,
        },
        "commit": snap.observed_commit,
        "branch_exists": snap.observed_commit is not None,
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
