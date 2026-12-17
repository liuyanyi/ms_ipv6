"""Bounded pull-based transfers, without a file cache or write retries for commits."""

import hashlib
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from threading import Event, Lock

from .actions import inline, pointer
from .hf import HuggingFace
from .http import RemoteError, checked
from .model import File, hex_id
from .ms import ModelScope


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
    prepare_seconds: float = 0
    put_window_seconds: float = 0
    peak_puts: int = 0
    commit_bytes: int = 0
    commit_seconds: float = 0
    commit_wait_seconds: float = 0
    commit_polls: int = 0

    def report(self) -> dict:
        """Produce a portable report, without provider responses."""
        return asdict(self)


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
        self.transfer_budget = transfer_budget
        self.metrics = Metrics()
        self.cancel = Event()
        self.mutex = Lock()
        self.ready: set[str] = set()
        self.realized: dict[str, str] = {}
        self.lf_digests: dict[str, dict] = {}
        self._active_puts = 0
        self._first_put: float | None = None
        self._last_put = 0.0

    def _reserve(self, size: int) -> None:
        """Reserve a whole source read before opening it, including every retry."""
        with self.mutex:
            total = self.metrics.transfer_reserved_bytes + size
            if self.transfer_budget is not None and total > self.transfer_budget:
                raise ValueError(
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

    def _body(
        self, path: str, f: File, retry: bool, put: bool
    ) -> Generator[bytes, None, None]:
        for block in checked(self.hf.read(self.commit, path, f.size), f):
            if self.cancel.is_set():
                raise ValueError("传输已取消")
            n = len(block)
            with self.mutex:
                m = self.metrics
                if retry:
                    m.retry_read_bytes += n
                    if put:
                        m.retry_put_bytes += n
                else:
                    m.read_bytes += n
                    if put:
                        m.put_bytes += n
                    limits = self.plan["summary"]
                    if (
                        m.read_bytes > limits["read_upper_bytes"]
                        or m.put_bytes > limits["upload_upper_bytes"]
                    ):
                        raise ValueError("传输超出计划上界")
            yield block

    def _prepare(self, row: dict) -> bytes | None:
        f = File(**row["source"])
        sha = hex_id(f.sha256)
        for attempt in range(3):
            if self.cancel.is_set():
                raise ValueError("传输已取消")
            try:
                if row["storage"] == "git":
                    self._reserve(f.size)
                    data = b"".join(self._body(row["path"], f, attempt > 0, False))
                    if b"\r\n" in data:
                        # Diagnostic only. Never send the converted bytes or use
                        # this digest as evidence of a successful verification.
                        normalized = data.replace(b"\r\n", b"\n")
                        self.lf_digests[row["path"]] = {
                            "size": len(normalized),
                            "sha256": hashlib.sha256(normalized).hexdigest(),
                        }
                    with self.mutex:
                        self.metrics.inline_bytes += len(data)
                        self.realized[row["path"]] = "INLINE"
                    return data
                self.guard()
                with self.mutex:
                    self.metrics.blob_requests += 1
                url = self.ms.negotiate(sha, f.size)
                if url is None:
                    with self.mutex:
                        self.metrics.reused_bytes += f.size
                        self.realized[row["path"]] = "REUSE"
                    return None
                if row["transfer"] == "REUSE":
                    raise ValueError("未确认可复用对象，额外传输需要重新审阅")
                self.guard()
                self._reserve(f.size)
                body = self._body(row["path"], f, attempt > 0, True)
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
        start = time.monotonic()
        try:
            return self._batch(number)
        finally:
            self.metrics.prepare_seconds += time.monotonic() - start
            if self._first_put is not None:
                self.metrics.put_window_seconds += self._last_put - self._first_put

    def _batch(self, number: int) -> list[dict]:
        """Negotiate once per unique object, then read inline bytes near commit time."""
        rows = [r for r in self.plan["files"] if r["batch"] == number]
        unique: dict[str, dict] = {}
        aliases = []
        for row in rows:
            if row["storage"] == "lfs":
                key = row["source"]["sha256"]
                if key in self.ready or key in unique:
                    aliases.append(row)
                else:
                    unique[key] = row
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self._prepare, row): key for key, row in unique.items()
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
            if row["storage"] == "git":
                data = self._prepare(row)
                assert data is not None
                actions.append(inline(row["path"], data, action))
            else:
                actions.append(pointer(row["path"], File(**row["source"]), action))
        return actions
