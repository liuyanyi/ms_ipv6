"""ModelScope v1 model endpoints, with strict response and listing semantics."""

import base64
import json
import os
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import httpx

from ..plans import canonical, parse_json
from .git_refs import EMPTY_COMMIT, check_name, create_empty_branch, discover
from .http import RemoteError, Site, origin, unwrap
from .model import (
    File,
    Head,
    Tree,
    add_branch,
    endpoint,
    file_path,
    hex_id,
    repo_id,
    revision,
    validate_paths,
)

DIRECTORY_LIMIT = 3000

# Only the China site has been verified to serve fresh, authenticated Git refs.
# Use the same source throughout planning, guarding, reconciliation and status.
GIT_REF_SITES = frozenset({"https://modelscope.cn"})


def _check_lfs_object(obj: dict, sha: str, size: int) -> None:
    if (
        obj.get("oid") != sha
        or type(obj.get("size")) is not int
        or obj["size"] != size
        or any(k in obj for k in ("error", "Error", "errors", "Errors"))
        or obj.get("success", True) is not True
        or obj.get("Success", True) is not True
        or obj.get("code", 200) not in (200, "200")
        or obj.get("Code", 200) not in (200, "200")
    ):
        raise ValueError("LFS 对象身份、长度或错误状态异常")


def parse_offer(data: dict, sha: str, size: int) -> str | None:
    """Only a positively identified error-free object with no upload action is a hit."""
    unwrap(data)
    objects = data.get("objects") if isinstance(data, dict) else None
    reused = data.get("reused-objects", []) if isinstance(data, dict) else []
    if reused != []:
        if (
            objects == []
            and isinstance(reused, list)
            and len(reused) == 1
            and isinstance(reused[0], dict)
            and type(reused[0].get("size")) is int
            and reused[0] == {"oid": sha, "size": size}
        ):
            return None
        raise ValueError("LFS 复用列表与请求对象不匹配")
    if (
        not isinstance(objects, list)
        or len(objects) != 1
        or not isinstance(objects[0], dict)
    ):
        raise ValueError("LFS 响应缺少唯一对象")
    obj = objects[0]
    _check_lfs_object(obj, sha, size)
    actions = obj.get("actions", {})
    if not isinstance(actions, dict):
        raise ValueError("无效的 LFS actions")
    if not actions:
        return None
    upload = actions.get("upload")
    if (
        set(actions) != {"upload"}
        or not isinstance(upload, dict)
        or not isinstance(upload.get("href"), str)
        or not upload["href"]
        or any(k in upload for k in ("error", "Error", "errors", "Errors"))
    ):
        raise ValueError("无法确认 LFS 上传协议")
    if (
        type(upload.get("offset", 0)) is not int
        or upload.get("offset", 0) != 0
        or upload.get("upload_header", {}) not in ({}, {"Range": "bytes=0-"})
        or upload.get("upload_parameters", {}) != {}
        or upload.get("header", {}) != {}
    ):
        raise ValueError("LFS 返回未支持的部分上传或额外参数，禁止猜测续传位置")
    url: str = upload["href"]
    origin(url)
    return url


def model_branches(site: Site, repo: str) -> dict[str, str]:
    """Resolve branch tips using the same endpoint and credentials as the model API."""
    if site.site in GIT_REF_SITES:
        return discover(site, repo).branches
    data = unwrap(site.api("/api/v1/models/" + quote(repo) + "/revisions")[0])
    if not isinstance(data, dict):
        raise ValueError("ModelScope 响应缺少数据对象")
    refs = data.get("RevisionMap")
    if not isinstance(refs, dict):
        raise ValueError("缺少目标分支清单")
    branches = refs.get("Branches")
    if not isinstance(branches, list) or any(
        section.get(k)
        for section in (data, refs)
        for k in ("HasMore", "NextPage", "Truncated", "NextPageToken")
    ):
        raise ValueError("缺少目标分支清单")
    tips: dict[str, str] = {}
    for item in branches:
        if not isinstance(item, dict):
            raise ValueError("目标分支清单无效")
        add_branch(tips, item.get("Revision"), item.get("Sha"))
    return tips


def resolve_model_branch(site: Site, repo: str, name: str) -> str:
    """Resolve one exact branch. Never fall back to the default branch or a tag."""
    commit = model_branches(site, repo).get(revision(name))
    if commit is None:
        raise ValueError(
            f"目标分支 {name} 不存在。请用 ms-io branches ms://{repo} 核对，或先准备独立分支"
        )
    return commit


class EmptyAfterAbort(ValueError):
    """An ambiguous null root. Only a verified parent lock can disambiguate it."""

    def __init__(self, parent: str, plan_id: str):
        self.parent = hex_id(parent, 40)
        self.plan_id = hex_id(plan_id)
        super().__init__("无法核验终止同步后的空目录")


def _directory_entries(
    data: dict, commit: str, root: str, *, verify_abort: bool
) -> list:
    """Return a complete page or fail closed on an ambiguous MS directory."""
    entries = data.get("Files")
    latest = data.get("LatestCommitter")
    # MS returns Files=null for both missing paths and an empty Git root.
    # The canonical root needs no parent lookup. An abort needs a verified lock.
    if commit == EMPTY_COMMIT:
        if (
            root
            or "Files" not in data
            or entries not in (None, [])
            or not isinstance(latest, dict)
            or latest.get("ShortId") != EMPTY_COMMIT[:8]
            or latest.get("Id") not in (None, "", commit)
        ):
            raise ValueError("无法核验新分支的空起点")
        entries = []
    null_root = "Files" in data and entries is None and not root and verify_abort
    count = len(entries) if isinstance(entries, list) else 0
    if (
        count >= DIRECTORY_LIMIT
        or any(
            data.get(k) for k in ("HasMore", "NextPage", "Truncated", "NextPageToken")
        )
        or any(k in data and data[k] != count for k in ("Total", "TotalCount"))
    ):
        raise ValueError("ModelScope 目录响应不完整或已截断")
    if null_root and isinstance(latest, dict):
        parents = latest.get("ParentIds")
        message = latest.get("Message")
        if (
            latest.get("ShortId") == commit[:8]
            and latest.get("Id") in (None, "", commit)
            and isinstance(parents, list)
            and len(parents) == 1
            and parents[0] != commit
            and isinstance(message, str)
            and message.startswith("ms-io abort ")
        ):
            raise EmptyAfterAbort(parents[0], message.removeprefix("ms-io abort "))
    if not isinstance(entries, list):
        raise ValueError("ModelScope 目录响应不完整或已截断")
    if root == ".sync" and not entries:
        raise ValueError("无法确认空 .sync/ 目录的归属")
    if (
        isinstance(latest, dict)
        and isinstance(latest.get("ShortId"), str)
        and latest.get("ShortId")
        and not root
        and not commit.startswith(latest["ShortId"])
    ):
        raise ValueError("ModelScope 清单版本不匹配")
    return entries


@dataclass(frozen=True)
class NewBranch:
    """An explicitly named missing branch. Never treat this as an observed head."""

    name: str
    visibility: str
    new_repo: bool = False

    def __post_init__(self) -> None:
        check_name(self.name)
        if self.new_repo and self.name.startswith("master/"):
            raise ValueError("目标分支路径与新仓的默认分支 master 冲突")

    @property
    def initial_head(self) -> Head:
        return Head(self.name, self.visibility, EMPTY_COMMIT)


class ModelScope(Site):
    """Read fixed snapshots and write to one explicitly selected repository."""

    def __init__(self, client: httpx.Client, uri: str):
        super().__init__(
            client,
            os.getenv("MODELSCOPE_ENDPOINT", "https://modelscope.cn"),
            os.getenv("MODELSCOPE_API_TOKEN"),
            ms=True,
        )
        self.uri = uri
        self.repo = repo_id(uri, "ms")
        self.base = "/api/v1/models/" + quote(self.repo)
        self.write_base = "/api/v1/repos/models/" + quote(self.repo)
        self._git_lock = threading.Lock()
        self._git_auth: dict[str, str] | None = None
        self.lfs_site = (
            endpoint(os.environ["MODELSCOPE_LFS_ENDPOINT"])
            if os.getenv("MODELSCOPE_LFS_ENDPOINT")
            else None
        )

    def _data(self, path: str, body: dict | None = None) -> dict:
        data = unwrap(self.api(path, body)[0])
        if not isinstance(data, dict):
            raise ValueError("ModelScope 响应缺少数据对象")
        return data

    @property
    def supports_branch_creation(self) -> bool:
        return self.site in GIT_REF_SITES

    def head(self, branch: str | None = None, *, allow_missing: bool = False) -> Head:
        """Resolve only actual branches. Do not infer absence from a generic 404."""
        start = self.branch_start(branch, allow_missing=allow_missing)
        if isinstance(start, NewBranch):
            raise ValueError(
                f"目标分支 {branch} 不存在。请用 ms-io branches {self.uri} 核对"
            )
        return start

    def branch_start(
        self,
        branch: str | None,
        *,
        allow_missing: bool = False,
    ) -> Head | NewBranch:
        """Only explicit branch names on verified sites can request creation."""
        if branch is not None:
            revision(branch)
        try:
            info = self._data(self.base)
        except RemoteError as e:
            if (
                allow_missing
                and self.headers
                and e.status == 404
                and e.code == 10010205001
            ):
                if branch and branch != "master":
                    if not self.supports_branch_creation:
                        raise ValueError("此站点新仓只支持默认的 master 分支") from None
                    return NewBranch(branch, "private", new_repo=True)
                return Head(branch or "master", "private", None)
            raise
        if info.get("IsAccessible") is False:
            raise RemoteError(403)
        visibility = info.get("Visibility")
        if type(visibility) is not int or visibility not in (1, 3, 5):
            raise ValueError("目标可见性未知")
        access = {1: "private", 3: "internal", 5: "public"}[visibility]
        default = info.get("DefaultBranch") or info.get("Revision")
        name = revision(branch if branch is not None else default)
        if self.supports_branch_creation and branch is not None:
            refs = discover(self, self.repo)
            if name not in refs.branches:
                if revision(default) not in refs.branches:
                    raise ValueError("无法确认默认分支，禁止创建目标分支")
                refs.check_new(name)
                return NewBranch(name, access)
            commit = refs.branches[name]
        else:
            commit = resolve_model_branch(self, self.repo, name)
        return Head(name, access, commit)

    def create_branch(self, name: str) -> None:
        """Never attempt a write on a site whose branch protocol is unknown."""
        if not self.supports_branch_creation:
            raise ValueError("此站点未支持自动创建目标分支")
        create_empty_branch(self, self.repo, name)

    def branches(self) -> dict[str, str]:
        """Read the same branch tips used by downloads and publication guards."""
        return model_branches(self, self.repo)

    def tree(self, commit: str) -> Tree:
        """Walk from the root. Never probe an unlisted directory or accept a truncated page."""
        hex_id(commit, 40)
        result: Tree = {}
        seen = set()
        pending = [""]
        while pending:
            root = pending.pop()
            params = {"Revision": commit, "Recursive": "False"}
            if root:
                params["Root"] = root
            data = self._data(self.base + "/repo/files?" + urlencode(params))
            entries = _directory_entries(
                data, commit, root, verify_abort=self.supports_branch_creation
            )
            for item in entries:
                if not isinstance(item, dict):
                    raise ValueError("无效目录项")
                path = file_path(item.get("Path"))
                if path.rpartition("/")[0] != root or path in seen:
                    raise ValueError("目录项重复或目录层级错误")
                seen.add(path)
                if item.get("Type") == "tree":
                    if path.startswith(".sync/"):
                        raise ValueError("未知的 .sync/ 子目录")
                    pending.append(path)
                    continue
                if item.get("Type") != "blob":
                    raise ValueError("未知 ModelScope 文件类型")
                sha = item.get("Sha256")
                if sha == "":
                    sha = None
                lfs = item.get("IsLFS")
                storage = "lfs" if lfs is True else "git" if lfs is False else "unknown"
                result[path] = File(
                    item.get("Size", -1),
                    sha,
                    storage,
                    "ms" if sha else "unknown",
                    git_oid=item.get("BlobId") or None,
                    last_change=item.get("Revision") or None,
                )
        validate_paths(set(result))
        return result

    def read(self, commit: str, path: str, size: int) -> Iterator[bytes]:
        """Read a fixed version through the raw model API."""
        params = urlencode(
            {"Revision": hex_id(commit, 40), "FilePath": file_path(path)}
        )
        return self.chunks(self.site + self.base + "/repo?" + params, size, commit)

    def create_private(self, license_id: str) -> None:
        """Create without changing an existing repository's visibility."""
        owner, name = self.repo.split("/")
        unwrap(
            self.api(
                "/api/v1/models",
                {"Path": owner, "Name": name, "Visibility": 1, "License": license_id},
            )[0]
        )

    def negotiate(self, sha: str, size: int) -> str | None:
        """Ask for exactly one object. No negotiation is made at plan time."""
        payload = {
            "operation": "upload",
            "objects": [{"oid": hex_id(sha), "size": size}],
        }
        data = self._data(self.write_base + "/info/lfs/objects/batch", payload)
        if data == {"objects": [], "reused-objects": []}:
            # This API lists uploads only. An omission alone is never evidence.
            self._confirm_object(sha, size)
            return None
        return parse_offer(data, sha, size)

    def _git_credentials(self) -> dict[str, str]:
        """Exchange the API token in memory, without writing SDK login state."""
        with self._git_lock:
            if self._git_auth is None:
                if not self.headers:
                    raise ValueError("无法认证 Git LFS 复用检查")
                token = self.headers["Authorization"].removeprefix("Bearer ")
                login = self._data("/api/v1/login", {"AccessToken": token})
                username, secret = login.get("Username"), login.get("AccessToken")
                if not all(isinstance(s, str) and s for s in (username, secret)):
                    raise ValueError("当前凭据不支持 Git LFS 复用检查")
                raw = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
                self._git_auth = {"Authorization": "Basic " + raw}
            return self._git_auth

    def _confirm_object(self, sha: str, size: int) -> None:
        """Require a download action for the exact OID and confirm real length via HEAD."""
        url = self.site + "/" + quote(self.repo) + ".git/info/lfs/objects/batch"
        mime = "application/vnd.git-lfs+json"
        payload = {
            "operation": "download",
            "transfers": ["basic"],
            "objects": [{"oid": sha, "size": size}],
        }
        with self.request(
            "POST",
            url,
            headers={"Accept": mime, "Content-Type": mime},
            content=canonical(payload),
            credentials=self._git_credentials(),
        ) as r:
            data = unwrap(parse_json(r.read()))
            self.record("POST", r.status_code, data)
        objects = data.get("objects") if isinstance(data, dict) else None
        if (
            not isinstance(objects, list)
            or len(objects) != 1
            or not isinstance(objects[0], dict)
        ):
            raise ValueError("缺少 Git LFS 对象证据")
        obj = objects[0]
        _check_lfs_object(obj, sha, size)
        actions = obj.get("actions")
        action = actions.get("download") if isinstance(actions, dict) else None
        if (
            not isinstance(action, dict)
            or any(k in action for k in ("error", "Error", "errors", "Errors"))
            or not isinstance(action.get("href"), str)
        ):
            raise ValueError("Git LFS 未确认目标对象可下载")
        href = action["href"]
        trusted = origin(href)
        headers = action.get("header", {})
        if trusted not in (self.site, self.lfs_site) or not isinstance(headers, dict):
            raise ValueError("未确认 LFS 下载站点，请核对 MODELSCOPE_LFS_ENDPOINT")
        auth = headers.get("Authorization")
        if auth is not None and (
            not isinstance(auth, str) or not auth.isascii() or not auth.isprintable()
        ):
            raise ValueError("无效 LFS 下载授权")
        with self.request(
            "HEAD",
            href,
            auth_site=trusted,
            credentials={"Authorization": auth} if auth else {},
        ) as r:
            self.record("HEAD", r.status_code, None)
            if (
                r.status_code != 200
                or r.headers.get("content-length") != str(size)
                or r.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError("复用对象实际长度不符或无法确认")

    def put(self, url: str, size: int, chunks: Iterable[bytes]) -> None:
        """Perform a length-delimited PUT. Only explicitly trusted origins receive tokens."""
        headers = {
            "Content-Length": str(size),
            "Content-Type": "application/octet-stream",
        }
        auth = self.lfs_site if origin(url) == self.lfs_site else self.site
        with self.request(
            "PUT", url, headers=headers, content=chunks, auth_site=auth
        ) as r:
            data = r.read()
            if data.strip() and (
                "json" in r.headers.get("content-type", "")
                or data.lstrip().startswith(b"{")
            ):
                body = parse_json(data)
                self.record("PUT", r.status_code, body)
                unwrap(body, r.status_code)
            else:
                self.record("PUT", r.status_code, None)

    def commit(self, branch: str, actions: list[dict], message: str) -> str | None:
        """Send a single commit. Recovery reads the remote marker before any retry."""
        payload = {"commit_message": message, "actions": actions}
        try:
            reply, _ = self.api(
                self.write_base + "/commit/" + quote(revision(branch), safe=""), payload
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            # A broken success body may follow a durable commit. Read back the
            # checkpoint exactly as for a lost response, without replaying POST.
            return None
        if not isinstance(reply, dict):
            return None
        data = unwrap(reply)
        if isinstance(data, dict):
            for key in ("Sha", "CommitId", "commit_id", "oid", "sha"):
                if data.get(key):
                    return hex_id(data[key], 40)
        return None
