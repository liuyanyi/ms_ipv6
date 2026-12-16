"""CLI review, recovery, status and interrupted-run reports."""

import json
import sys

import httpx
import pytest

from ms_io.cli import main
from ms_io.plans import read_plan
from ms_io.sync.model import LOCK
from ms_io.sync.snapshot import plan_from_sites

from .hub import SOURCE, TARGET


def test_cli_json_round_trip_and_failure_codes(peer, tmp_path, monkeypatch, capsys):
    hub, client = peer
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client_factory(transport=httpx.MockTransport(hub))
    )

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["ms-io", *args])
        main()
        return capsys.readouterr().out

    path = str(tmp_path / "sync.json")
    invoke("plan", "sync", SOURCE, TARGET, "-o", path)
    assert read_plan(path)["kind"] == "sync"
    hub.requests.clear()
    assert "UNKNOWN" in invoke("show", path) and not hub.requests
    assert json.loads(invoke("status", path))["missing"]
    with pytest.raises(SystemExit, match="2"):
        invoke("verify", path)
    capsys.readouterr()
    with pytest.raises(SystemExit, match="1"):
        invoke("apply", path, "--local-dir", "downloads")
    capsys.readouterr()
    with pytest.raises(SystemExit, match="2"):
        invoke("apply", path, "--single-writer", "--transfer-budget", "-1")
    capsys.readouterr()
    assert not hub.commits
    with pytest.raises(SystemExit, match="1"):
        invoke("apply", path, "--single-writer", "--transfer-budget", "8")
    failed = capsys.readouterr()
    partial = json.loads(
        next(line for line in failed.err.splitlines() if line.startswith("{"))
    )
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 3
    assert partial["uploaded_bytes"] == 3 and partial["inline_bytes"] == 0
    assert "secret" not in failed.err and len(hub.commits) == 1
    owner = json.loads(invoke("status", path))["lock"]["run_id"]
    result = json.loads(
        invoke(
            "apply",
            path,
            "--single-writer",
            "--take-over",
            owner,
            "--transfer-budget",
            "6",
        )
    )
    assert result["verified"] and result["transfer_reserved_bytes"] == 6
    assert result["read_bytes"] == result["inline_bytes"] == 6
    assert result["uploaded_bytes"] == 0 and result["reused_bytes"] == 6
    assert json.loads(invoke("verify", path, "--rehash"))["verified"]


client_factory = httpx.Client


def test_cli_keyboard_interrupt_reports_unconfirmed_bytes(
    peer, tmp_path, monkeypatch, capsys
):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    path = tmp_path / "interrupted.json"
    path.write_text(json.dumps(plan), encoding="utf-8")

    def stop(request):
        if request.method == "PUT":
            raise KeyboardInterrupt

    hub.fail = stop
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client_factory(transport=httpx.MockTransport(hub))
    )
    monkeypatch.setattr(sys, "argv", ["ms-io", "apply", str(path), "--single-writer"])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 130
    output = capsys.readouterr()
    partial = json.loads(
        next(line for line in output.err.splitlines() if line.startswith("{"))
    )
    assert partial["plan_id"] == plan["plan_id"] and partial["incomplete"]
    assert partial["uploaded_bytes"] == partial["reused_bytes"] == 0
    assert partial["transfer_reserved_bytes"] == 3
    assert set(hub.files()) == {LOCK}
