"""Read-only projection of a normal sync. No transfer or writer is constructed."""

from collections import Counter

from .ms import ModelScope
from .snapshot import TargetLocked, TargetOptions, bind_target, compare


def _file(row: dict, replay: bool) -> dict:
    if replay:
        return {
            "path": row["path"],
            "size": row["source"]["size"],
            "publish": "SKIP",
            "transfer": "SKIP",
            "batch": None,
            "reason": "本计划已有当前成功记录",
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
) -> dict:
    """Project a validated source or legacy plan against one stable MS snapshot."""
    bound, snap = bind_target(ms, plan, options, recovery=False, preview=True)
    if snap.control.lock:
        raise TargetLocked(snap.head.branch)
    hashes = snap.replay_digests(bound)
    replay = hashes is not None
    if replay:
        if not compare(bound, snap.tree, hashes)["verified"]:
            raise ValueError(
                "已有成功记录，但无法核验当前文件。请用 ms-io sync status 核对"
            )
    elif snap.head.commit != bound["target"]["commit"]:
        raise ValueError("目标起始提交与计划不同，请重新规划")
    if ms.head(snap.head.branch, allow_missing=snap.head.commit is None) != snap.head:
        raise ValueError("预演期间目标分支或可见性已变化，请重新预演")

    files = [_file(row, replay) for row in bound["files"]]
    counts = Counter(row["publish"] for row in files)
    required = sum(r["size"] for r in files if r["transfer"] in ("INLINE", "TRANSFER"))
    pending = sum(r["size"] for r in files if r["transfer"] == "UNKNOWN")
    conditional = sum(bool(r.get("require_match")) for r in files)
    batches = 0 if replay else bound["summary"]["batches"]
    needs_consent = batches > 1 and "target" not in plan and not options.allow_batches
    creating = snap.head.commit is None
    state = snap.control.state
    issues = []
    warnings = []
    if creating:
        warnings.append("按空私有仓预估。建仓后如有范围内的初始化文件，同步会先停止。")
    if replay:
        warnings.append("本计划已成功，执行时只复核。要刷新源版本，请重新生成计划。")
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
    if transfer_budget is None:
        budget_status = "unlimited"
    elif transfer_budget < required:
        budget_status = "insufficient"
        issues.append("读取预算低于必读量，执行会因预算不足停止。")
    elif transfer_budget < required + pending:
        budget_status = "uncertain"
        warnings.append("预算能否满足首轮读取取决于 MS 能复用多少 LFS 对象。")
    else:
        budget_status = "sufficient"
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
            "commit": snap.head.commit,
        },
        "baseline": (
            {"plan_id": state["plan_id"], "source_commit": state["source_commit"]}
            if state
            and state["source"] == {k: plan["source"][k] for k in ("uri", "site")}
            else None
        ),
        "replay": replay,
        "create_private": creating,
        "license": bound["policy"].get("license") if creating else None,
        "needs_allow_batches": needs_consent,
        "transfer_budget": transfer_budget,
        "budget_status": budget_status,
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
