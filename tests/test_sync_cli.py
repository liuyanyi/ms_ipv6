"""CLI review, recovery, status and interrupted-run reports."""

import json
import sys

import httpx
import pytest

from ms_io.cli import _sync_filename, create_parser, main
from ms_io.plans import read_plan
from ms_io.sync.model import LOCK
from ms_io.sync.snapshot import plan_from_sites

from .hub import SOURCE, SOURCE_SHA, TARGET

client_factory = httpx.Client


@pytest.fixture
def cli(peer, monkeypatch, capsys):
    """Route every CLI invocation through a fresh connection to the same peer."""
    hub, _ = peer
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client_factory(transport=httpx.MockTransport(hub))
    )

    def invoke(*args, exit_code=0):
        monkeypatch.setattr(sys, "argv", ["ms-io", *args])
        if exit_code:
            with pytest.raises(SystemExit) as stopped:
                main()
            assert stopped.value.code == exit_code
        else:
            main()
        return capsys.readouterr().out

    return invoke


def test_cli_private_creation_uses_only_reviewed_source_license(peer, tmp_path, cli):
    hub, _ = peer
    hub.exists = False
    hub.hf_metadata = {
        "cardData": {"license": "apache-2.0"},
        "tags": ["license:apache-2.0"],
    }
    path = str(tmp_path / "create.json")
    result = cli(
        "sync",
        "plan",
        SOURCE,
        TARGET,
        "--revision",
        SOURCE_SHA,
        "--create-private",
        "--allow-pattern",
        "LICENSE",
        "-o",
        path,
    )
    plan = read_plan(path)
    assert "Apache-2.0" in result and plan["policy"]["license"] == "Apache-2.0"
    assert not hub.exists and all(r.method == "GET" for r in hub.requests)
    assert [r.url.path for r in hub.requests if r.url.host == "hf.test"] == [
        f"/api/models/test/model/revision/{SOURCE_SHA}",
        f"/api/models/test/model/tree/{SOURCE_SHA}",
    ]
    hub.requests.clear()
    hub.hf_metadata = {"cardData": {"license": "mit"}}
    assert "Apache-2.0" in cli("show", path) and not hub.requests
    result = json.loads(cli("sync", path))
    assert result["verified"] and hub.exists
    (create,) = [r for r in hub.requests if r.url.path == "/api/v1/models"]
    assert json.loads(create.content)["License"] == "Apache-2.0"
    assert not any(r.url.path.startswith("/api/models/") for r in hub.requests)


def test_sync_default_output_separates_plans_and_reports_filename(
    peer, tmp_path, cli, monkeypatch
):
    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    output = cli("sync", "plan", SOURCE, TARGET)
    (path,) = tmp_path.glob("sync__*.json")
    plan = read_plan(str(path))
    assert (
        path.name == f"sync__test__model__to__test__copy__{plan['plan_id'][:12]}.json"
    )
    assert path.name in output
    assert plan["plan_id"] in cli("show", path.name)
    cli("sync", "plan", SOURCE, TARGET, "--allow-pattern", "LICENSE")
    assert len(list(tmp_path.glob("sync__*.json"))) == 2
    assert read_plan(str(path)) == plan
    assert all(req.method == "GET" for req in hub.requests)
    # A long repository name must still produce a single usable component.
    plan["source"]["uri"] = "hf://owner/" + "模" * 90
    assert _sync_filename(plan) == f"sync__{plan['plan_id']}.json"


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("0", 0),
        ("4097", 4097),
        ("2K", 2048),
        ("0.1k", 102),
        ("128M", 128 * 1024**2),
        ("0.5m", 512 * 1024),
        ("1.5G", 1536 * 1024**2),
        ("1.999999999999999999g", 2 * 1024**3 - 1),
    ],
)
def test_budget_parses_exact_binary_units(text, size):
    args = create_parser().parse_args(["sync", "plan.json", "--transfer-budget", text])
    assert args.transfer_budget == size


@pytest.mark.parametrize("text", ["-1K", "K", "1.5", "1e3", "1..5M", "4T", "NaN"])
def test_invalid_transfer_budget_stops_before_network(peer, cli, text):
    hub, _ = peer
    cli("sync", "plan.json", f"--transfer-budget={text}", exit_code=2)
    assert not hub.requests


def test_budget_applies_to_the_whole_file_before_source_read(
    peer, cli, tmp_path, capsys
):
    hub, _ = peer
    hub.hf[hub.ref] = {"config.json": b"x" * 1025}
    path = str(tmp_path / "budget.json")
    cli("sync", "plan", SOURCE, TARGET, "-o", path)
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, "--transfer-budget", "1K")
    assert "1024" in capsys.readouterr().err
    assert not hub.commits and not any(
        "/resolve/" in req.url.path for req in hub.requests
    )
    report = json.loads(cli("sync", path, "--transfer-budget", "1.5K"))
    assert report["verified"] and report["transfer_reserved_bytes"] == 1025


def test_cli_json_round_trip_and_failure_codes(peer, tmp_path, cli, capsys):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, TARGET, "-o", path)
    plan = read_plan(path)
    assert plan["kind"] == "sync" and plan["schema_version"] == 2
    assert not any(
        "/resolve/" in r.url.path or r.url.path.endswith("/repo") for r in hub.requests
    )
    hub.requests.clear()
    assert "UNKNOWN" in cli("show", path) and not hub.requests
    initial = json.loads(cli("sync", "status", path, exit_code=2))
    assert initial["missing"] and not initial["verified"]
    assert all(
        req.method == "GET" and req.url.host == "ms.test" for req in hub.requests
    )
    with pytest.raises(SystemExit, match="2"):
        cli("sync", path, "--local-dir", "downloads")
    capsys.readouterr()
    with pytest.raises(SystemExit, match="2"):
        cli("sync", path, "--transfer-budget", "-1")
    capsys.readouterr()
    assert not hub.commits
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, "--transfer-budget", "8")
    failed = capsys.readouterr()
    partial = json.loads(
        next(line for line in failed.err.splitlines() if line.startswith("{"))
    )
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 3
    assert partial["uploaded_bytes"] == 3 and partial["inline_bytes"] == 0
    assert "secret" not in failed.err and len(hub.commits) == 1
    owner = json.loads(cli("sync", "status", path, exit_code=2))["lock"]["run_id"]
    result = json.loads(
        cli(
            "sync",
            path,
            "--resume",
            "--run-id",
            owner,
            "--transfer-budget",
            "1K",
        )
    )
    assert result["verified"] and result["transfer_reserved_bytes"] == 6
    assert result["read_bytes"] == result["inline_bytes"] == 6
    assert result["uploaded_bytes"] == 0 and result["reused_bytes"] == 6
    hub.requests.clear()
    verified = json.loads(cli("sync", "status", path))
    assert verified["verified"]
    assert verified["evidence"] == {
        "LICENSE": "ms",
        "empty.txt": "ms",
        "a.bin": "ms",
        "same.bin": "ms",
    }
    assert verified["baseline_recorded"] and not verified["lock"]
    assert all(
        req.url.params.get("FilePath", ".sync/").startswith(".sync/")
        for req in hub.requests
    )
    assert all(
        req.method == "GET" and req.url.host == "ms.test" for req in hub.requests
    )


def test_status_checks_file_contents_without_model_reads(peer, tmp_path, cli):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, TARGET, "-o", path)
    cli("sync", path)
    hub.requests.clear()
    hub.no_digest = {"LICENSE"}
    metadata = json.loads(cli("sync", "status", path, exit_code=2))
    assert metadata["unverifiable"] == ["LICENSE"]
    hub.no_digest.add("a.bin")
    missing = json.loads(cli("sync", "status", path, exit_code=2))
    assert missing["unverifiable"] == ["LICENSE", "a.bin"]
    assert missing["matched"] == 2 and missing["evidence"]["a.bin"] == "unknown"
    assert all(
        req.method == "GET" and req.url.host == "ms.test" for req in hub.requests
    )
    assert all(
        req.url.params.get("FilePath", ".sync/").startswith(".sync/")
        for req in hub.requests
    )

    hub.no_digest.clear()
    hub.update({"a.bin": b"def", "LICENSE": None, "other": b"extra"})
    changed = json.loads(cli("sync", "status", path, exit_code=2))
    assert changed["missing"] == ["LICENSE"] and changed["extra"] == ["other"]
    assert [m["path"] for m in changed["mismatch"]] == ["a.bin"]
    assert not changed["baseline_recorded"] and not changed["verified"]


def test_cli_abort_unlocks_for_new_plan_and_rejects_stale_recovery(
    peer, tmp_path, cli, capsys
):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, TARGET, "-o", path)
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, "--transfer-budget", "0")
    capsys.readouterr()
    original = json.loads(cli("sync", "status", path, exit_code=2))["lock"]
    assert original["matches_plan"]
    hub.requests.clear()
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path)
    err = capsys.readouterr().err
    assert "sync status" in err and "--resume" in err and "--abort" in err
    assert "incomplete" not in err
    original_plan = read_plan(path)
    with pytest.raises(SystemExit, match="1"):
        cli("sync", "plan", SOURCE, TARGET, "--allow-pattern", "LICENSE", "-o", path)
    assert "锁" in capsys.readouterr().err and read_plan(path) == original_plan
    assert all(req.method == "GET" for req in hub.requests)

    # A second interruption after recovery leaves a new owner for the same plan.
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, "--resume", "--transfer-budget", "0")
    capsys.readouterr()
    current = json.loads(cli("sync", "status", path, exit_code=2))["lock"]
    assert current["run_id"] != original["run_id"]
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, "--abort", "--run-id", original["run_id"])
    assert "RUN_ID" in capsys.readouterr().err
    assert len(hub.commits) == 2

    hub.requests.clear()
    result = json.loads(cli("sync", path, "--abort"))
    assert result["aborted"] and result["released"] == current["run_id"]
    assert not hub.files()
    assert all(req.url.host == "ms.test" for req in hub.requests)
    assert [(a["action"], a["path"]) for a in hub.commits[-1]["actions"]] == [
        ("delete", LOCK)
    ]
    for options in ([], ["--resume"], ["--abort"]):
        with pytest.raises(SystemExit, match="1"):
            cli("sync", path, *options)
        capsys.readouterr()
    assert len(hub.commits) == 3
    cli("sync", "plan", SOURCE, TARGET, "--allow-pattern", "LICENSE", "-o", path)
    assert json.loads(cli("sync", path))["verified"]
    assert LOCK not in hub.files()


def test_cli_rejects_mixed_modes_and_wrong_plan_types_before_io(
    peer, tmp_path, cli, capsys
):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, TARGET, "-o", path)
    legacy = tmp_path / "old.json"
    legacy.write_text('{"version":1,"files":[]}', encoding="utf8")
    folder = tmp_path / "downloads"
    hub.requests.clear()
    for args in (
        ("apply", path),
        ("plan", "sync", SOURCE, TARGET, "-o", path),
        ("test", str(legacy)),
        ("status", path),
        ("verify", path),
        ("sync", "verify", path),
        ("sync", "status", path, "--abort"),
        ("sync", "status", path, "--resume"),
        ("sync", "status", path, "--hash-budget", "0"),
        ("sync", "status", path, "--rehash"),
        ("sync", "plan", SOURCE, TARGET, "-o", path, "--hash-budget", "10"),
        ("sync", "plan", SOURCE, TARGET, "--allow-lfs-attributes"),
        ("sync", path, "--hash-budget", "0"),
        ("sync", path, "--rehash"),
        ("download", "test", str(legacy), "--local-dir", str(folder)),
        ("sync", path, "--single-writer"),
        ("sync", path, "--resume", "--abort"),
        ("sync", path, "--ab"),
        ("sync", path, "--run-id", "a" * 32),
        ("sync", path, "--abort", "--transfer-budget", "0"),
        ("sync", "plan", SOURCE, TARGET, "-o", path, "--resume"),
        ("download", str(legacy), "--local-dir", str(folder), "--resume"),
        ("download", str(legacy)),
    ):
        with pytest.raises(SystemExit, match="2"):
            cli(*args)
        capsys.readouterr()
    with pytest.raises(SystemExit, match="1"):
        cli("download", path, "--local-dir", str(folder))
    with pytest.raises(SystemExit, match="1"):
        cli("sync", str(legacy))
    assert not folder.exists() and not hub.requests


def test_cli_interrupted_small_read_restarts_without_resume(
    peer, tmp_path, cli, capsys
):
    hub, _ = peer
    path = str(tmp_path / "small.json")
    cli("sync", "plan", SOURCE, TARGET, "--allow-pattern", "LICENSE", "-o", path)

    def stop(request):
        if "/resolve/" in request.url.path:
            raise KeyboardInterrupt

    hub.fail = stop
    with pytest.raises(SystemExit) as stopped:
        cli("sync", path)
    assert stopped.value.code == 130
    partial = json.loads(
        next(s for s in capsys.readouterr().err.splitlines() if s.startswith("{"))
    )
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 6
    assert partial["commit_count"] == 0 and not hub.commits
    hub.fail = None
    status = json.loads(cli("sync", "status", path, exit_code=2))
    assert status["lock"] is None and not status["target_moved"]
    result = json.loads(cli("sync", path))
    assert result["verified"] and result["commit_count"] == 2


def test_cli_keyboard_interrupt_reports_unconfirmed_bytes(peer, tmp_path, cli, capsys):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    path = tmp_path / "interrupted.json"
    path.write_text(json.dumps(plan), encoding="utf-8")

    def stop(request):
        if request.method == "PUT":
            raise KeyboardInterrupt

    hub.fail = stop
    with pytest.raises(SystemExit) as stopped:
        cli("sync", str(path))
    assert stopped.value.code == 130
    output = capsys.readouterr()
    partial = json.loads(
        next(line for line in output.err.splitlines() if line.startswith("{"))
    )
    assert partial["plan_id"] == plan["plan_id"] and partial["incomplete"]
    assert partial["uploaded_bytes"] == partial["reused_bytes"] == 0
    assert partial["transfer_reserved_bytes"] == 3
    assert set(hub.files()) == {LOCK}
    hub.fail = None
    result = json.loads(cli("sync", str(path), "--resume", "--workers", "2"))
    assert result["verified"] and result["baseline_recorded"] and not result["lock"]
