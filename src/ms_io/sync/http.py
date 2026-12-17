"""Small explicit HTTP boundary. Never print provider bodies or signed URLs."""

import hashlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from ..plans import canonical, parse_json
from .model import File, endpoint

CHUNK = 1024 * 1024


def response_shape(value: Any, depth: int = 0) -> Any:
    """Retain protocol field presence, types and error codes, never free text."""
    fields = {
        "Code",
        "code",
        "Message",
        "message",
        "Success",
        "success",
        "Data",
        "data",
        "error",
        "Error",
        "errors",
        "objects",
        "reused-objects",
        "offset",
        "upload_header",
        "upload_parameters",
        "download",
        "oid",
        "size",
        "actions",
        "upload",
        "href",
        "header",
        "headers",
        "verify",
        "Sha",
        "CommitId",
        "commit_id",
        "sha",
        "Files",
        "RevisionMap",
        "Branches",
        "Tags",
        "Revision",
        "IsLFS",
        "Sha256",
    }
    if depth >= 7:
        return "..."
    if isinstance(value, dict):
        return {
            key: item
            if key in ("code", "Code") and type(item) is int
            else response_shape(item, depth + 1)
            for key, item in value.items()
            if key in fields
        }
    if isinstance(value, list):
        return [response_shape(v, depth + 1) for v in value[:1]]
    return type(value).__name__


def _error_body(response: httpx.Response) -> Any:
    data = bytearray()
    for block in response.iter_bytes(8192):
        if len(data) + len(block) > 65536:
            return None
        data.extend(block)
    try:
        return parse_json(bytes(data))
    except ValueError:
        return None


class RemoteError(ValueError):
    """A sanitized remote failure with enough information to decide on retry."""

    def __init__(self, status: int, code: int | None = None):
        self.status = status
        self.code = code
        self.transient = status in (0, 408, 429, 500, 502, 503, 504) or (
            status == 200 and code in (408, 429, 500, 502, 503, 504)
        )
        category = {
            0: "网络错误或超时",
            401: "认证失败",
            403: "无权限",
            404: "路径不存在或不可见",
            429: "限流",
        }.get(status, "服务端拒绝或异常响应")
        super().__init__(f"{category} (HTTP {status}, code={code})")


def origin(url: str) -> str:
    """Extract a safe HTTPS origin, including for LFS presigned URLs."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme == "https"
            and not parts.fragment
            and not any(ord(c) <= 32 for c in url)
        ):
            return endpoint("https://" + parts.netloc)
    except (ValueError, TypeError):
        pass
    raise ValueError("远端地址必须使用 HTTPS 且不含用户信息")


def _code(body: Any) -> int | None:
    value = body.get("Code", body.get("code")) if isinstance(body, dict) else None
    if str(value).isdigit() and len(str(value)) <= 12:
        return int(str(value))
    return None


def unwrap(body: Any, status: int = 200) -> Any:
    """Distinguish API-level failure from transport success."""
    if not isinstance(body, dict):
        raise ValueError("无效的远端 JSON 对象")
    code = _code(body)
    if (
        body.get("Success", True) is not True
        or body.get("success", True) is not True
        or (("Code" in body or "code" in body) and code not in (0, 200, 201))
        or "error" in body
        or "Error" in body
    ):
        raise RemoteError(status, code)
    return body.get("Data", body)


class Site:
    """Use isolated raw requests without inherited cookies, auth or redirects."""

    def __init__(
        self, client: httpx.Client, site: str, token: str | None, *, ms: bool = False
    ):
        self.client = client
        self.site = endpoint(site)
        self.trace: Callable[[dict], None] | None = None
        self.headers = {}
        if token:
            if not token.isascii() or any(
                ord(c) <= 32 or ord(c) >= 127 or c == ";" for c in token
            ):
                raise ValueError("令牌格式无效")
            self.headers["Authorization"] = "Bearer " + token
            if ms:
                self.headers["Cookie"] = "m_session_id=" + token

    @contextmanager
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        content: bytes | Iterable[bytes] | None = None,
        auth_site: str | None = None,
        credentials: dict[str, str] | None = None,
        follow_redirects: bool = True,
    ) -> Iterator[httpx.Response]:
        """Strip site credentials across redirects. Never redirect a write."""
        try:
            trusted = auth_site or self.site
            for _ in range(6):
                request_headers = {
                    "Accept-Encoding": "identity",
                    "User-Agent": "ms-io",
                    **(headers or {}),
                }
                if origin(url) == trusted:
                    request_headers.update(
                        self.headers if credentials is None else credentials
                    )
                req = httpx.Request(
                    method, url, headers=request_headers, content=content
                )
                response = self.client.send(
                    req, stream=True, follow_redirects=False, auth=None
                )
                try:
                    if (
                        follow_redirects
                        and response.is_redirect
                        and method in ("GET", "HEAD")
                        and "location" in response.headers
                    ):
                        url = urljoin(url, response.headers["location"])
                        continue
                    if not response.is_success:
                        body = _error_body(response)
                        self.record(method, response.status_code, body)
                        raise RemoteError(response.status_code, _code(body))
                    yield response
                    return
                finally:
                    response.close()
            raise ValueError("重定向过多")
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            if isinstance(exc, httpx.InvalidURL):
                raise ValueError("无效的远端 URL") from None
            raise RemoteError(0) from None

    def record(self, method: str, status: int, body: Any) -> None:
        """Optionally capture a sanitized S0 response without paths, URLs or headers."""
        if self.trace:
            self.trace(
                {"method": method, "status": status, "shape": response_shape(body)}
            )

    def api(self, path: str, body: dict | None = None) -> tuple[Any, httpx.Headers]:
        """Read JSON, or POST exactly once. Expose headers for pagination."""
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("无效的 API 路径")
        method = "GET" if body is None else "POST"
        with self.request(
            method,
            self.site + path,
            headers={"Content-Type": "application/json"} if body is not None else None,
            content=canonical(body) if body is not None else None,
        ) as r:
            raw = r.read()
            data = parse_json(raw) if raw else None
            self.record(method, r.status_code, data)
            return data, r.headers

    def chunks(self, url: str, size: int, commit: str) -> Iterator[bytes]:
        """Pull exactly the expected raw bytes, with no transparent text conversion."""
        total = 0
        with self.request("GET", url) as r:
            if (
                r.status_code != 200
                or r.headers.get("content-encoding", "identity") != "identity"
                or r.headers.get("x-repo-commit", commit) != commit
            ):
                raise ValueError("文件响应版本或编码异常")
            if "content-length" in r.headers and r.headers["content-length"] != str(
                size
            ):
                raise ValueError("文件长度与清单不符")
            for chunk in r.iter_bytes(CHUNK):
                total += len(chunk)
                if total > size:
                    raise ValueError("文件超出计划长度")
                yield chunk
        if total != size:
            raise ValueError("文件未完整读取")


def checked(chunks: Iterable[bytes], file: File) -> Iterator[bytes]:
    """Hash while forwarding. The caller must consume the entire iterable."""
    sha = hashlib.sha256()
    size = 0
    for chunk in chunks:
        size += len(chunk)
        if size > file.size:
            raise ValueError("读取超出计划长度")
        sha.update(chunk)
        yield chunk
    if size != file.size or sha.hexdigest() != file.sha256:
        raise ValueError("文件长度或 SHA-256 不匹配，禁止发布")
