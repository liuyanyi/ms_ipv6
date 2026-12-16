"""Validate the optional ModelScope LFS append against fixed, raw Git files."""

import hashlib
import re

from .model import File
from .ms import ModelScope

ATTRIBUTES = ".gitattributes"
MAX_ATTRIBUTES = 256 * 1024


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
    if not rules or not old or not new or old.size >= new.size:
        raise ValueError("无法确认 .gitattributes 的 LFS 追加规则")
    original = _raw(ms, before, old)
    actual = _raw(ms, after, new)
    if not actual.startswith(original + b"\n"):
        raise ValueError(".gitattributes 原有内容发生变化")
    added = actual[len(original) + 1 :].split(b"\n")
    if (
        len(set(added)) != len(added)
        or not set(added) <= rules
        or set(added).intersection(original.split(b"\n"))
    ):
        raise ValueError(".gitattributes 含非预期或重复规则")
