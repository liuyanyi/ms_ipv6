"""Shared validation for download plan creation, inspection and execution."""

import os
import re
import stat
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

from loguru import logger

from ..console import console, plan_rows
from ..plans import digest, read_plan, revision
from .schema import Plan

LEGACY_WARNING = "旧版下载计划未固定提交，请核对来源和文件摘要"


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
    return digest(fields)


def validate_files(plan: Plan) -> None:
    if "commit" in plan:
        if (
            plan.get("repo_type") != "model"
            or not isinstance(plan["commit"], str)
            or not re.fullmatch("[0-9a-f]{40}", plan["commit"])
        ):
            raise ValueError("固定模型提交无效")
        ref = revision(plan.get("revision"))
        if re.fullmatch("[0-9a-f]{40}", ref) and ref != plan["commit"]:
            raise ValueError("固定模型提交与指定版本不符")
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
        if "commit" in plan and parse_qs(
            urlsplit(entry["url"]).query, keep_blank_values=True
        ).get("Revision") != [plan["commit"]]:
            raise ValueError(f"下载地址与固定提交不符 {path}")
    temporary = {path + ".part" for path in paths}
    for path in paths:
        if path in temporary or any(
            str(p) in paths or str(p) in temporary for p in Path(path).parents
        ):
            raise ValueError(f"文件与目录或临时路径冲突 {path}")


def load_plan(path: str, *, warn_legacy: bool = True) -> Plan:
    plan = cast(Plan, read_plan(path))
    if any(k in plan for k in ("schema_version", "kind", "plan_id")):
        if (
            plan.get("kind") != "download"
            or type(plan.get("schema_version")) is not int
            or plan.get("schema_version") != 1
        ):
            raise ValueError("不支持的计划类型或版本")
        if plan.get("plan_id") != plan_id(plan):
            raise ValueError("计划摘要不匹配，请重新生成")
        if plan.get("source") != "ms://" + repository_id(plan.get("repo_id", "")):
            raise ValueError("下载源与仓库 ID 不一致")
    elif plan.get("version", 1) == 1:
        if warn_legacy:
            logger.warning(LEGACY_WARNING)
    else:
        raise ValueError("不支持的旧计划版本")
    validate_files(plan)
    return plan


def local_size(root: str, path: str, *, overwrite: bool) -> int | None:
    """Share path safety and file checks between preview and execution."""
    target = os.path.join(root, path)
    temporary = target + ".part"
    if os.path.commonpath([root, os.path.realpath(target)]) != root or os.path.islink(
        temporary
    ):
        raise ValueError("下载路径超出目标目录或临时文件为符号链接")
    try:
        info = os.stat(target)
    except FileNotFoundError:
        # Windows can also report a missing file when a parent is a file.
        parent = Path(target).parent
        while not parent.exists() and parent != parent.parent:
            if parent.is_symlink():
                raise ValueError("上级目录是失效的符号链接") from None
            parent = parent.parent
        if not parent.is_dir():
            raise ValueError("上级路径不是目录") from None
        size = None
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("目标路径不是普通文件")
        size = info.st_size
    if (size is None or overwrite) and os.path.exists(temporary):
        if not os.path.isfile(temporary):
            raise ValueError("临时路径不是普通文件")
    return size


def preview_download(plan_path: str, local_dir: str, *, overwrite: bool) -> dict:
    """Inspect only local filesystem metadata, without creating a client or directory."""
    plan = load_plan(plan_path, warn_legacy=False)
    root = os.path.realpath(os.path.abspath(local_dir))
    rows: list[dict] = []
    warnings = [] if "schema_version" in plan else [LEGACY_WARNING]
    for item in plan["files"]:
        path, size = item["path"], item.get("size")
        existing = None
        reason = ""
        try:
            existing = local_size(root, path, overwrite=overwrite)
        except (OSError, ValueError) as exc:
            action, reason = "BLOCKED", str(exc)
        else:
            action = (
                "DOWNLOAD" if existing is None else "OVERWRITE" if overwrite else "SKIP"
            )
        mismatch = existing is not None and size is not None and existing != size
        if mismatch:
            reason = "本地大小与计划不同"
        rows.append(
            {
                "path": path,
                "action": action,
                "size": size,
                "local_size": existing,
                "size_mismatch": mismatch,
                "reason": reason,
            }
        )
    transfers = [r for r in rows if r["action"] in ("DOWNLOAD", "OVERWRITE")]
    counts = {
        action.lower(): sum(r["action"] == action for r in rows)
        for action in ("DOWNLOAD", "OVERWRITE", "SKIP", "BLOCKED")
    }
    mismatches = sum(r["action"] == "SKIP" and r["size_mismatch"] for r in rows)
    if mismatches:
        warnings.append(
            "大小不符的已有文件仍会跳过。请单独移走这些文件，或用 --overwrite 预演覆盖所有已有文件。"
        )
    return {
        "dry_run": True,
        "ready": not counts["blocked"] and not mismatches,
        "local_dir": root,
        "source": plan.get("source", plan.get("repo_id")),
        "revision": plan.get("revision"),
        "commit": plan.get("commit"),
        "plan_id": plan.get("plan_id"),
        "summary": {
            **counts,
            "skipped_size_mismatches": mismatches,
            "known_download_bytes": sum(r["size"] or 0 for r in transfers),
            "unknown_download_sizes": sum(r["size"] is None for r in transfers),
        },
        "warnings": warnings,
        "files": rows,
    }


def show_plan(path: str) -> None:
    plan = load_plan(path)
    files = plan["files"]
    sizes = [item["size"] for item in files if item.get("size") is not None]
    out = console()
    out.print(
        "download",
        str(plan.get("source", plan.get("repo_id", "-"))),
        str(plan.get("revision", "-")),
        str(plan.get("commit", "")),
        style="bold cyan",
        soft_wrap=True,
    )
    out.print(
        f"{len(files)} files, {sum(sizes)} known bytes, {len(files) - len(sizes)} unknown",
        soft_wrap=True,
    )
    plan_rows(
        out,
        ("字节", "下载路径"),
        ((item.get("size", "?"), item["path"]) for item in files),
    )
