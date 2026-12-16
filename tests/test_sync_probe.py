"""S0 protocol probes across sessions, repositories and processes."""

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from ms_io.plans import read_plan
from ms_io.sync.probe import SIZE, resume, stage


def test_probes_new_client_delay_expiry_and_readback(peer, tmp_path, monkeypatch):
    hub, client = peer
    _, ms = hub.connect(client)
    folder = tmp_path / "experiment"
    hub.visibility = 5
    with pytest.raises(ValueError, match="非私有"):
        stage(ms, folder)
    hub.visibility = 1
    receipts = stage(ms, folder)
    assert len(hub.blobs) == 3 and not hub.commits
    with httpx.Client(transport=httpx.MockTransport(hub)) as new_client:
        _, fresh = hub.connect(new_client)
        with pytest.raises(ValueError, match="等待"):
            resume(fresh, folder, "1h")
        report = resume(fresh, folder, "now")
        assert report["verified"] and report["retransmitted_bytes"] == 0
        assert resume(fresh, folder, "now")["negotiation"] == "already_published"
        monkeypatch.setattr(
            "ms_io.sync.probe.time.time", lambda: receipts[-1]["uploaded_at"] + 86401
        )
        hub.blobs.clear()
        delayed = resume(fresh, folder, "24h")
        assert delayed["retransmitted_bytes"] == SIZE and delayed["verified"]
    for path in folder.iterdir():
        data = path.read_text()
        assert "secret" not in data and "test/copy" not in data


def test_single_probe_stage_and_lost_commit_reply(peer, tmp_path):
    hub, client = peer
    _, ms = hub.connect(client)
    folder = tmp_path / "one"
    staged = stage(ms, folder, delay="now")
    assert len(staged) == len(hub.blobs) == 1
    hub.lose = {"S0"}
    result = resume(ms, folder, "now")
    assert result["verified"] and result["negotiation"] == "hit"
    first = read_plan(str(folder / "now.result.attempt.json"))
    assert first["negotiation"] == "hit" and not first["verified"]
    assert resume(ms, folder, "now")["negotiation"] == "already_published"
    assert len(hub.commits) == 1
    assert read_plan(str(folder / "now.result.json")) == result


def test_probe_pending_commit_does_not_publish_twice(peer, tmp_path, monkeypatch):
    hub, client = peer
    _, ms = hub.connect(client)
    folder = tmp_path / "pending"
    stage(ms, folder, delay="now")
    monkeypatch.setattr("ms_io.sync.probe.time.sleep", lambda _: None)
    posts = []

    def uncertain(req):
        if "/commit/" in req.url.path:
            posts.append(req)
            raise httpx.ReadTimeout("redacted")

    hub.fail = uncertain
    with pytest.raises(ValueError, match="结果不明"):
        resume(ms, folder, "now")
    with pytest.raises(ValueError, match="禁止重复提交"):
        resume(ms, folder, "now")
    assert len(posts) == 1 and not hub.commits


def test_cross_repo_probe_requires_completed_first_sample(peer, tmp_path):
    from ms_io.sync.ms import ModelScope

    from .hub import Hub

    hub, client = peer
    _, ms = hub.connect(client)
    remote = Hub()
    folder = tmp_path / "s0"
    stage(ms, folder)
    with httpx.Client(transport=httpx.MockTransport(remote)) as other:
        fresh = ModelScope(other, "ms://test/second")
        with pytest.raises(FileNotFoundError):
            resume(fresh, folder, "now", cross=True)
        assert not remote.commits
        resume(ms, folder, "now")
        remote.blobs = hub.blobs.copy()
        result = resume(fresh, folder, "now", cross=True)
        assert (
            result["verified"]
            and result["negotiation"] == "hit"
            and result["retransmitted_bytes"] == 0
        )


def test_fresh_s0_process_reads_only_receipts_and_fake_remote(peer, tmp_path):
    """Launch two CLI processes. Only the mock server persists blob bytes across them."""
    driver = """
import httpx, sys
from pathlib import Path
from unittest.mock import patch
from tests.hub import Hub
from ms_io.sync.probe import main
server=Path(sys.argv.pop(1))
hub=Hub()
hub.blobs={p.name:p.read_bytes() for p in server.iterdir()}
client=httpx.Client(transport=httpx.MockTransport(hub))
with patch('httpx.Client',return_value=client):
    main()
if sys.argv[1]=='stage':
    assert not hub.commits
    for key,data in hub.blobs.items():
        (server/key).write_bytes(data)
else:
    assert not any(r.method=='PUT' for r in hub.requests)
    assert len(hub.commits)==1
"""
    remote = tmp_path / "fake-service"
    remote.mkdir()
    local = tmp_path / "receipts"

    def invoke(mode, *args):
        cmd = [
            sys.executable,
            "-c",
            driver,
            str(remote),
            mode,
            "ms://test/copy",
            "--directory",
            str(local),
            "--confirm-private-test",
            *args,
        ]
        result = subprocess.run(
            cmd, capture_output=True, timeout=45, cwd=Path(__file__).parents[1]
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    staged = invoke("stage")
    assert len(staged) == 3 and len(list(remote.iterdir())) == 3
    result = invoke("resume", "--delay", "now")
    assert (
        result["verified"]
        and result["negotiation"] == "hit"
        and result["retransmitted_bytes"] == 0
    )
    events = (local / "protocol.jsonl").read_text()
    assert len(events.splitlines()) == 2 and "href" in events
    assert all(
        s not in events for s in ("secret", "test/copy", "upload.test", "Bearer")
    )
