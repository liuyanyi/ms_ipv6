"""Tool-owned remote state, separated from user files and checked before use."""

import hashlib
from dataclasses import dataclass

from ..plans import canonical, digest, parse_json, selected
from .actions import MAX_BODY, inline
from .model import (
    FORMAT,
    LOCK,
    MANIFEST,
    STATE,
    TOOLS,
    Tree,
    endpoint,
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


def _read(ms: ModelScope, tree: Tree, commit: str, path: str) -> dict:
    file = tree[path]
    if file.storage != "git":
        raise ValueError(f"远端状态文件必须是普通 Git 文件 {path}")
    if file.size > MAX_BODY:
        raise ValueError("远端状态文件超出预算")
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


def read_control(ms: ModelScope, tree: Tree, commit: str, branch: str) -> Control:
    """Read the control directory at exactly the same commit as the data."""
    user_files(tree)
    out = Control()
    if LOCK in tree:
        lock = _read(ms, tree, commit, LOCK)
        if (
            lock.keys()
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
        out.lock = lock
    if STATE not in tree and MANIFEST not in tree:
        return out
    if STATE not in tree or MANIFEST not in tree:
        raise ValueError("成功基线不完整")
    state = _read(ms, tree, commit, STATE)
    manifest = _read(ms, tree, commit, MANIFEST)
    if state.keys() != {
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
    plan: dict, run_id: str, parent: str, completed: int, created_at: str | None = None
) -> dict:
    """A lock changes in the same commit as every published batch."""
    return {
        "format": FORMAT,
        "plan_id": plan["plan_id"],
        "run_id": run_id,
        "source_commit": plan["source"]["commit"],
        "target_start": plan["target"]["commit"],
        "created_at": created_at or now(),
        "completed": completed,
        "parent": parent,
    }


def records(plan: dict, content_commit: str) -> tuple[dict, dict]:
    """Build the exact success records, to be published only after strict verification."""
    manifest = {
        "format": FORMAT,
        "files": {
            f["path"]: {
                "size": f["source"]["size"],
                "sha256": f["source"].get("sha256"),
            }
            for f in plan["files"]
            if f["source"]
        },
    }
    state = {
        "format": FORMAT,
        "plan_id": plan["plan_id"],
        "source": {k: plan["source"][k] for k in ("uri", "site")},
        "source_commit": plan["source"]["commit"],
        "target": {k: plan["target"][k] for k in ("uri", "site", "branch")},
        "scope": plan["scope"],
        "content_commit": content_commit,
        "manifest_sha256": digest(manifest),
    }
    return state, manifest


def final_actions(plan: dict, content_commit: str) -> list[dict]:
    """Replace both baseline files and release the lock atomically."""
    state, manifest = records(plan, content_commit)
    action = "update" if plan["target"]["prior_state"] else "create"
    return [
        inline(STATE, canonical(state), action),
        inline(MANIFEST, canonical(manifest), action),
        inline(LOCK, b"", "delete"),
    ]
