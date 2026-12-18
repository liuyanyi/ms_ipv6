"""Read-only projection of a normal sync. No transfer or writer is constructed."""

from collections import Counter

from .ms import ModelScope
from .snapshot import Snapshot, TargetLocked, TargetOptions, bind_target, compare


def budget_status(budget: int | None, required: int, pending: int) -> str:
    """Compare an invocation budget to mandatory and negotiable source reads."""
    if budget is None:
        return "unlimited"
    if budget < required:
        return "insufficient"
    return "uncertain" if budget < required + pending else "sufficient"


def _file(row: dict, replay: bool, completed: int) -> dict:
    if replay or (row["batch"] is not None and row["batch"] <= completed):
        return {
            "path": row["path"],
            "size": row["source"]["size"],
            "publish": "SKIP",
            "transfer": "SKIP",
            "batch": None,
            "reason": "本计划已有当前成功记录"
            if replay
            else f"第 {row['batch']} 批已提交并核对",
            **({} if replay else {"committed_batch": row["batch"]}),
        }
    return {
        "path": row["path"],
        "size": (row["source"] or row["target"])["size"],
        "publish": row["publish"],
        # Unresolved paths have no transfer. In a bound plan their placeholder
        # UNKNOWN must not be counted as a negotiable LFS object.
        "transfer": row["transfer"] if row["batch"] else None,
        "batch": row["batch"],
        "reason": row["reason"],
        **({"require_match": True} if row.get("require_match") else {}),
    }


def preview(
    ms: ModelScope,
    plan: dict,
    options: TargetOptions,
    *,
    transfer_budget: int | None = None,
    resume: bool = False,
    expected_run_id: str | None = None,
    observed: Snapshot | None = None,
) -> dict:
    """Project a normal start or a matching checkpoint without taking ownership."""
    if resume and options != TargetOptions(branch=options.branch):
        raise ValueError("恢复预演时不能改动原同步策略")
    if not resume and expected_run_id is not None:
        raise ValueError("指定 RUN_ID 时必须明确恢复")
    bound, snap = bind_target(
        ms, plan, options, recovery=resume, preview=True, observed=observed
    )
    lock = snap.require_lock(bound, expected_run_id) if resume else None
    if not resume and snap.control.lock:
        raise TargetLocked(snap.head.branch)
    completed = lock["completed"] if lock else 0
    hashes = snap.replay_digests(bound)
    replay = hashes is not None
    attributes_pending = False
    if lock:
        snap.check_files(bound, completed, lock.get("git_sha256", {}))
        attributes_pending = snap.pending_attributes(ms, bound, completed) is not None
    elif replay:
        if not compare(bound, snap.tree, hashes)["verified"]:
            raise ValueError(
                "已有成功记录，但无法核验当前文件。请用 ms-io sync status 核对"
            )
    elif snap.head.commit != bound["target"]["commit"]:
        raise ValueError("目标起始提交与计划不同，请重新规划")
    if not snap.unchanged(ms):
        raise ValueError("预演期间目标分支或可见性已变化，请重新预演")

    files = [_file(row, replay, completed) for row in bound["files"]]
    counts = Counter(row["publish"] for row in files)
    required = sum(r["size"] for r in files if r["transfer"] in ("INLINE", "TRANSFER"))
    pending = sum(r["size"] for r in files if r["transfer"] == "UNKNOWN")
    conditional = sum(bool(r.get("require_match")) for r in files)
    batches = 0 if replay else bound["summary"]["batches"] - completed
    needs_consent = (
        not resume
        and batches > 1
        and "target" not in plan
        and not options.allow_batches
    )
    creating = snap.missing_repo
    state = snap.control.state
    issues = []
    warnings = []
    ref = plan["source"]["revision"]
    if (
        not resume
        and not replay
        and "target" not in plan
        and options.branch is None
        and ref
        and ref not in (plan["source"]["commit"], snap.head.branch)
    ):
        warnings.append(
            f"HF 版本 {ref} 将写入 MS 默认分支 {snap.head.branch}。"
            "如需其他目标分支，请指定 --target-revision。"
        )
    if snap.new_branch:
        warnings.append("将创建独立空分支，不继承默认分支的文件、锁或成功记录。")
    elif creating:
        warnings.append("按空私有仓预估。建仓后如有范围内的初始化文件，同步会先停止。")
    if replay:
        warnings.append("本计划已成功，执行时只复核。要刷新源版本，请重新生成计划。")
    if resume:
        warnings.append(
            "未接管锁。请先确认旧进程已停止，恢复时使用当前锁 ID 和剩余预算。"
        )
        if attributes_pending:
            warnings.append("范围外 .gitattributes 有变化，恢复时仍需核对原文。")
    if counts["CONFLICT"] or counts["BLOCKED"]:
        issues.append("存在冲突或证据不足。读取量仅含已分批的文件，处理后请重新预演。")
    if counts["EXTRA"]:
        issues.append("目标独有文件会保留。执行将在写入前停止，请核对同步范围。")
    if conditional:
        warnings.append(
            "首次接管的同大小普通文件需在执行时读取 HF 核对，内容不同会停止。"
        )
    if needs_consent:
        issues.append(
            f"需要 {batches} 批内容提交。确认允许中间版本可见后加 --allow-batches。"
        )
    status = budget_status(transfer_budget, required, pending)
    if status == "insufficient":
        issues.append("读取预算低于必读量，执行会因预算不足停止。")
    elif status == "uncertain":
        warnings.append("预算能否满足首轮读取取决于 MS 能复用多少 LFS 对象。")
    if not ms.headers:
        warnings.append("当前匿名预演。实际同步需要 MODELSCOPE_API_TOKEN。")
    return {
        "dry_run": True,
        "ready": not issues,
        "plan_id": plan["plan_id"],
        "source": plan["source"],
        "target": {
            "uri": ms.uri,
            "site": ms.site,
            "branch": snap.head.branch,
            "visibility": snap.head.visibility,
            "commit": snap.observed_commit,
        },
        "baseline": (
            {"plan_id": state["plan_id"], "source_commit": state["source_commit"]}
            if state
            and state["source"] == {k: plan["source"][k] for k in ("uri", "site")}
            else None
        ),
        "replay": replay,
        "resume": resume,
        "lock": {"run_id": lock["run_id"], "matches_plan": True} if lock else None,
        "committed_batches": bound["summary"]["batches"] if replay else completed,
        "create_private": creating,
        "create_branch": snap.new_branch is not None,
        "license": (
            options.license_for(plan)
            if snap.new_branch
            else bound["policy"].get("license")
        )
        if creating
        else None,
        "needs_allow_batches": needs_consent,
        "transfer_budget": transfer_budget,
        "budget_status": status,
        "summary": {
            "create": counts["CREATE"],
            "update": counts["UPDATE"],
            "skip": counts["SKIP"],
            "conflicts": counts["CONFLICT"],
            "blocked": counts["BLOCKED"],
            "extra": counts["EXTRA"],
            "require_match": conditional,
            "batches": batches,
            "required_read_bytes": required,
            "pending_lfs_bytes": pending,
            "read_upper_bytes": required + pending,
        },
        "issues": issues,
        "warnings": warnings,
        "files": files,
    }
