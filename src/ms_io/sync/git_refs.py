"""Read a full branch tip via Git smart HTTP discovery, without fetching a pack."""

import base64
import re
from collections.abc import Iterator
from urllib.parse import quote

from .http import Site

ADVERTISEMENT = "application/x-git-upload-pack-advertisement"
MAX_REF_BYTES = 8 * 1024 * 1024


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


def _branch(data: bytearray, name: str) -> str:
    """Require an exact refs/heads match and a complete v0 advertisement."""
    packets = _packets(data)
    if (
        next(packets, None) != b"# service=git-upload-pack"
        or next(packets, b"") is not None
    ):
        raise ValueError("Git 引用服务标识无效")
    wanted = b"refs/heads/" + name.encode()
    found = None
    for index, line in enumerate(packets):
        if line is None:
            if any(True for _ in packets):
                raise ValueError("Git 引用响应含多余记录")
            if found is None:
                raise ValueError(f"无法唯一确定目标分支 {name}")
            return found
        ref, nul, capabilities = line.partition(b"\0")
        if bool(nul) != (index == 0) or b"\0" in capabilities or b"\n" in line:
            raise ValueError("Git 引用记录无效")
        oid, _, path = ref.partition(b" ")
        if not re.fullmatch(rb"[0-9a-f]{40}", oid) or not path or b" " in path:
            raise ValueError("Git 引用缺少有效提交号或名称")
        if path == wanted:
            if found is not None or oid == b"0" * 40:
                raise ValueError(f"无法唯一确定目标分支 {name}")
            found = oid.decode("ascii")
    raise ValueError("Git 引用响应未结束")


def branch_tip(ms: Site, repo: str, name: str) -> str:
    """Use the same site and token as the model API, without login or redirects."""
    url = f"{ms.site}/{quote(repo)}.git/info/refs?service=git-upload-pack"
    credentials = {}
    if ms.headers:
        token = ms.headers["Authorization"].removeprefix("Bearer ")
        auth = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
        credentials["Authorization"] = "Basic " + auth
    with ms.request(
        "GET",
        url,
        headers={"Accept": ADVERTISEMENT, "Cache-Control": "no-cache"},
        credentials=credentials,
        follow_redirects=False,
    ) as response:
        ms.record("GET", response.status_code, None)
        mime = response.headers.get("content-type", "").split(";")[0].strip()
        if response.status_code != 200 or mime.lower() != ADVERTISEMENT:
            raise ValueError("Git 引用响应类型或状态无效")
        data = bytearray()
        for block in response.iter_bytes(65536):
            if len(data) + len(block) > MAX_REF_BYTES:
                raise ValueError("Git 引用响应过大")
            data.extend(block)
        return _branch(data, name)
