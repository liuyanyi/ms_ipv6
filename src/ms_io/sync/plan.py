"""Pure three-way diff and deterministic, independently replayable sync plans."""

import re
from dataclasses import asdict
from datetime import datetime

from ..plans import canonical, digest, patterns, selected
from .actions import MAX_ACTIONS, MAX_BODY, action_bytes, check_budget, storage
from .model import (
    File,
    Head,
    Tree,
    endpoint,
    hex_id,
    now,
    repo_id,
    revision,
    validate_paths,
)
from .state import final_actions, identity_check, scope_check, user_files

# A content commit always includes a lock update. Reserve more than its maximum
# encoded size plus the message/envelope. Check the full payload again at send time.
ENVELOPE = 2048


def plan_id(plan: dict) -> str:
    """Hash every behavioral field in canonical path order."""
    fields = {
        k: v for k, v in plan.items() if k not in ("summary", "plan_id", "created_at")
    }
    fields["files"] = sorted(fields["files"], key=lambda f: f["path"])
    return digest(fields)


def _decision(
    src: File | None, dst: File | None, base: dict | None, override: bool
) -> tuple[str, str]:
    if not src:
        return "EXTRA", "目标独有，保留"
    if not src.sha256 or (dst and not dst.sha256):
        return "BLOCKED", "缺少内容 SHA-256"
    if src.matches(dst):
        return "SKIP", "大小与内容摘要一致"
    if not dst and not base:
        return "CREATE", "源新增"
    if dst and base == dst.identity():
        return "UPDATE", "仅源变更"
    if override:
        return ("UPDATE" if dst else "CREATE"), "计划允许覆盖此路径"
    if not dst:
        return "CONFLICT", "目标已删除"
    if not base:
        return "CONFLICT", "首次接管内容不同"
    return "CONFLICT", "目标已修改" if base == src.identity() else "双方均修改"


def _file(data: dict, side: str) -> File:
    f = File(**data)
    if f.evidence not in (
        "computed",
        "unknown",
        "hf-lfs" if side == "source" else "ms",
    ) or (f.evidence == "hf-lfs" and f.storage != "lfs"):
        raise ValueError("摘要来源不匹配")
    return f


def _build(
    source: dict,
    target: dict,
    scope: dict,
    policy: dict,
    rows: list[dict],
    created_at: str,
) -> dict:
    repo_id(source["uri"], "hf")
    repo_id(target["uri"], "ms")
    if source.keys() != {
        "uri",
        "site",
        "repo_type",
        "revision",
        "commit",
    } or target.keys() != {
        "uri",
        "site",
        "repo_type",
        "branch",
        "commit",
        "visibility",
        "prior_state",
        "outside",
    }:
        raise ValueError("计划仓库字段不完整")
    for side in (source, target):
        if side["repo_type"] != "model" or endpoint(side["site"]) != side["site"]:
            raise ValueError("计划仅支持明确站点上的模型仓库")
    if source["revision"] is not None:
        revision(source["revision"])
        if (
            len(source["revision"]) == 40
            and all(c in "0123456789abcdef" for c in source["revision"])
            and source["commit"] != source["revision"]
        ):
            raise ValueError("指定源提交与固定版本不一致")
    hex_id(source["commit"], 40)
    Head(target["branch"], target["visibility"], target["commit"])
    if target["prior_state"] is not None:
        hex_id(target["prior_state"])
    hex_id(target["outside"])
    scope_check(scope)
    if (
        policy.keys() - {"license", "allow_lfs_attributes"}
        != {"overwrite", "create_private", "publication"}
        or type(policy["create_private"]) is not bool
        or policy["publication"] not in ("single", "batched")
    ):
        raise ValueError("不支持的同步策略")
    if "allow_lfs_attributes" in policy and (
        policy["allow_lfs_attributes"] is not True
        or selected(".gitattributes", scope)
        or target["commit"] is None
    ):
        raise ValueError(
            "--allow-lfs-attributes 仅限已有仓库，且须在同步范围中排除 .gitattributes"
        )
    if "license" in policy and (
        not policy["create_private"]
        or not isinstance(policy["license"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}", policy["license"])
    ):
        raise ValueError("建仓许可无效，--license 需与 --create-private 一起使用")
    if target["commit"] is None and "license" not in policy:
        raise ValueError("新建私有仓库需明确提供 --license 许可标识")
    if target["commit"] is None and (
        not policy["create_private"]
        or target["prior_state"]
        or target["outside"] != digest({})
    ):
        raise ValueError("待创建仓库的前置条件错误")
    if not isinstance(policy["overwrite"], list) or policy["overwrite"] != sorted(
        set(policy["overwrite"])
    ):
        raise ValueError("覆盖列表无效")
    overrides = set(policy["overwrite"])
    if datetime.fromisoformat(created_at).tzinfo is None:
        raise ValueError("计划时间缺少时区")
    paths = {r["path"] for r in rows}
    if len(paths) != len(rows):
        raise ValueError("计划路径重复")
    validate_paths(paths)
    files = []
    batch = 1
    used = ENVELOPE
    count = 0
    objects: dict[str | None, int] = {}
    for row in sorted(rows, key=lambda r: r["path"]):
        path = row["path"]
        if path.split("/")[0] == ".sync" or not selected(path, scope):
            raise ValueError("计划文件越界")
        src = _file(row["source"], "source") if row["source"] is not None else None
        dst = _file(row["target"], "target") if row["target"] is not None else None
        base = row["baseline"]
        if not (src or dst) or (dst and not target["commit"]):
            raise ValueError("无效路径前置条件")
        if base is not None:
            if not target["prior_state"]:
                raise ValueError("未绑定历史基线")
            identity_check(base)
        publish, reason = _decision(src, dst, base, path in overrides)
        if path in overrides:
            if _decision(src, dst, base, False)[0] != "CONFLICT":
                raise ValueError(f"覆盖路径并非已确认的冲突 {path}")
            overrides.remove(path)
        mode = storage(path, src.size) if src else None
        transfer = "SKIP" if publish in ("EXTRA", "SKIP") else "UNKNOWN"
        part = None
        if src and publish in ("CREATE", "UPDATE"):
            size = action_bytes(path, src, publish.lower()) + 1
            if size + ENVELOPE > MAX_BODY:
                publish, reason = "BLOCKED", "单条操作超出提交预算"
            else:
                if used + size > MAX_BODY or count >= MAX_ACTIONS - 1:
                    batch += 1
                    used = ENVELOPE
                    count = 0
                used += size
                count += 1
                part = batch
                if mode == "git":
                    transfer = "INLINE"
                elif src.sha256 in objects:
                    if objects[src.sha256] != src.size:
                        raise ValueError("相同对象的大小不一致")
                    transfer = "REUSE"
                else:
                    objects[src.sha256] = src.size
        files.append(
            {
                "path": path,
                "source": src.json() if src else None,
                "target": dst.json() if dst else None,
                "baseline": base,
                "publish": publish,
                "transfer": transfer,
                "reason": reason,
                "storage": mode,
                "batch": part,
            }
        )
    if overrides:
        raise ValueError("覆盖列表含范围外路径")
    if not any(f["source"] for f in files):
        raise ValueError("同步范围不包含源文件")
    plan: dict = {
        "schema_version": 1,
        "kind": "sync",
        "source": source,
        "target": target,
        "scope": scope,
        "policy": policy,
        "files": files,
        "created_at": created_at,
    }
    plan["plan_id"] = plan_id(plan)
    check_budget(final_actions(plan, "0" * 40), "ms-io verified " + plan["plan_id"])
    if batch > 1 and policy["publication"] != "batched":
        raise ValueError(
            f"需要 {batch} 批内容提交，审阅中间版本风险后请使用 --allow-batches 重新规划"
        )
    plan["summary"] = _summary(files)
    return plan


def _summary(files: list[dict]) -> dict:
    source = [f for f in files if f["source"]]
    pending = [f for f in source if f["transfer"] in ("UNKNOWN", "INLINE")]
    upper = sum(f["source"]["size"] for f in pending)
    return {
        "files": len(source),
        "extra": sum(f["publish"] == "EXTRA" for f in files),
        "conflicts": sum(f["publish"] == "CONFLICT" for f in files),
        "blocked": sum(f["publish"] == "BLOCKED" for f in files),
        "logical_bytes": sum(
            f["source"]["size"] for f in source if f["publish"] != "SKIP"
        ),
        "read_upper_bytes": upper,
        "upload_upper_bytes": upper,
        "unknown": sum(f["transfer"] == "UNKNOWN" for f in source),
        "unknown_bytes": sum(
            f["source"]["size"] for f in source if f["transfer"] == "UNKNOWN"
        ),
        "reuse_bytes": sum(
            f["source"]["size"] for f in source if f["transfer"] == "REUSE"
        ),
        "skip_bytes": sum(
            f["source"]["size"] for f in source if f["transfer"] == "SKIP"
        ),
        "batches": max(f["batch"] or 0 for f in source),
    }


def outside_hash(tree: Tree, scope: dict) -> str:
    """Bind out-of-scope paths without embedding them as publishable files."""
    return digest(
        {p: f.json() for p, f in user_files(tree).items() if not selected(p, scope)}
    )


def make_plan(
    *,
    source_uri: str,
    source_site: str,
    ref: str | None,
    commit: str,
    source: Tree,
    target_uri: str,
    target_site: str,
    head: Head,
    target: Tree,
    prior_state: str | None = None,
    baseline: dict | None = None,
    allow: list[str] | None = None,
    ignore: list[str] | None = None,
    overwrite: list[str] | None = None,
    create_private: bool = False,
    license_id: str | None = None,
    allow_batches: bool = False,
    allow_lfs_attributes: bool = False,
) -> dict:
    """Compare already collected evidence. No network calls or side effects."""
    scope = {
        "allow": sorted(set(patterns(allow))),
        "ignore": sorted(set(patterns(ignore))),
    }
    src = {
        p: f for p, f in user_files(source, source=True).items() if selected(p, scope)
    }
    dst = user_files(target)
    validate_paths(set(src) | set(dst))
    rows = [
        {
            "path": path,
            "source": src[path].json() if path in src else None,
            "target": dst[path].json() if path in dst else None,
            "baseline": (baseline or {}).get(path),
        }
        for path in set(src) | set(dst)
        if selected(path, scope)
    ]
    return _build(
        {
            "uri": source_uri,
            "site": source_site,
            "repo_type": "model",
            "revision": ref,
            "commit": commit,
        },
        {
            "uri": target_uri,
            "site": target_site,
            "repo_type": "model",
            **asdict(head),
            "prior_state": prior_state,
            "outside": outside_hash(dst, scope),
        },
        scope,
        {
            "overwrite": sorted(overwrite or []),
            "create_private": create_private,
            **({"license": license_id} if license_id is not None else {}),
            "publication": "batched" if allow_batches else "single",
            **({"allow_lfs_attributes": True} if allow_lfs_attributes else {}),
        },
        rows,
        now(),
    )


def validate_plan(plan: dict) -> dict:
    """Regenerate all actions, batches and counters, even if the ID was recomputed."""
    try:
        if (
            plan["kind"] != "sync"
            or type(plan["schema_version"]) is not int
            or plan["schema_version"] != 1
        ):
            raise ValueError("不支持的同步计划类型或版本")
        if not isinstance(plan["files"], list) or plan_id(plan) != plan["plan_id"]:
            raise ValueError("同步计划摘要不匹配")
        expected = _build(
            plan["source"],
            plan["target"],
            plan["scope"],
            plan["policy"],
            plan["files"],
            plan["created_at"],
        )
        ordered = {**plan, "files": sorted(plan["files"], key=lambda r: r["path"])}
        if canonical(ordered) != canonical(expected):
            raise ValueError("同步计划动作、字段或统计不匹配")
        return expected
    except (TypeError, KeyError, AttributeError, IndexError, OverflowError):
        raise ValueError("同步计划结构无效") from None


def show(plan: dict) -> None:
    """Display every decision and all unknowns, without network access."""
    src, dst = plan["source"], plan["target"]
    print("sync", plan["plan_id"])
    print(
        src["uri"],
        src["site"],
        src["revision"] or "default",
        src["commit"],
        "→",
        dst["uri"],
        dst["site"],
        dst["branch"],
        dst["commit"] or "CREATE",
        dst["visibility"],
    )
    print("scope", canonical(plan["scope"]).decode())
    print("policy", canonical(plan["policy"]).decode())
    print("summary", canonical(plan["summary"]).decode())
    if plan["summary"]["batches"] > 1:
        print("分批发布，中间版本可见")
    if plan["summary"]["extra"]:
        print("extra 会保留，严格核验将失败，成功基线不会推进")
    for f in plan["files"]:
        print(
            f["batch"] or "-",
            f["publish"],
            f["transfer"],
            (f["source"] or f["target"])["size"],
            f["path"],
            f["reason"],
            sep="\t",
        )
