"""CLI review, recovery, status and interrupted-run reports."""

import json

import pytest

from ms_io.cli import _sync_filename, create_parser
from ms_io.plans import read_plan
from ms_io.sync.model import LOCK, STATE
from ms_io.sync.snapshot import plan_from_sites

from .hub import SOURCE, SOURCE_SHA, TARGET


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
        "--revision",
        SOURCE_SHA,
        "--allow-pattern",
        "LICENSE",
        "-o",
        path,
    )
    plan = read_plan(path)
    assert "Apache-2.0" in result and plan["license"] == "Apache-2.0"
    assert not hub.exists and all(
        r.method == "GET" and r.url.host == "hf.test" for r in hub.requests
    )
    assert [r.url.path for r in hub.requests if r.url.host == "hf.test"] == [
        f"/api/models/test/model/revision/{SOURCE_SHA}",
        f"/api/models/test/model/tree/{SOURCE_SHA}",
    ]
    hub.requests.clear()
    hub.hf_metadata = {"cardData": {"license": "mit"}}
    assert "Apache-2.0" in cli("show", path) and not hub.requests
    result = json.loads(cli("sync", path, TARGET, "--create-private"))
    assert result["verified"] and hub.exists
    (create,) = [r for r in hub.requests if r.url.path == "/api/v1/models"]
    assert json.loads(create.content)["License"] == "Apache-2.0"
    assert not any(r.url.path.startswith("/api/models/") for r in hub.requests)


@pytest.mark.parametrize(("visibility", "label"), [(3, "internal"), (5, "public")])
def test_create_private_refuses_non_private_before_listing_or_writing(
    peer, tmp_path, cli, capsys, visibility, label
):
    hub, _ = peer
    path = str(tmp_path / "source.json")
    cli("sync", "plan", SOURCE, "--allow-pattern", "LICENSE", "-o", path)
    hub.visibility = visibility
    hub.requests.clear()
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--create-private", "--license", "MIT")
    err = capsys.readouterr().err
    assert label in err and "--create-private" in err
    assert not hub.commits and not hub.blobs
    assert all(
        r.url.host == "ms.test" and r.method == "GET" and "/repo/" not in r.url.path
        for r in hub.requests
    )
    # The guard applies even on the read-only replay of a completed plan.
    assert json.loads(cli("sync", path, TARGET))["completed"] is True
    cli("sync", path, TARGET, "--create-private", exit_code=1)
    hub.visibility = 1
    cli("sync", path, TARGET, "--create-private", exit_code=1)  # visibility changed


def test_create_private_accepts_existing_private_without_license(peer, tmp_path, cli):
    hub, _ = peer
    path = str(tmp_path / "source.json")
    cli("sync", "plan", SOURCE, "--allow-pattern", "LICENSE", "-o", path)
    report = json.loads(cli("sync", path, TARGET, "--create-private"))
    assert report["completed"] is True
    assert not any(r.url.path == "/api/v1/models" for r in hub.requests)
    assert json.loads(cli("sync", "status", path, TARGET))["completed"] is True


def test_completed_requires_verification_success_record_and_no_lock(
    peer, tmp_path, cli
):
    hub, _ = peer
    path = str(tmp_path / "lfs.json")
    hub.update({"a.bin": hub.hf[hub.ref]["a.bin"]})
    cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--allow-pattern",
        "a.bin",
        "-o",
        path,
    )
    unrecorded = json.loads(cli("sync", "status", path, TARGET))
    assert unrecorded["verified"] and unrecorded["lock"] is None
    assert not unrecorded["baseline_recorded"] and unrecorded["completed"] is False
    assert json.loads(cli("sync", path, TARGET))["completed"] is True
    hub.no_digest = {"a.bin"}
    unknown = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert unknown["baseline_recorded"] and not unknown["verified"]
    assert unknown["completed"] is False
    hub.no_digest.clear()
    assert json.loads(cli("sync", "status", path, TARGET))["completed"] is True


def test_source_plan_never_initializes_ms_or_requires_its_configuration(
    peer, tmp_path, cli, monkeypatch
):
    hub, _ = peer
    path = str(tmp_path / "source.json")
    hub.unauthorized = True
    with monkeypatch.context() as environment:
        environment.delenv("MODELSCOPE_API_TOKEN")
        environment.setenv("MODELSCOPE_ENDPOINT", "invalid")
        environment.setenv("MODELSCOPE_LFS_ENDPOINT", "invalid")
        cli(
            "sync",
            "plan",
            SOURCE,
            "--revision",
            "feature",
            "--ignore-pattern",
            "*.txt",
            "-o",
            path,
        )
    source = read_plan(path)
    assert source["schema_version"] == 3 and source["source"]["commit"] == SOURCE_SHA
    assert (
        "target" not in source and "policy" not in source and source["license"] is None
    )
    assert all("target" not in row and "publish" not in row for row in source["files"])
    assert (
        source["summary"]["files"] == 3 and source["summary"]["read_upper_bytes"] == 9
    )
    assert [r.url.host for r in hub.requests] == ["hf.test", "hf.test"]
    assert all(
        r.method == "GET" and r.url.path.startswith("/api/models/")
        for r in hub.requests
    )
    hub.requests.clear()
    cli("sync", path, TARGET, "--create-private", exit_code=1)
    assert len(hub.requests) == 1 and hub.requests[0].method == "GET"
    assert hub.requests[0].url.host == "ms.test" and not hub.commits
    assert read_plan(path) == source


def test_missing_repo_requires_explicit_creation_then_license_only_at_execution(
    peer, tmp_path, cli, capsys, monkeypatch
):
    hub, _ = peer
    hub.exists = False
    hub.hf_metadata = {"cardData": {"license": ["mit", "apache-2.0"]}}
    path = str(tmp_path / "portable.json")
    cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--allow-pattern",
        "LICENSE",
        "-o",
        path,
    )
    saved = read_plan(path)
    hub.requests.clear()
    with monkeypatch.context() as environment:
        environment.setenv("HF_ENDPOINT", "invalid")
        environment.delenv("HF_TOKEN")
        pending = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert pending["commit"] is None and pending["missing"] == ["LICENSE"]
    for flags, flag in (([], "--create-private"), (["--create-private"], "--license")):
        with pytest.raises(SystemExit, match="1"):
            cli("sync", path, TARGET, *flags)
        assert flag in capsys.readouterr().err
    cli(
        "sync",
        path,
        TARGET,
        "--create-private",
        "--license",
        "Apache-2.0",
        "--target-revision",
        "other",
        exit_code=1,
    )
    assert not hub.exists and all(
        r.method == "GET" and r.url.host == "ms.test" for r in hub.requests
    )
    result = json.loads(
        cli("sync", path, TARGET, "--create-private", "--license", "Apache-2.0")
    )
    assert result["verified"] and result["plan_id"] == saved["plan_id"]
    assert read_plan(path) == saved
    assert json.loads(hub.files()[STATE])["binding"]["target"]["commit"] is None
    hub.requests.clear()
    assert json.loads(cli("sync", "status", path, TARGET))["baseline_recorded"]
    assert json.loads(cli("sync", path, TARGET))["commit_count"] == 0
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)


def test_cli_selects_ms_at_run_and_never_refreshes_hf_metadata(peer, tmp_path, cli):
    hub, _ = peer
    path = str(tmp_path / "pin.json")
    cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--allow-pattern",
        "LICENSE",
        "-o",
        path,
    )
    saved = read_plan(path)
    hub.ref = "b" * 40
    hub.hf[hub.ref] = {"LICENSE": b"different revision"}
    hub.requests.clear()
    hub.update({"LICENSE": b"local edit"})
    cli("sync", path, TARGET, "--target-revision", "v0", exit_code=1)
    cli("sync", path, TARGET, exit_code=1)
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    result = json.loads(
        cli(
            "sync",
            path,
            TARGET,
            "--target-revision",
            "master",
            "--overwrite-path",
            "LICENSE",
        )
    )
    assert (
        result["verified"] and hub.files()["LICENSE"] == hub.hf[SOURCE_SHA]["LICENSE"]
    )
    assert [r.url.path for r in hub.requests if r.url.host == "hf.test"] == [
        f"/test/model/resolve/{SOURCE_SHA}/LICENSE"
    ]
    assert read_plan(path) == saved
    assert json.loads(cli("sync", path, TARGET))["commit_count"] == 0


def test_cli_target_bound_legacy_plans_cannot_be_rebound(peer, tmp_path, cli):
    hub, client = peer
    path = tmp_path / "bound.json"
    plan = plan_from_sites(*hub.connect(client), allow=["LICENSE"])
    path.write_text(json.dumps(plan), encoding="utf8")
    hub.requests.clear()
    for flags in (
        [TARGET],
        ["--create-private"],
        ["--target-revision", "master"],
        ["--allow-batches"],
    ):
        cli("sync", str(path), *flags, exit_code=1)
    cli("sync", "status", str(path), TARGET, exit_code=1)
    assert not hub.requests
    assert json.loads(cli("sync", str(path)))["verified"]
    assert json.loads(cli("sync", "status", str(path)))["baseline_recorded"]


def test_sync_default_output_separates_plans_and_reports_filename(
    peer, tmp_path, cli, monkeypatch
):
    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    output = cli("sync", "plan", SOURCE)
    (path,) = tmp_path.glob("sync__*.json")
    plan = read_plan(str(path))
    assert plan["schema_version"] == 4 and plan["summary"]["branches"] == 1
    assert plan["branches"][0]["source_branch"] == "main"
    assert plan["branches"][0]["target_branch"] == "master"
    assert path.name == f"sync__test__model__{plan['plan_id'][:12]}.json"
    assert path.name in output
    assert plan["plan_id"] in cli("show", path.name)
    cli("sync", "plan", SOURCE, "--allow-pattern", "LICENSE")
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
    args = create_parser().parse_args(
        ["sync", "plan.json", TARGET, "--transfer-budget", text]
    )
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
    cli("sync", "plan", SOURCE, "-o", path)
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--transfer-budget", "1K")
    assert "1024" in capsys.readouterr().err
    assert not hub.commits and not any(
        "/resolve/" in req.url.path for req in hub.requests
    )
    report = json.loads(cli("sync", path, TARGET, "--transfer-budget", "1.5K"))
    assert report["verified"] and report["transfer_reserved_bytes"] == 1025


def test_cli_json_round_trip_and_failure_codes(peer, tmp_path, cli, capsys):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", path)
    plan = read_plan(path)
    assert plan["kind"] == "sync" and plan["schema_version"] == 3
    assert not any(
        "/resolve/" in r.url.path or r.url.path.endswith("/repo") for r in hub.requests
    )
    hub.requests.clear()
    assert "UNKNOWN" in cli("show", path) and not hub.requests
    initial = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert initial["missing"] and not initial["verified"]
    assert all(
        req.method == "GET" and req.url.host == "ms.test" for req in hub.requests
    )
    with pytest.raises(SystemExit, match="2"):
        cli("sync", path, TARGET, "--local-dir", "downloads")
    capsys.readouterr()
    with pytest.raises(SystemExit, match="2"):
        cli("sync", path, TARGET, "--transfer-budget", "-1")
    capsys.readouterr()
    assert not hub.commits
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--transfer-budget", "8")
    failed = capsys.readouterr()
    partial = json.loads(
        next(line for line in failed.err.splitlines() if line.startswith("{"))
    )
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 3
    assert partial["uploaded_bytes"] == 3 and partial["inline_bytes"] == 0
    assert "secret" not in failed.err and len(hub.commits) == 1
    owner = json.loads(cli("sync", "status", path, TARGET, exit_code=2))["lock"][
        "run_id"
    ]
    result = json.loads(
        cli(
            "sync",
            path,
            TARGET,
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
    verified = json.loads(cli("sync", "status", path, TARGET))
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
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", path)
    cli("sync", path, TARGET)
    hub.requests.clear()
    hub.no_digest = {"LICENSE"}
    metadata = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert metadata["unverifiable"] == ["LICENSE"]
    hub.no_digest.add("a.bin")
    missing = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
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
    changed = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert changed["missing"] == ["LICENSE"] and changed["extra"] == ["other"]
    assert [m["path"] for m in changed["mismatch"]] == ["a.bin"]
    assert not changed["baseline_recorded"] and not changed["verified"]


def test_cli_abort_unlocks_for_new_plan_and_rejects_stale_recovery(
    peer, tmp_path, cli, capsys
):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", path)
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--transfer-budget", "0")
    capsys.readouterr()
    original = json.loads(cli("sync", "status", path, TARGET, exit_code=2))["lock"]
    assert original["matches_plan"]
    hub.requests.clear()
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET)
    err = capsys.readouterr().err
    assert "sync status" in err and "--resume" in err and "--abort" in err
    assert "incomplete" not in err
    # Planning another source scope requires no access to the locked destination.
    second = str(tmp_path / "other.json")
    cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--allow-pattern",
        "LICENSE",
        "-o",
        second,
    )
    status = json.loads(cli("sync", "status", second, TARGET, exit_code=2))
    assert not status["lock"]["matches_plan"]
    for flag in ("--resume", "--abort"):
        cli("sync", second, TARGET, flag, "--run-id", original["run_id"], exit_code=1)
    assert all(req.method == "GET" for req in hub.requests)

    # A second interruption after recovery leaves a new owner for the same plan.
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--resume", "--transfer-budget", "0")
    capsys.readouterr()
    current = json.loads(cli("sync", "status", path, TARGET, exit_code=2))["lock"]
    assert current["run_id"] != original["run_id"]
    with pytest.raises(SystemExit, match="1"):
        cli("sync", path, TARGET, "--abort", "--run-id", original["run_id"])
    assert "RUN_ID" in capsys.readouterr().err
    assert len(hub.commits) == 2

    hub.requests.clear()
    result = json.loads(cli("sync", path, TARGET, "--abort"))
    assert result["aborted"] and result["released"] == current["run_id"]
    assert result["completed"] is False
    assert not hub.files()
    assert all(req.url.host == "ms.test" for req in hub.requests)
    assert [(a["action"], a["path"]) for a in hub.commits[-1]["actions"]] == [
        ("delete", LOCK)
    ]
    for options in (["--resume"], ["--abort"]):
        with pytest.raises(SystemExit, match="1"):
            cli("sync", path, TARGET, *options)
        capsys.readouterr()
    assert len(hub.commits) == 3
    assert json.loads(cli("sync", second, TARGET))["verified"]
    assert LOCK not in hub.files()


def test_cli_rejects_mixed_modes_and_wrong_plan_types_before_io(
    peer, tmp_path, cli, capsys
):
    hub, _ = peer
    path = str(tmp_path / "sync.json")
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", path)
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
        ("sync", "plan", SOURCE, TARGET, "-o", path),
        ("sync", "plan", SOURCE, "--create-private"),
        ("sync", "plan", SOURCE, "--license", "MIT"),
        ("sync", "plan", SOURCE, "--target-revision", "master"),
        ("sync", "plan", SOURCE, "--overwrite-path", "LICENSE"),
        ("sync", "plan", SOURCE, "--allow-batches"),
        ("sync", path),
        ("sync", "status", path),
        ("sync", "status", path, TARGET, "--create-private"),
        ("sync", path, TARGET, "--license", "MIT"),
        ("sync", path, TARGET, "--resume", "--create-private"),
        ("sync", path, TARGET, "--abort", "--overwrite-path", "LICENSE"),
        ("sync", path, TARGET, "--resume", "--allow-batches"),
        ("sync", "plan", SOURCE, "-o", path, "--hash-budget", "10"),
        ("sync", "plan", SOURCE, "--allow-lfs-attributes"),
        ("sync", path, "--hash-budget", "0"),
        ("sync", path, "--rehash"),
        ("download", "test", str(legacy), "--local-dir", str(folder)),
        ("sync", path, "--single-writer"),
        ("sync", path, "--resume", "--abort"),
        ("sync", path, "--ab"),
        ("sync", path, "--run-id", "a" * 32),
        ("sync", path, "--abort", "--transfer-budget", "0"),
        ("sync", "plan", SOURCE, "-o", path, "--resume"),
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
    cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--allow-pattern",
        "LICENSE",
        "-o",
        path,
    )

    def stop(request):
        if "/resolve/" in request.url.path:
            raise KeyboardInterrupt

    hub.fail = stop
    with pytest.raises(SystemExit) as stopped:
        cli("sync", path, TARGET)
    assert stopped.value.code == 130
    partial = json.loads(
        next(s for s in capsys.readouterr().err.splitlines() if s.startswith("{"))
    )
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 6
    assert partial["commit_count"] == 0 and not hub.commits
    hub.fail = None
    status = json.loads(cli("sync", "status", path, TARGET, exit_code=2))
    assert status["lock"] is None and not status["target_moved"]
    result = json.loads(cli("sync", path, TARGET))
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
