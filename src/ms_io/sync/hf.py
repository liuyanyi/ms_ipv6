"""Hugging Face model API reads pinned to immutable commits."""

import os
import re
from collections.abc import Iterator
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .http import Site, origin
from .model import (
    File,
    Tree,
    add_branch,
    file_path,
    hex_id,
    repo_id,
    revision,
    validate_paths,
)


def _declared_license(info: dict) -> str | None:
    """Return a single consistent license ID from the resolved model metadata."""
    card = info.get("cardData")
    tags = info.get("tags", [])
    if card is not None and not isinstance(card, dict):
        return None
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return None
    ids = {
        tag.removeprefix("license:").strip().lower()
        for tag in tags
        if tag.startswith("license:")
    }
    if card and "license" in card:
        value = card["license"]
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if not isinstance(value, str):
            return None
        ids.add(value.strip().lower())
    return ids.pop() if len(ids) == 1 else None


class HuggingFace(Site):
    """Resolve a source once. All later reads use its full commit ID."""

    def __init__(self, client: httpx.Client, uri: str):
        super().__init__(
            client,
            os.getenv("HF_ENDPOINT", "https://huggingface.co"),
            os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_API_TOKEN"),
        )
        self.uri = uri
        self.repo = repo_id(uri, "hf")
        self.base = "/api/models/" + quote(self.repo)

    def branches(self) -> dict[str, str]:
        """Discover named source branches without reading any model files."""
        data, headers = self.api(self.base + "/refs")
        branches = data.get("branches") if isinstance(data, dict) else None
        if (
            not isinstance(branches, list)
            or "next" in headers.get("link", "").lower()
            or headers.get("x-next-page")
            or headers.get("x-has-more") == "true"
            or any(
                data.get(k)
                for k in ("hasMore", "nextPage", "truncated", "nextPageToken")
            )
        ):
            raise ValueError("HF 分支清单无效或不完整")
        tips: dict[str, str] = {}
        for item in branches:
            if not isinstance(item, dict):
                raise ValueError("HF 分支信息无效")
            if item.get("ref") != "refs/heads/" + revision(item.get("name")):
                raise ValueError("HF 分支引用与名称不一致")
            add_branch(tips, item["name"], item.get("targetCommit"))
        return tips

    def snapshot(self, ref: str | None) -> tuple[str, Tree]:
        """Return the pinned file listing without requiring a license."""
        commit, tree, _ = self.snapshot_with_license(ref)
        return commit, tree

    def snapshot_with_license(self, ref: str | None) -> tuple[str, Tree, str | None]:
        """Cross-check the paginated tree against model metadata when available."""
        path = self.base
        if ref is not None:
            path += "/revision/" + quote(revision(ref), safe="")
        info, _ = self.api(path)
        if not isinstance(info, dict):
            raise ValueError("HF 仓库元数据无效")
        commit = hex_id(info.get("sha"), 40)
        if ref and re.fullmatch(r"[a-f0-9]{40}", ref) and commit != ref:
            raise ValueError("HF 源提交与指定版本不符")
        listing = self.base + "/tree/" + commit
        path = listing + "?recursive=true"
        visited = set()
        seen = set()
        result: Tree = {}
        while path:
            if path in visited:
                raise ValueError("HF 分页循环")
            visited.add(path)
            entries, headers = self.api(path)
            if not isinstance(entries, list) or (not entries and len(visited) > 1):
                raise ValueError("HF 分页缺失或格式错误")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("HF 文件元数据无效")
                name = file_path(entry.get("path"))
                if name.split("/")[0] == ".sync":
                    raise ValueError("源占用保留目录 .sync/")
                if name in seen:
                    raise ValueError("HF 目录项重复")
                seen.add(name)
                if entry.get("type") == "directory":
                    continue
                if entry.get("type") != "file":
                    raise ValueError("HF 文件类型未知")
                size = entry.get("size", -1)
                lfs = entry.get("lfs")
                xet_id = entry.get("xetHash")
                sha = None
                if lfs is not None:
                    storage = "lfs"
                    if (
                        not isinstance(lfs, dict)
                        or type(lfs.get("size")) is not int
                        or lfs["size"] != size
                    ):
                        raise ValueError("HF LFS 元数据不完整")
                    sha = lfs.get("oid") or lfs.get("sha256") or None
                    if lfs.get("sha256") and lfs["sha256"] != sha:
                        raise ValueError("HF LFS 摘要冲突")
                elif xet_id is not None or not entry.get("oid"):
                    # Incomplete metadata must not authorize a raw download for hashing.
                    storage = "unknown"
                else:
                    storage = "git"
                result[name] = File(
                    size,
                    sha,
                    storage,
                    "hf-lfs" if sha else "unknown",
                    git_oid=entry.get("oid"),
                    xet_id=xet_id,
                )
            link = headers.get("link", "")
            links = re.findall(r'<([^>]+)>\s*;\s*rel="?next"?(?:,|$)', link, flags=re.I)
            if len(links) > 1 or ("next" in link.lower() and len(links) != 1):
                raise ValueError("HF 分页头无效")
            if not links:
                if (
                    headers.get("x-next-page")
                    or headers.get("x-has-more") == "true"
                    or (len(entries) >= 1000 and "siblings" not in info)
                ):
                    raise ValueError("HF 分页可能截断")
                break
            url = urljoin(self.site + path, links[0])
            parts = urlsplit(url)
            if origin(url) != self.site or parts.path != listing or not parts.query:
                raise ValueError("HF 分页改变了站点或固定版本")
            path = listing + "?" + parts.query
        if "siblings" in info:
            siblings = info["siblings"]
            if not isinstance(siblings, list) or not all(
                isinstance(f, dict) and isinstance(f.get("rfilename"), str)
                for f in siblings
            ):
                raise ValueError("HF 文件清单无效")
            if len(result) != len(siblings) or set(result) != {
                f["rfilename"] for f in siblings
            }:
                raise ValueError("HF 分页清单不完整")
        validate_paths(set(result))
        return commit, result, _declared_license(info)

    def read(self, commit: str, path: str, size: int) -> Iterator[bytes]:
        """Read a single immutable raw file."""
        url = f"{self.site}/{quote(self.repo)}/resolve/{hex_id(commit, 40)}/{quote(file_path(path))}"
        return self.chunks(url, size, commit)
