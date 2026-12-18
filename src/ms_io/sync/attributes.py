"""Validate the optional ModelScope LFS append against fixed, raw Git files."""

import hashlib
import re

from ..plans import selected
from .git_refs import EMPTY_COMMIT
from .model import File
from .ms import ModelScope

ATTRIBUTES = ".gitattributes"
MAX_ATTRIBUTES = 256 * 1024
# MS China initializes 65 standard LFS rules on first LFS publication into
# the empty Git root. Do not accept a merely similar list of wildcard rules.
INITIAL_SIZE = 2835
INITIAL_SHA256 = "65d2ec85b10990104f16b6ee6a67d96e3f3727237964007a9a501dd5ac559e14"


def permits_rules(plan: dict, old: File | None) -> bool:
    """Only a v3 binding may initialize a missing rules file."""
    if plan["policy"].get("allow_lfs_attributes"):
        return old is not None or "binding" in plan
    return (
        "binding" in plan
        and plan["target"]["commit"] == EMPTY_COMMIT
        and not selected(ATTRIBUTES, plan["scope"])
    )


def is_initial_template(item: File) -> bool:
    """The size and digest of the exact provider template suffice without a GET."""
    return (
        item.storage == "git"
        and item.size == INITIAL_SIZE
        and item.sha256 == INITIAL_SHA256
    )


def _raw(ms: ModelScope, commit: str, item: File) -> bytes:
    if item.storage != "git" or not item.sha256 or item.size > MAX_ATTRIBUTES:
        raise ValueError("无法核对 .gitattributes 原始字节或超出 256 KiB 限制")
    data = b"".join(ms.read(commit, ATTRIBUTES, item.size))
    if hashlib.sha256(data).hexdigest() != item.sha256:
        raise ValueError(".gitattributes 摘要与回读不符")
    return data


def check_append(
    ms: ModelScope,
    before: str,
    old: File | None,
    after: str,
    new: File | None,
    paths: set[str],
) -> None:
    """Allow only whole, unique, anchored rules for literal LFS paths."""
    rules = {
        f'"/{path}" filter=lfs diff=lfs merge=lfs -text'.encode()
        for path in paths
        if re.fullmatch(r"[\w./+ -]+", path, flags=re.ASCII)
    }
    if not paths or not new or (old and old.size >= new.size):
        raise ValueError("无法确认 .gitattributes 的 LFS 追加规则")
    if old is None and is_initial_template(new):
        return
    if old is None and new.size <= INITIAL_SIZE:
        raise ValueError("无法确认 .gitattributes 的初始 LFS 规则")
    original = _raw(ms, before, old) if old else None
    actual = _raw(ms, after, new)
    if original is None:
        original = actual[:INITIAL_SIZE]
        if hashlib.sha256(original).hexdigest() != INITIAL_SHA256:
            raise ValueError("无法确认 .gitattributes 的初始 LFS 规则")
    if not actual.startswith(original + b"\n"):
        raise ValueError(".gitattributes 原有内容发生变化")
    added = actual[len(original) + 1 :].split(b"\n")
    if (
        len(set(added)) != len(added)
        or not set(added) <= rules
        or set(added).intersection(original.split(b"\n"))
    ):
        raise ValueError(".gitattributes 含非预期或重复规则")
