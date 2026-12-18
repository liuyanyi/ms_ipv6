"""Smart HTTP ref discovery and create-only publication of an empty model branch."""

import base64
import hashlib
import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import quote

from .http import Site
from .model import add_branch, revision

ADVERTISEMENT = "application/x-git-upload-pack-advertisement"
MAX_REF_BYTES = 8 * 1024 * 1024

# A single immutable, parentless Git commit shared by independent model branches.
# The author timestamp is the original initialization time, not a per-run clock.
# Keep these bytes stable. The commit ID proves precisely which tree is empty.
_ROOT = (
    b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\n"
    b"author ms-io <ms-io@users.noreply.invalid> 1797575945 +0000\n"
    b"committer ms-io <ms-io@users.noreply.invalid> 1797575945 +0000\n"
    b"\nms-io initialize independent model branch\n"
)


def _sha1(data: bytes) -> bytes:
    return hashlib.sha1(data, usedforsecurity=False).digest()


EMPTY_COMMIT = _sha1(f"commit {len(_ROOT)}\0".encode() + _ROOT).hex()


@dataclass
class GitRefs:
    """Keep advertised tags separate so an absent branch cannot shadow one."""

    branches: dict[str, str] = field(default_factory=dict)
    tags: set[str] = field(default_factory=set)
    capabilities: set[bytes] = field(default_factory=set)

    def check_new(self, name: str) -> None:
        """Never use an empty, ambiguous or incompatible ref listing to authorize a push."""
        check_name(name)
        if not self.branches:
            raise ValueError("无法确认现有仓库的分支清单，禁止创建分支")
        if name in self.branches or name in self.tags:
            raise ValueError(f"同名分支或标签已存在，不能创建分支 {name}")
        if any(
            path.startswith(name + "/") or name.startswith(path + "/")
            for path in self.branches
        ):
            raise ValueError("待创建的分支与已有分支路径冲突")


def check_name(name: str) -> None:
    """Require a short branch name, not a qualified ref, pseudoref or commit ID."""
    revision(name)
    if (
        name in ("HEAD", "@")
        or name.startswith("refs/")
        or re.fullmatch(r"[0-9a-fA-F]{40}", name)
        or len(name.encode()) > 1024
        or any(len(part.encode()) > 255 for part in name.split("/"))
    ):
        raise ValueError("请用 --target-revision 指定有效的分支短名称")


def _packets(data: bytearray) -> Iterator[bytes | None]:
    """Decode Git pkt-lines. A flush packet is distinct from an empty record."""
    pos = 0
    while pos < len(data):
        header = data[pos : pos + 4]
        if not re.fullmatch(rb"[0-9a-f]{4}", header):
            raise ValueError("Git 引用包长度无效")
        length = int(header, 16)
        if length == 0:
            pos += 4
            yield None
            continue
        if not 4 <= length <= 65520 or pos + length > len(data):
            raise ValueError("Git 引用包超长或不完整")
        yield bytes(data[pos + 4 : pos + length]).removesuffix(b"\n")
        pos += length


def _refs(data: bytearray, service: str) -> GitRefs:
    """Parse a complete v0 advertisement, including the first record's capabilities."""
    packets = _packets(data)
    if (
        next(packets, None) != b"# service=" + service.encode()
        or next(packets, b"") is not None
    ):
        raise ValueError("Git 引用服务标识无效")
    found = GitRefs()
    for index, line in enumerate(packets):
        if line is None:
            if any(True for _ in packets):
                raise ValueError("Git 引用响应含多余记录")
            return found
        ref, nul, capabilities = line.partition(b"\0")
        if bool(nul) != (index == 0) or b"\0" in capabilities or b"\n" in line:
            raise ValueError("Git 引用记录无效")
        if index == 0:
            found.capabilities = set(capabilities.split())
        oid, _, path = ref.partition(b" ")
        if not re.fullmatch(rb"[0-9a-f]{40}", oid) or not path or b" " in path:
            raise ValueError("Git 引用缺少有效提交号或名称")
        if path.startswith(b"refs/heads/"):
            name = path.removeprefix(b"refs/heads/").decode("utf-8")
            add_branch(found.branches, name, oid.decode("ascii"))
        elif path.startswith(b"refs/tags/"):
            found.tags.add(path.removeprefix(b"refs/tags/").decode("utf-8"))
    raise ValueError("Git 引用响应未结束")


def _credentials(ms: Site) -> dict[str, str]:
    credentials = {}
    if ms.headers:
        token = ms.headers["Authorization"].removeprefix("Bearer ")
        auth = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
        credentials["Authorization"] = "Basic " + auth
    return credentials


def discover(ms: Site, repo: str, *, push: bool = False) -> GitRefs:
    """Use the same site and token as the model API, without login or redirects."""
    service = "git-receive-pack" if push else "git-upload-pack"
    url = f"{ms.site}/{quote(repo)}.git/info/refs?service={service}"
    mime = f"application/x-{service}-advertisement"
    with ms.request(
        "GET",
        url,
        headers={"Accept": mime, "Cache-Control": "no-cache"},
        credentials=_credentials(ms),
        follow_redirects=False,
    ) as response:
        ms.record("GET", response.status_code, None)
        actual = response.headers.get("content-type", "").split(";")[0].strip()
        if response.status_code != 200 or actual.lower() != mime:
            raise ValueError("Git 引用响应类型或状态无效")
        data = bytearray()
        for block in response.iter_bytes(65536):
            if len(data) + len(block) > MAX_REF_BYTES:
                raise ValueError("Git 引用响应过大")
            data.extend(block)
        return _refs(data, service)


def _pack_entry(kind: int, data: bytes) -> bytes:
    """Git PACK v2, non-delta object with a variable-length size."""
    size = len(data)
    prefix = bytearray([(kind << 4) | (size & 15)])
    size >>= 4
    while size:
        prefix[-1] |= 128
        prefix.append(size & 127)
        size >>= 7
    return bytes(prefix) + zlib.compress(data)


def _create_request(name: str) -> bytes:
    """Always create exactly one absent ref. No update, deletion, parent or user data."""
    check_name(name)
    command = (
        b"0" * 40 + f" {EMPTY_COMMIT} refs/heads/{name}\0 report-status\n".encode()
    )
    packet = f"{4 + len(command):04x}".encode() + command
    pack = (
        b"PACK\x00\x00\x00\x02\x00\x00\x00\x02"
        + _pack_entry(1, _ROOT)
        + _pack_entry(2, b"")
    )
    return packet + b"0000" + pack + _sha1(pack)


def create_empty_branch(ms: Site, repo: str, name: str) -> None:
    """Push the canonical root once. Even HTTP 200 requires an exact per-ref OK."""
    if not ms.headers:
        raise ValueError("创建分支需要 MODELSCOPE_API_TOKEN")
    check_name(name)
    refs = discover(ms, repo, push=True)
    refs.check_new(name)
    if b"report-status" not in refs.capabilities or any(
        c.startswith(b"object-format=") and c != b"object-format=sha1"
        for c in refs.capabilities
    ):
        raise ValueError("Git 服务缺少分支创建所需的状态报告或对象格式")
    result = "application/x-git-receive-pack-result"
    with ms.request(
        "POST",
        f"{ms.site}/{quote(repo)}.git/git-receive-pack",
        headers={
            "Content-Type": "application/x-git-receive-pack-request",
            "Accept": result,
        },
        credentials=_credentials(ms),
        follow_redirects=False,
        content=_create_request(name),
    ) as response:
        ms.record("POST", response.status_code, None)
        actual = response.headers.get("content-type", "").split(";")[0].strip()
        if response.status_code != 200 or actual.lower() != result:
            raise ValueError("Git 创建分支响应类型或状态无效")
        data = bytearray()
        for block in response.iter_bytes(8192):
            if len(data) + len(block) > 65536:
                raise ValueError("Git 创建分支响应过大")
            data.extend(block)
        if list(_packets(data)) != [
            b"unpack ok",
            b"ok refs/heads/" + name.encode(),
            None,
        ]:
            raise ValueError("Git 未确认创建指定分支。请先用 ms-io branches 核对")
