"""Tool-owned remote state, separated from user files and checked before use."""

import hashlib
import re
from dataclasses import dataclass, replace

from ..plans import canonical, digest, parse_json, selected
from .actions import MAX_BODY, inline
from .model import (
    FORMAT,
    LOCK,
    MANIFEST,
    STATE,
    TOOLS,
    File,
    Head,
    Tree,
    endpoint,
    file_path,
    hex_id,
    now,
    repo_id,
    validate_paths,
)
from .ms import ModelScope


def user_files(tree: Tree, *, source: bool = False) -> Tree:
    """Refuse unknown control files even when filtered out of scope."""
    for path in tree:
        if path.split("/")[0] == ".sync" and (source or path not in TOOLS):
            raise ValueError("保留路径 .sync/ 已被占用")
    return {p: f for p, f in tree.items() if p not in TOOLS}


def scope_check(scope: dict) -> None:
    """Validate canonical case-sensitive globs."""
    if not isinstance(scope, dict) or scope.keys() != {"allow", "ignore"}:
        raise ValueError("筛选范围无效")
    for values in scope.values():
        if (
            not isinstance(values, list)
            or not all(
                isinstance(v, str) and v and v.isprintable() and not v.endswith("/")
                for v in values
            )
            or values != sorted(set(values))
        ):
            raise ValueError("筛选模式无效")


def identity_check(value: dict) -> None:
    """Validate successful baseline entries independently of the current plan."""
    if (
        not isinstance(value, dict)
        or value.keys() != {"size", "sha256"}
        or type(value["size"]) is not int
        or value["size"] < 0
    ):
        raise ValueError("历史文件元数据无效")
    hex_id(value["sha256"])


def creation_license(value: object) -> str:
    """Validate a license before any authorized private repository creation."""
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}", value
    ):
        raise ValueError("建仓许可无效，请核对源仓库后用 --license 指定")
    return value


def policy_check(policy: dict) -> None:
    """Validate the common execution policy of local plans and remote records."""
    if (
        not isinstance(policy, dict)
        or policy.keys() - {"license", "allow_lfs_attributes"}
        != {"overwrite", "create_private", "publication"}
        or type(policy["create_private"]) is not bool
        or policy["publication"] not in ("single", "batched")
    ):
        raise ValueError("不支持的同步策略")
    if "license" in policy:
        if not policy["create_private"]:
            raise ValueError("建仓许可无效，--license 需与 --create-private 一起使用")
        creation_license(policy["license"])
    paths = policy["overwrite"]
    if (
        not isinstance(paths, list)
        or not all(isinstance(path, str) for path in paths)
        or paths != sorted(set(paths))
    ):
        raise ValueError("覆盖列表无效")


def _check_binding(record: dict) -> None:
    """V3 records carry the information needed to replay the exact target diff."""
    if "binding" not in record:
        return
    binding = record["binding"]
    if not isinstance(binding, dict) or binding.keys() != {
        "execution_id",
        "batches",
        "target",
        "policy",
    }:
        raise ValueError("目标绑定记录无效")
    hex_id(binding["execution_id"])
    if type(binding["batches"]) is not int or binding["batches"] < 0:
        raise ValueError("绑定批次数无效")
    target = binding["target"]
    if not isinstance(target, dict) or target.keys() != {
        "uri",
        "site",
        "branch",
        "visibility",
        "commit",
    }:
        raise ValueError("目标绑定字段无效")
    repo_id(target["uri"], "ms")
    if endpoint(target["site"]) != target["site"]:
        raise ValueError("绑定站点无效")
    Head(target["branch"], target["visibility"], target["commit"])
    if "target_start" in record and record["target_start"] != target["commit"]:
        raise ValueError("锁和目标绑定的起始版本不一致")
    if "target" in record and record["target"] != {
        k: target[k] for k in ("uri", "site", "branch")
    }:
        raise ValueError("目标绑定与成功记录不一致")
    policy = binding["policy"]
    policy_check(policy)
    if (
        policy["create_private"] != (target["commit"] is None)
        or ("license" in policy) != policy["create_private"]
        or (
            "allow_lfs_attributes" in policy
            and policy["allow_lfs_attributes"] is not True
        )
    ):
        raise ValueError("目标绑定策略无效")


def git_digest_paths(plan: dict, completed: int | None = None) -> set[str]:
    """Exactly the paths whose SHA-256 becomes known upon batch publication."""
    return {
        row["path"]
        for row in plan["files"]
        if row["source"]
        and row["source"]["storage"] == "git"
        and not row["source"]["sha256"]
        and (completed is None or (row["batch"] and row["batch"] <= completed))
    }


def source_file(row: dict, git_sha256: dict[str, str]) -> File:
    """Resolve expected content from the plan and source evidence, never the target tree."""
    src = File(**row["source"])
    sha = git_sha256.get(row["path"])
    if src.storage == "git" and not src.sha256 and sha:
        return replace(src, sha256=sha, evidence="computed")
    return src


def _read(
    ms: ModelScope, tree: Tree, commit: str, path: str, known: dict | None = None
) -> dict:
    file = tree[path]
    if file.storage != "git":
        raise ValueError(f"远端状态文件必须是普通 Git 文件 {path}")
    if file.size > MAX_BODY:
        raise ValueError("远端状态文件超出预算")
    # Only the fresh listing can establish that the remote bytes match the
    # exact canonical record we sent or already validated in this run.
    if known is not None and file.sha256:
        cached = canonical(known)
        if (
            len(cached) == file.size
            and hashlib.sha256(cached).hexdigest() == file.sha256
        ):
            return known
    raw = b"".join(ms.read(commit, path, file.size))
    if file.sha256 and hashlib.sha256(raw).hexdigest() != file.sha256:
        raise ValueError("状态文件摘要不匹配")
    data = parse_json(raw)
    if (
        not isinstance(data, dict)
        or data.get("format") != FORMAT
        or canonical(data) != raw
    ):
        raise ValueError("目标 .sync/ 不属于本工具或内容损坏")
    return data


@dataclass
class Control:
    """Only a verified state/manifest pair can provide a three-way baseline."""

    state: dict | None = None
    manifest: dict | None = None
    lock: dict | None = None

    def baseline(self, uri: str, site: str) -> dict:
        """Return recorded paths only for the same upstream identity."""
        if (
            self.state
            and self.manifest
            and self.state["source"] == {"uri": uri, "site": site}
        ):
            return dict(self.manifest["files"])
        return {}

    def fingerprint(self) -> str | None:
        """Bind the prior successful baseline to the new plan."""
        return digest(self.state) if self.state else None

    def recorded_digests(self, plan: dict) -> dict[str, str] | None:
        """Recover Git digests only from a complete success record for this plan."""
        if (
            not self.state
            or not self.manifest
            or self.state["plan_id"] != plan["plan_id"]
            or self.state.get("binding") != plan.get("binding")
        ):
            return None
        files = self.manifest["files"]
        paths = git_digest_paths(plan)
        if not paths.issubset(files):
            raise ValueError("成功清单缺少普通文件摘要")
        hashes = {p: files[p]["sha256"] for p in paths}
        if records(plan, self.state["content_commit"], hashes) != (
            self.state,
            self.manifest,
        ):
            raise ValueError("成功记录与同步计划不符")
        return hashes


def read_control(
    ms: ModelScope,
    tree: Tree,
    commit: str,
    branch: str,
    known: Control | None = None,
) -> Control:
    """Read the control directory at exactly the same commit as the data."""
    user_files(tree)
    known = known or Control()
    out = Control()
    if LOCK in tree:
        lock = _read(ms, tree, commit, LOCK, known.lock)
        if (
            lock.keys() - {"git_sha256", "binding"}
            != {
                "format",
                "plan_id",
                "run_id",
                "source_commit",
                "target_start",
                "created_at",
                "completed",
                "parent",
            }
            or type(lock["completed"]) is not int
            or lock["completed"] < 0
        ):
            raise ValueError("目标锁无效")
        hex_id(lock["plan_id"])
        hex_id(lock["run_id"], 32)
        hex_id(lock["source_commit"], 40)
        hex_id(lock["parent"], 40)
        if lock["target_start"] is not None:
            hex_id(lock["target_start"], 40)
        _check_binding(lock)
        hashes = lock.get("git_sha256", {})
        if not isinstance(hashes, dict):
            raise ValueError("锁中的普通文件摘要无效")
        for path, sha in hashes.items():
            file_path(path)
            hex_id(sha)
        out.lock = lock
    if STATE not in tree and MANIFEST not in tree:
        return out
    if STATE not in tree or MANIFEST not in tree:
        raise ValueError("成功基线不完整")
    state = _read(ms, tree, commit, STATE, known.state)
    manifest = _read(ms, tree, commit, MANIFEST, known.manifest)
    target = state.get("target")
    if isinstance(target, dict) and target.get("branch") != branch:
        raise ValueError(
            "成功记录不属于当前分支。请核对 --target-revision 或多分支计划中的映射，"
            "新分支应从未包含其他分支 .sync/ 记录的提交建立"
        )
    if state.keys() - {"binding"} != {
        "format",
        "plan_id",
        "source",
        "source_commit",
        "target",
        "scope",
        "content_commit",
        "manifest_sha256",
    } or (
        state["target"] != {"uri": ms.uri, "site": ms.site, "branch": branch}
        or manifest.keys() != {"format", "files"}
        or digest(manifest) != state["manifest_sha256"]
    ):
        raise ValueError("目标状态来源或清单摘要不匹配")
    _check_binding(state)
    source = state["source"]
    if not isinstance(source, dict) or source.keys() != {"uri", "site"}:
        raise ValueError("历史来源不完整")
    repo_id(source["uri"], "hf")
    endpoint(source["site"])
    hex_id(state["plan_id"])
    hex_id(state["content_commit"], 40)
    hex_id(state["source_commit"], 40)
    scope_check(state["scope"])
    if not isinstance(manifest["files"], dict):
        raise ValueError("基线无效")
    validate_paths(set(manifest["files"]))
    for path, entry in manifest["files"].items():
        if path.split("/")[0] == ".sync" or not selected(path, state["scope"]):
            raise ValueError("历史清单越界")
        identity_check(entry)
    out.state = state
    out.manifest = manifest
    return out


def lock_data(
    plan: dict,
    run_id: str,
    parent: str,
    completed: int,
    created_at: str | None = None,
    *,
    git_sha256: dict[str, str] | None = None,
) -> dict:
    """A lock changes in the same commit as every published batch."""
    hashes = git_sha256 or {}
    if hashes.keys() != git_digest_paths(plan, completed):
        raise ValueError("锁中的普通文件摘要与已提交批次不符")
    return {
        "format": FORMAT,
        "plan_id": plan["plan_id"],
        "run_id": run_id,
        "source_commit": plan["source"]["commit"],
        "target_start": plan["target"]["commit"],
        **({"binding": plan["binding"]} if "binding" in plan else {}),
        "created_at": created_at or now(),
        "completed": completed,
        **({"git_sha256": hashes.copy()} if hashes else {}),
        "parent": parent,
    }


def records(
    plan: dict, content_commit: str, git_sha256: dict[str, str]
) -> tuple[dict, dict]:
    """Build the exact success records, to be published only after strict verification."""
    manifest = {
        "format": FORMAT,
        "files": {
            f["path"]: {
                "size": f["source"]["size"],
                "sha256": hex_id(f["source"]["sha256"] or git_sha256.get(f["path"])),
            }
            for f in plan["files"]
            if f["source"]
        },
    }
    state = {
        "format": FORMAT,
        "plan_id": plan["plan_id"],
        **({"binding": plan["binding"]} if "binding" in plan else {}),
        "source": {k: plan["source"][k] for k in ("uri", "site")},
        "source_commit": plan["source"]["commit"],
        "target": {k: plan["target"][k] for k in ("uri", "site", "branch")},
        "scope": plan["scope"],
        "content_commit": content_commit,
        "manifest_sha256": digest(manifest),
    }
    return state, manifest


def final_actions(
    plan: dict,
    content_commit: str,
    git_sha256: dict[str, str],
    *,
    release_lock: bool = True,
) -> list[dict]:
    """Replace both baseline files and release any existing lock atomically."""
    state, manifest = records(plan, content_commit, git_sha256)
    action = "update" if plan["target"]["prior_state"] else "create"
    actions = [
        inline(STATE, canonical(state), action),
        inline(MANIFEST, canonical(manifest), action),
    ]
    if release_lock:
        actions.append(inline(LOCK, b"", "delete"))
    return actions
