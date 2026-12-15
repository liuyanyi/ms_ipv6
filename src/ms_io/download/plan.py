"""Shared validation for download plan creation, inspection and execution."""

import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from loguru import logger

from .schema import Plan


def repository_id(value: str) -> str:
    """Accept exactly ms://owner/repo or the legacy owner/repo shorthand."""
    if not isinstance(value, str):
        raise ValueError("缺少仓库 ID")
    repo = value.removeprefix("ms://")
    parts = repo.split("/")
    if (
        len(parts) != 2
        or any(p in ("", ".", "..") for p in parts)
        or any(c.isspace() or ord(c) < 32 or c in ":@?#%\\" for c in repo)
    ):
        raise ValueError("请使用 ms://owner/repo 或 owner/repo")
    return repo


def plan_id(plan: Plan) -> str:
    fields = {
        k: v
        for k, v in plan.items()
        if k not in {"plan_id", "created_at", "file_count"}
    }
    data = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _unique_keys(pairs: list[tuple]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"计划含重复字段 {key}")
        obj[key] = value
    return obj


def validate_files(plan: Plan) -> None:
    files = plan.get("files")
    if not isinstance(files, list) or plan.get("file_count", len(files)) != len(files):
        raise ValueError("计划文件列表或文件数量无效")
    paths = set()
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("缺少文件路径")
        path = entry["path"].replace("\\", "/")
        if (
            ":" in path
            or "\x00" in path
            or any(p in ("", ".", "..") for p in path.split("/"))
        ):
            raise ValueError(f"非法下载路径 {path!r}")
        key = os.path.normcase(path)
        if key in paths:
            raise ValueError(f"计划路径重复 {path}")
        paths.add(key)
        entry["path"] = path
        size = entry.get("size")
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("文件大小无效")
        for url in (entry.get("url"), entry.get("raw_url") or entry.get("url")):
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (
                not parsed
                or parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
            ):
                raise ValueError(f"下载地址无效 {path}")
    temporary = {path + ".part" for path in paths}
    for path in paths:
        if path in temporary or any(
            str(p) in paths or str(p) in temporary for p in Path(path).parents
        ):
            raise ValueError(f"文件与目录或临时路径冲突 {path}")


def load_plan(path: str) -> Plan:
    with open(path, encoding="utf-8") as stream:
        plan = json.load(stream, object_pairs_hook=_unique_keys)
    if not isinstance(plan, dict):
        raise ValueError("计划必须为 JSON 对象")
    if any(k in plan for k in ("schema_version", "kind", "plan_id")):
        if plan.get("kind") != "download" or plan.get("schema_version") != 1:
            raise ValueError("不支持的计划类型或版本")
        if plan.get("plan_id") != plan_id(plan):
            raise ValueError("计划摘要不匹配，请重新生成")
        if plan.get("source") != "ms://" + repository_id(plan.get("repo_id", "")):
            raise ValueError("下载源与仓库 ID 不一致")
    elif plan.get("version", 1) == 1:
        logger.warning("旧版下载计划未固定提交，请核对来源和文件摘要")
    else:
        raise ValueError("不支持的旧计划版本")
    validate_files(plan)
    return plan


def show_plan(path: str) -> None:
    plan = load_plan(path)
    files = plan["files"]
    sizes = [item["size"] for item in files if item.get("size") is not None]
    print(
        "download",
        plan.get("source", plan.get("repo_id", "-")),
        plan.get("revision", "-"),
    )
    print(
        f"{len(files)} files, {sum(sizes)} known bytes, {len(files) - len(sizes)} unknown"
    )
    for item in files:
        print(item.get("size", "?"), item["path"], sep="\t")
