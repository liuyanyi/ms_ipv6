"""Exact raw-byte commit actions and body budgeting."""

import base64
from pathlib import PurePosixPath

from modelscope_hub.constants import MODEL_LFS_SUFFIX

from ..plans import canonical
from .model import File, file_path

MAX_BODY = 8 * 1024 * 1024
MAX_ACTIONS = 256
INLINE_NAMES = {
    "readme.md",
    ".gitattributes",
    ".gitignore",
    "configuration.json",
    "configuration.yaml",
    "configuration.yml",
    "dataset_infos.json",
    "config.json",
    ".msc",
    ".mdl",
}


def storage(path: str, size: int) -> str:
    """Apply v0.4.6 model defaults independent of per-machine tuning."""
    name = PurePosixPath(path.lower())
    if name.name in INLINE_NAMES:
        return "git"
    return "lfs" if size > 65536 or name.suffix in MODEL_LFS_SUFFIX else "git"


def inline(path: str, data: bytes, action: str = "create") -> dict:
    """Encode bytes without newline translation."""
    return {
        "action": action,
        "path": file_path(path),
        "type": "normal",
        "size": len(data),
        "sha256": "",
        "content": base64.b64encode(data).decode("ascii"),
        "encoding": "base64" if action != "delete" else "",
    }


def pointer(path: str, file: File, action: str = "create") -> dict:
    """Reference a previously confirmed LFS object."""
    if not file.sha256:
        raise ValueError("缺少 LFS 摘要")
    return {
        "action": action,
        "path": file_path(path),
        "type": "lfs",
        "size": file.size,
        "sha256": file.sha256,
        "content": "",
        "encoding": "",
    }


def action_bytes(path: str, file: File, action: str) -> int:
    """Measure an action without allocating its inline content."""
    if storage(path, file.size) == "lfs":
        return len(canonical(pointer(path, file, action)))
    template = inline(path, b"", action)
    template["size"] = file.size
    return len(canonical(template)) + 4 * ((file.size + 2) // 3)


def check_budget(actions: list[dict], message: str) -> None:
    """Check actual commit bytes against the same limits as planning."""
    if (
        len(actions) > MAX_ACTIONS
        or len(canonical({"commit_message": message, "actions": actions})) > MAX_BODY
    ):
        raise ValueError("提交超出计划预算")
