"""Validated identities shared by live snapshots and offline replay."""

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from ..download.plan import repository_id

LOCK = ".sync/lock.json"
STATE = ".sync/state.json"
MANIFEST = ".sync/manifest.json"
TOOLS = {LOCK, STATE, MANIFEST}
FORMAT = "ms-io/v1"


def now() -> str:
    """Return an unambiguous UTC timestamp."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def repo_id(uri: str, platform: str) -> str:
    """Require explicit unambiguous platform URIs for synchronization."""
    prefix = platform + "://"
    if not isinstance(uri, str) or not uri.startswith(prefix):
        raise ValueError("仅支持 hf://owner/repo → ms://owner/repo 模型仓库")
    value = uri[len(prefix) :]
    if (
        value.startswith("ms://")
        or repository_id(value) != value
        or not all(re.fullmatch(r"[\w.-]+", part) for part in value.split("/"))
    ):
        raise ValueError("非法仓库 URI")
    return value


def endpoint(value: str) -> str:
    """Validate origins before attaching credentials or persisting a site."""
    if not isinstance(value, str) or not re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/?", value
    ):
        raise ValueError("站点必须是无凭据、路径和查询参数的 HTTPS 地址")
    parsed = urlsplit(value)
    if parsed.port == 0 or not parsed.hostname:
        raise ValueError("站点端口或域名无效")
    return value.rstrip("/").lower()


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


def hex_id(value: Any, length: int = 64) -> str:
    """Check a full, lowercase hexadecimal digest."""
    if (
        not isinstance(value, str)
        or len(value) != length
        or not re.fullmatch("[a-f0-9]+", value)
    ):
        raise ValueError(f"需要 {length} 位十六进制摘要")
    return value


def add_branch(branches: dict[str, str], name: object, commit: object) -> None:
    """Accept only one complete, usable tip per branch, never tags or placeholders."""
    ref = revision(name)
    sha = hex_id(commit, 40)
    if ref in branches or sha == "0" * 40:
        raise ValueError(f"无法唯一确定分支 {ref} 的提交")
    branches[ref] = sha


def file_path(path: object) -> str:
    """Validate POSIX repository paths, independently of the local OS."""
    if (
        not isinstance(path, str)
        or re.search(r"[\x00-\x1f\x7f\\:]", path)
        or any(
            part in ("", ".", "..") or part.lower() == ".git"
            for part in path.split("/")
        )
    ):
        raise ValueError("非法远端文件路径")
    return path


def validate_paths(paths: set[str]) -> None:
    """Reject file/directory collisions, including filtered-out targets."""
    for path in paths:
        parent = file_path(path).rpartition("/")[0]
        while parent:
            if parent in paths:
                raise ValueError(f"文件与目录冲突 {parent}")
            parent = parent.rpartition("/")[0]


@dataclass(frozen=True)
class File:
    """Evidence for one file. Git and Xet identifiers are never content digests."""

    size: int
    sha256: str | None
    storage: str
    evidence: str
    git_oid: str | None = None
    xet_id: str | None = None
    last_change: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.size) is not int
            or self.size < 0
            or self.storage not in ("git", "lfs", "unknown")
        ):
            raise ValueError("缺少可信文件大小或存储类型")
        if self.evidence not in ("hf-lfs", "ms", "computed", "unknown") or (
            (self.sha256 is None) != (self.evidence == "unknown")
        ):
            raise ValueError("摘要及来源不匹配")
        if self.sha256 is not None:
            hex_id(self.sha256)
        if self.xet_id is not None:
            hex_id(self.xet_id)
        for oid in (self.git_oid, self.last_change):
            if oid is not None:
                hex_id(oid, 40)

    def json(self) -> dict:
        """Serialize without empty auxiliary IDs."""
        return {k: v for k, v in asdict(self).items() if v is not None or k == "sha256"}

    def identity(self) -> dict:
        """Return only independently comparable content fields."""
        return {"size": self.size, "sha256": self.sha256}

    def matches(self, other: "File | None") -> bool:
        """Compare size and actual content digest, never just file size."""
        return bool(other and self.sha256 and self.identity() == other.identity())


Tree = dict[str, File]


@dataclass(frozen=True)
class Head:
    """A resolved ModelScope branch or an explicitly absent repository."""

    branch: str
    visibility: str
    commit: str | None

    def __post_init__(self) -> None:
        revision(self.branch)
        if self.visibility not in ("private", "internal", "public"):
            raise ValueError("目标仓库可见性未知")
        if self.commit is not None:
            hex_id(self.commit, 40)
        elif self.visibility != "private" or self.branch != "master":
            raise ValueError("新建目标只支持私有仓库的 master 分支")
