"""Shared JSON and case-sensitive remote path filtering."""

import fnmatch
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any


def canonical(value: Any) -> bytes:
    """Return the UTF-8 wire representation used for stable digests."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def digest(value: Any) -> str:
    """Hash a JSON value independently of object key order."""
    return hashlib.sha256(canonical(value)).hexdigest()


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("JSON 含重复字段")
        obj[key] = value
    return obj


def parse_json(data: bytes | str) -> Any:
    """Decode UTF-8 JSON, rejecting ambiguous objects and nonfinite numbers."""

    def invalid(_: str) -> None:
        raise ValueError("JSON 数字无效")

    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return json.loads(data, object_pairs_hook=_unique_keys, parse_constant=invalid)


def read_plan(path: str) -> dict:
    """Load a plan envelope without choosing a plan kind."""
    with open(path, "rb") as stream:
        plan = parse_json(stream.read())
    if not isinstance(plan, dict):
        raise ValueError("计划必须为 JSON 对象")
    return plan


def revision(value: object) -> str:
    """Check a branch, tag or user-supplied revision before URL encoding."""
    if (
        not isinstance(value, str)
        or not value
        or ".." in value
        or "@{" in value
        or value.startswith("-")
        or any(
            not p or p.startswith(".") or p.endswith((".lock", "."))
            for p in value.split("/")
        )
        or re.search(r"[\x00-\x20\x7f~^:?*%#\\\[]", value)
    ):
        raise ValueError("分支或版本名无效")
    return value


def plan_filename(kind: str, repo: str, ref: str | None, identifier: str) -> str:
    """Keep branch names readable without treating remote names as local paths."""
    stem = f"{kind}__{repo.replace('/', '__')}"
    if ref is not None:
        label = re.sub(r"[^\w.-]", "_", revision(ref))[:48]
        stem += f"__{label}"
    if ref is not None or kind == "sync":
        stem += f"__{identifier[:12]}"
    name = stem + ".json"
    if len(name.encode("utf-8")) > 255:
        return f"{kind}__{identifier}.json"
    return name


def patterns(values: str | list[str] | None) -> list[str]:
    """Expand requests for entire directories into glob patterns."""
    if isinstance(values, str):
        values = [p.strip() for p in values.split(",") if p.strip()]
    return [
        p + "*" if p.endswith("/") else p for p in values or [] if isinstance(p, str)
    ]


def selected(path: str, scope: Mapping[str, list[str]]) -> bool:
    """Apply excludes before includes on every operating system."""
    return not any(fnmatch.fnmatchcase(path, p) for p in scope["ignore"]) and (
        not scope["allow"] or any(fnmatch.fnmatchcase(path, p) for p in scope["allow"])
    )
