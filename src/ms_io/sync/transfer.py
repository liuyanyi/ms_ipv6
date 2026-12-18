"""Stream HF LFS objects and prepare regular Git files during execution."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from tempfile import SpooledTemporaryFile
from threading import Event, Lock

from .actions import MAX_BODY, inline, pointer
from .hf import HuggingFace
from .http import CHUNK, RemoteError, checked
from .model import File, hex_id
from .ms import ModelScope


class AdoptionConflict(ValueError):
    """First adoption proved a same-size regular file has different content."""

    def __init__(self, path: str):
        self.path = path
        super().__init__(
            f"首次接管发现目标内容不同 {path}，请核对后终止同步。确认覆盖时用 --overwrite-path 指定该路径"
        )


class BudgetExceeded(ValueError):
    """A whole-file reservation would exceed the reader's budget."""


@dataclass
class Metrics:
    """Payload counters. Network protocol and base64 overhead are separate."""

    read_bytes: int = 0
    put_bytes: int = 0
    retry_read_bytes: int = 0
    retry_put_bytes: int = 0
    uploaded_bytes: int = 0
    reused_bytes: int = 0
    inline_bytes: int = 0
    transfer_reserved_bytes: int = 0
    blob_requests: int = 0
    preflight_seconds: float = 0
    prepare_seconds: float = 0
    put_window_seconds: float = 0
    peak_puts: int = 0
    commit_count: int = 0
    commit_bytes: int = 0
    commit_guard_seconds: float = 0
    commit_seconds: float = 0
    commit_wait_seconds: float = 0
    commit_sleep_seconds: float = 0
    commit_head_seconds: float = 0
    commit_polls: int = 0
    commit_stale_polls: int = 0
    verify_seconds: float = 0
    final_check_seconds: float = 0

    def report(self) -> dict:
        """Produce a portable report, without provider responses."""
        return {
            **asdict(self),
            "commit_reconcile_seconds": max(
                0.0,
                self.commit_wait_seconds
                - self.commit_sleep_seconds
                - self.commit_head_seconds,
            ),
        }


class Transfer:
    """Produce one reviewed batch, using at most one streaming body per worker."""

    def __init__(
        self,
        hf: HuggingFace,
        ms: ModelScope,
        plan: dict,
        workers: int,
        guard: Callable[[], None],
        *,
        transfer_budget: int | None = None,
    ):
        if transfer_budget is not None and (
            type(transfer_budget) is not int or transfer_budget < 0
        ):
            raise ValueError("传输预算必须为非负整数字节数")
        self.hf = hf
        self.ms = ms
        self.plan = plan
        self.commit = plan["source"]["commit"]
        self.workers = workers
        self.guard = guard
        # Only a serial Git-only batch can reach negotiation before creating
        # its first checkpoint. A real PUT still needs the lock first.
        self.lock_before_put: Callable[[], None] | None = None
        self._lock_seconds = 0.0
        self.transfer_budget = transfer_budget
        self.metrics = Metrics()
        self.cancel = Event()
        self.mutex = Lock()
        self.ready: set[str] = set()
        self.realized: dict[str, str] = {}
        # Only Git files actually prepared for this plan have late-bound digests.
        self.git_sha256: dict[str, str] = {}
        self.lf_digests: dict[str, dict] = {}
        self._active_puts = 0
        self._first_put: float | None = None
        self._last_put = 0.0

    def _reserve(self, size: int) -> None:
        """Reserve a whole source read before opening it, including every retry."""
        with self.mutex:
            total = self.metrics.transfer_reserved_bytes + size
            if self.transfer_budget is not None and total > self.transfer_budget:
                raise BudgetExceeded(
                    f"本次传输预算不足，下一次尝试累计需 {total} 字节，"
                    f"上限 {self.transfer_budget} 字节。请先用 ms-io sync status 核对文件和锁"
                )
            self.metrics.transfer_reserved_bytes = total

    def _put(self, url: str, size: int, body: Generator[bytes, None, None]) -> None:
        """Time overlapping PUTs as one wall-clock interval per batch."""
        with self.mutex:
            if self._first_put is None:
                self._first_put = time.monotonic()
            self._active_puts += 1
            self.metrics.peak_puts = max(self._active_puts, self.metrics.peak_puts)
        try:
            self.ms.put(url, size, body)
        finally:
            with self.mutex:
                self._last_put = time.monotonic()
                self._active_puts -= 1

    def _count(self, n: int, *, read: bool, put: bool, retry: bool) -> None:
        if self.cancel.is_set():
            raise ValueError("传输已取消")
        with self.mutex:
            m = self.metrics
            if retry:
                if read:
                    m.retry_read_bytes += n
                if put:
                    m.retry_put_bytes += n
            else:
                if read:
                    m.read_bytes += n
                if put:
                    m.put_bytes += n
                limits = self.plan["summary"]
                if (
                    m.read_bytes > limits["read_upper_bytes"]
                    or m.put_bytes > limits["upload_upper_bytes"]
                ):
                    raise ValueError("传输超出计划上界")

    def _body(
        self,
        path: str,
        f: File,
        retry: bool,
        put: bool,
        staged: SpooledTemporaryFile[bytes] | None = None,
    ) -> Generator[bytes, None, None]:
        if staged is None:
            chunks = self.hf.read(self.commit, path, f.size)
        else:
            staged.seek(0)
            chunks = iter(lambda: staged.read(CHUNK), b"")
        for block in checked(chunks, f):
            self._count(len(block), read=staged is None, put=put, retry=retry)
            yield block

    def _inline(self, path: str, data: bytes) -> bytes:
        if b"\r\n" in data:
            # Diagnose normalization without accepting it as a successful copy.
            normalized = data.replace(b"\r\n", b"\n")
            self.lf_digests[path] = {
                "size": len(normalized),
                "sha256": hashlib.sha256(normalized).hexdigest(),
            }
        self.metrics.inline_bytes += len(data)
        self.realized[path] = "INLINE"
        return data

    def _read_git(
        self, path: str, src: File, staged: SpooledTemporaryFile[bytes]
    ) -> File:
        """Verify the pinned Git blob and compute its content SHA-256 in one HF read."""
        for attempt in range(3):
            self._reserve(src.size)
            staged.seek(0)
            staged.truncate()
            oid = hashlib.sha1(f"blob {src.size}\0".encode(), usedforsecurity=False)
            sha = hashlib.sha256()
            try:
                for block in self.hf.read(self.commit, path, src.size):
                    self._count(len(block), read=True, put=False, retry=attempt > 0)
                    sha.update(block)
                    oid.update(block)
                    staged.write(block)
            except RemoteError as exc:
                if not exc.transient or attempt == 2:
                    raise
                self.cancel.wait(0.25 * 2**attempt)
                continue
            if staged.tell() != src.size or oid.hexdigest() != src.git_oid:
                raise ValueError(f"HF 普通文件与计划的 Git 对象不匹配 {path}")
            return replace(src, sha256=sha.hexdigest(), evidence="computed")
        raise AssertionError("unreachable")

    def _git_action(self, row: dict, action: str) -> dict:
        """MS may require an LFS OID before accepting a regular HF file."""
        path = row["path"]
        # At most one regular file is staged at a time. Inline actions fit in memory.
        with SpooledTemporaryFile(max_size=MAX_BODY, mode="w+b") as staged:
            f = self._read_git(path, File(**row["source"]), staged)
            if row.get("require_match") and f.sha256 != row["target"]["sha256"]:
                raise AdoptionConflict(path)
            self.git_sha256[path] = hex_id(f.sha256)
            if row["storage"] == "git":
                staged.seek(0)
                return inline(path, self._inline(path, staged.read()), action)
            self._prepare(row, f, staged)
            return pointer(path, f, action)

    def _prepare(
        self, row: dict, f: File, staged: SpooledTemporaryFile[bytes] | None = None
    ) -> bytes | None:
        sha = hex_id(f.sha256)
        for attempt in range(3):
            if self.cancel.is_set():
                raise ValueError("传输已取消")
            try:
                if row["storage"] == "git":
                    self._reserve(f.size)
                    data = b"".join(self._body(row["path"], f, attempt > 0, False))
                    return self._inline(row["path"], data)
                self.guard()
                with self.mutex:
                    self.metrics.blob_requests += 1
                url = self.ms.negotiate(sha, f.size)
                if url is None:
                    with self.mutex:
                        self.metrics.reused_bytes += f.size
                        self.realized[row["path"]] = (
                            "REUSE" if staged is None else "REFERENCE"
                        )
                    return None
                if row["transfer"] == "REUSE":
                    raise ValueError("未确认可复用对象，额外传输需要重新审阅")
                if self.lock_before_put is not None:
                    start = time.monotonic()
                    try:
                        self.lock_before_put()
                    except RemoteError as exc:
                        # Never let the object retry loop repeat a lock POST.
                        raise ValueError(
                            "上传前未能确认锁，请用 ms-io sync status 核对"
                        ) from exc
                    finally:
                        self._lock_seconds += time.monotonic() - start
                    self.lock_before_put = None
                self.guard()
                if staged is None:
                    self._reserve(f.size)
                body = self._body(row["path"], f, attempt > 0, True, staged)
                try:
                    self._put(url, f.size, body)
                    # A transport can return before consuming the iterator. Exhaust
                    # its final digest check and reject any unsent payload.
                    if next(body, None) is not None:
                        raise ValueError("PUT 未发送完整对象")
                finally:
                    body.close()
                with self.mutex:
                    self.metrics.uploaded_bytes += f.size
                    self.realized[row["path"]] = "TRANSFER"
                return None
            except RemoteError as exc:
                if not exc.transient or attempt == 2:
                    raise
                self.cancel.wait(0.25 * 2**attempt)
        raise AssertionError("unreachable")

    def batch(self, number: int) -> list[dict]:
        """Include negotiation and retries in preparation, excluding publication."""
        self._first_put = None
        self._lock_seconds = 0.0
        start = time.monotonic()
        try:
            return self._batch(number)
        finally:
            self.metrics.prepare_seconds += (
                time.monotonic() - start - self._lock_seconds
            )
            if self._first_put is not None:
                self.metrics.put_window_seconds += self._last_put - self._first_put

    def _batch(self, number: int) -> list[dict]:
        """Check first-adoption conditions before starting any weight transfers."""
        rows = [r for r in self.plan["files"] if r["batch"] == number]
        guarded = {
            row["path"]: self._git_action(row, "update")
            for row in rows
            if row.get("require_match")
        }
        unique: dict[str, dict] = {}
        aliases = []
        for row in rows:
            if row["storage"] == "lfs" and row["source"]["sha256"]:
                key = row["source"]["sha256"]
                if key in self.ready or key in unique:
                    aliases.append(row)
                else:
                    unique[key] = row
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self._prepare, row, File(**row["source"])): key
                for key, row in unique.items()
            }
            try:
                for future in as_completed(futures):
                    future.result()
                    self.ready.add(futures[future])
            except BaseException:
                self.cancel.set()
                for task in futures:
                    task.cancel()
                raise
        # A planned duplicate cannot be counted as a hit if its first upload failed.
        for row in aliases:
            self.metrics.reused_bytes += row["source"]["size"]
            self.realized[row["path"]] = "REUSE"
        actions = []
        for row in rows:
            action = row["publish"].lower()
            if row["path"] in guarded:
                actions.append(guarded[row["path"]])
            elif not row["source"]["sha256"]:
                actions.append(self._git_action(row, action))
            elif row["storage"] == "git":
                data = self._prepare(row, File(**row["source"]))
                assert data is not None
                actions.append(inline(row["path"], data, action))
            else:
                actions.append(pointer(row["path"], File(**row["source"]), action))
        return actions
