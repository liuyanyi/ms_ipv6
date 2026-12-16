"""Exercise streaming backpressure and shared retry budgets without external requests."""

import hashlib

import httpx
import pytest

from ms_io.sync.http import CHUNK
from ms_io.sync.snapshot import plan_from_sites
from ms_io.sync.transfer import Transfer

from .hub import SOURCE_SHA

BLOCK = b"x" * CHUNK


class StreamPeer(httpx.BaseTransport):
    """Generate a virtual file on demand. Consume each PUT before requesting more input."""

    def __init__(self, hub, blocks, interrupt=True):
        self.hub = hub
        self.blocks = blocks
        self.interrupt = interrupt
        self.sent = []
        self.reads = []
        self.sha = hashlib.sha256()
        for _ in range(blocks):
            self.sha.update(BLOCK)

    def handle_request(self, request):
        """Intercept the virtual file only. Forward small metadata to the test hub."""
        if "/tree/" in request.url.path:
            size = CHUNK * self.blocks
            return httpx.Response(
                200,
                json=[
                    {
                        "path": "virtual.bin",
                        "type": "file",
                        "size": size,
                        "lfs": {"oid": self.sha.hexdigest(), "size": size},
                    }
                ],
            )
        if "/resolve/" in request.url.path:
            assert SOURCE_SHA in request.url.path
            self.reads.append(0)

            def generate():
                for _ in range(self.blocks):
                    assert self.reads[-1] == self.sent[-1], (
                        "source read ahead of blocked upload"
                    )
                    self.reads[-1] += 1
                    yield BLOCK

            return httpx.Response(200, content=generate())
        if request.method == "PUT":
            assert request.headers["content-length"] == str(CHUNK * self.blocks)
            self.sent.append(0)
            observed = hashlib.sha256()
            for block in request.stream:
                self.sent[-1] += 1
                assert len(block) == CHUNK
                observed.update(block)
                if self.interrupt and len(self.sent) == 1 and self.sent[-1] == 2:
                    raise httpx.WriteError("interrupted mid-PUT")
            assert observed.digest() == self.sha.digest()
            return httpx.Response(200)
        request.read()
        return self.hub(request)


def test_put_backpressure_mid_object_restart_and_no_spool(peer, tmp_path, monkeypatch):
    hub, _ = peer
    hub.hf[SOURCE_SHA] = {"virtual.bin": b""}
    monkeypatch.chdir(tmp_path)
    transport = StreamPeer(hub, blocks=16)
    with httpx.Client(transport=transport) as client:
        hf, ms = hub.connect(client)
        plan = plan_from_sites(hf, ms)
        transfer = Transfer(hf, ms, plan, 1, lambda: None)
        actions = transfer.batch(1)
    assert actions[0]["sha256"] == transport.sha.hexdigest()
    assert transport.sent == transport.reads == [2, 16]
    assert transfer.metrics.uploaded_bytes == 16 * CHUNK
    assert transfer.metrics.retry_put_bytes == 16 * CHUNK
    assert transfer.metrics.transfer_reserved_bytes == 32 * CHUNK
    assert transfer.metrics.peak_puts == 1
    assert 0 < transfer.metrics.put_window_seconds <= transfer.metrics.prepare_seconds
    assert not list(tmp_path.iterdir())


def test_retry_must_fit_remaining_transfer_budget_before_reopening(peer):
    hub, _ = peer
    hub.hf[SOURCE_SHA] = {"virtual.bin": b""}
    transport = StreamPeer(hub, blocks=4)
    with httpx.Client(transport=transport) as client:
        hf, ms = hub.connect(client)
        plan = plan_from_sites(hf, ms)
        transfer = Transfer(hf, ms, plan, 1, lambda: None, transfer_budget=7 * CHUNK)
        with pytest.raises(ValueError, match="传输预算"):
            transfer.batch(1)
    assert transport.sent == transport.reads == [2]
    assert transfer.metrics.transfer_reserved_bytes == 4 * CHUNK
    assert transfer.metrics.read_bytes == 2 * CHUNK
    assert transfer.metrics.retry_read_bytes == 0
    assert not hub.commits


def test_parallel_workers_share_one_budget_across_unique_objects(peer):
    hub, client = peer
    hub.hf[SOURCE_SHA] = {f"{i}.bin": bytes([i]) * 4 for i in range(4)}
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    transfer = Transfer(hf, ms, plan, 4, lambda: None, transfer_budget=8)
    with pytest.raises(ValueError, match="传输预算"):
        transfer.batch(1)
    assert transfer.metrics.transfer_reserved_bytes == 8
    assert transfer.metrics.read_bytes <= 8
    assert len(hub.blobs) <= 2
    assert not hub.commits
