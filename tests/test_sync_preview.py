"""Target-aware estimates without any write, model body or LFS negotiation."""

import io
import json

import httpx
import pytest
from rich.console import Console

from ms_io import console
from ms_io.plans import read_plan
from ms_io.sync.model import LOCK, TOOLS
from ms_io.sync.snapshot import plan_from_sites

from .hub import SOURCE, SOURCE_SHA, TARGET


def assert_metadata_only(hub):
    assert hub.requests
    for request in hub.requests:
        assert request.method == "GET" and request.url.host == "ms.test"
        if request.url.path.endswith("/repo"):
            assert request.url.params["FilePath"] in TOOLS
        assert "/lfs/" not in request.url.path


@pytest.fixture
def planned(peer, tmp_path, cli):
    hub, _ = peer
    path = str(tmp_path / "model.json")
    cli("sync", "plan", SOURCE, "--revision", hub.ref, "-o", path)
    hub.requests.clear()
    return path


def test_preview_costs_deduplicate_lfs_without_a_source_client(
    peer, cli, planned, monkeypatch
):
    hub, _ = peer
    before = read_plan(planned)
    monkeypatch.setenv("HF_ENDPOINT", "invalid")
    monkeypatch.delenv("HF_TOKEN")
    args = ("sync", planned, TARGET, "--dry-run", "--transfer-budget")
    low = json.loads(cli(*args, "0", exit_code=2))
    assert low["budget_status"] == "insufficient"
    assert low["dry_run"] and not low["ready"] and low["issues"]
    assert low["summary"] == {
        "create": 4,
        "update": 0,
        "skip": 0,
        "conflicts": 0,
        "blocked": 0,
        "extra": 0,
        "require_match": 0,
        "batches": 1,
        "required_read_bytes": 6,
        "pending_lfs_bytes": 3,
        "read_upper_bytes": 9,
    }
    uncertain = json.loads(cli(*args, "6"))
    assert uncertain["ready"] and uncertain["warnings"]
    assert uncertain["budget_status"] == "uncertain"
    exact = json.loads(cli(*args, "9"))
    assert exact["budget_status"] == "sufficient" and not exact["warnings"]
    assert json.loads(cli(*args[:-1]))["budget_status"] == "unlimited"
    assert uncertain["target"]["commit"] == hub.head and uncertain["baseline"] is None
    assert {r["path"]: r["transfer"] for r in uncertain["files"]} == {
        "a.bin": "UNKNOWN",
        "same.bin": "REUSE",
        "empty.txt": "INLINE",
        "LICENSE": "INLINE",
    }
    assert_metadata_only(hub)
    assert not hub.commits and not hub.blobs and read_plan(planned) == before


def test_preview_filters_unresolved_costs_and_identifies_guarded_adoption(
    peer, cli, planned
):
    hub, _ = peer
    hub.update(
        {
            "LICENSE": b"123456",
            "a.bin": b"bad",
            "same.bin": b"abc",
            "empty.txt": b"?",
            "local file": b"untouched",
        }
    )
    hub.no_digest.add("empty.txt")
    args = ("sync", planned, TARGET, "--dry-run")
    result = json.loads(cli(*args, exit_code=2))
    rows = {r["path"]: r for r in result["files"]}
    assert {p: r["publish"] for p, r in rows.items()} == {
        "LICENSE": "UPDATE",
        "a.bin": "CONFLICT",
        "same.bin": "SKIP",
        "empty.txt": "BLOCKED",
        "local file": "EXTRA",
    }
    assert rows["LICENSE"]["require_match"] and result["summary"]["require_match"] == 1
    assert result["summary"]["pending_lfs_bytes"] == 0
    assert result["summary"]["read_upper_bytes"] == 6
    assert rows["a.bin"]["transfer"] is None and rows["empty.txt"]["transfer"] is None
    accepted = json.loads(cli(*args, "--overwrite-path", "a.bin", exit_code=2))
    assert accepted["summary"]["conflicts"] == 0
    assert accepted["summary"]["pending_lfs_bytes"] == 3
    assert accepted["summary"]["blocked"] == accepted["summary"]["extra"] == 1
    cli(*args, "--overwrite-path", "empty.txt", exit_code=1)
    assert_metadata_only(hub)


def test_preview_after_success_distinguishes_replay_and_replan(
    peer, cli, planned, tmp_path
):
    hub, _ = peer
    synced = json.loads(cli("sync", planned, TARGET))
    fresh = str(tmp_path / "fresh.json")
    cli("sync", "plan", SOURCE, "--revision", hub.ref, "-o", fresh)
    hub.requests.clear()
    replay = json.loads(
        cli("sync", planned, TARGET, "--dry-run", "--transfer-budget", "0")
    )
    assert replay["replay"] and replay["summary"]["skip"] == 4
    assert replay["committed_batches"] == 1
    assert replay["summary"]["read_upper_bytes"] == replay["summary"]["batches"] == 0
    assert replay["target"]["commit"] == synced["commit"] and replay["ready"]
    new = json.loads(cli("sync", fresh, TARGET, "--dry-run"))
    assert not new["replay"] and new["baseline"] == {
        "plan_id": synced["plan_id"],
        "source_commit": SOURCE_SHA,
    }
    assert new["summary"]["skip"] == new["summary"]["update"] == 2
    assert (
        new["summary"]["required_read_bytes"] == new["summary"]["read_upper_bytes"] == 6
    )
    assert new["summary"]["require_match"] == 0
    assert_metadata_only(hub)


def test_preview_private_creation_and_guard_never_create_or_negotiate(
    peer, cli, planned
):
    hub, _ = peer
    args = ("sync", planned, TARGET, "--dry-run")
    hub.exists = False
    cli(*args, exit_code=1)
    cli(*args, "--create-private", exit_code=1)
    creating = json.loads(cli(*args, "--create-private", "--license", "Apache-2.0"))
    assert creating["create_private"] and creating["license"] == "Apache-2.0"
    assert creating["target"]["commit"] is None and creating["warnings"]
    assert not hub.exists
    hub.exists = True
    hub.visibility = 5
    cli(*args, "--create-private", exit_code=1)
    assert json.loads(cli(*args))["target"]["visibility"] == "public"
    hub.unauthorized = True
    cli(*args, "--create-private", "--license", "Apache-2.0", exit_code=1)
    assert_metadata_only(hub)


def test_preview_legacy_keeps_bound_policy_and_start(peer, cli, tmp_path):
    hub, client = peer
    path = tmp_path / "legacy.json"
    bound = plan_from_sites(*hub.connect(client), allow=["LICENSE"])
    path.write_text(json.dumps(bound), encoding="utf8")
    hub.requests.clear()
    args = ("sync", str(path), "--dry-run")
    cli(*args, "--allow-batches", exit_code=1)
    assert not hub.requests
    assert json.loads(cli(*args))["summary"]["required_read_bytes"] == 6
    hub.update({"LICENSE": b"other"})
    cli(*args, exit_code=1)
    assert_metadata_only(hub)


def test_preview_multiple_batches_shows_cost_without_granting_consent(
    peer, cli, planned, monkeypatch
):
    hub, _ = peer
    monkeypatch.setattr("ms_io.sync.plan.MAX_ACTIONS", 3)
    args = ("sync", planned, TARGET)
    result = json.loads(cli(*args, "--dry-run", exit_code=2))
    assert result["needs_allow_batches"] and result["summary"]["batches"] == 2
    assert result["summary"]["read_upper_bytes"] == 9 and not result["ready"]
    assert json.loads(cli(*args, "--dry-run", "--allow-batches"))["ready"]
    cli(*args, exit_code=1)
    assert_metadata_only(hub)


def test_preview_rejects_moving_head_and_lock_without_takeover(peer, cli, planned):
    hub, _ = peer
    args = ("sync", planned, TARGET)

    def move(request):
        if request.url.path.endswith("/repo/files"):
            hub.update({"outside": b"changed"})

    hub.fail = move
    changed = cli(*args, "--dry-run", capture=True, exit_code=1)
    assert "已变化" in changed.err and not changed.out
    assert_metadata_only(hub)
    hub.fail = None
    hub.update({"outside": None})
    cli(*args, "--transfer-budget", "0", exit_code=1)
    hub.requests.clear()
    locked = cli(*args, "--dry-run", capture=True, exit_code=1)
    assert "锁定" in locked.err and not locked.out
    assert_metadata_only(hub)


def test_extra_requires_fixing_scope_before_any_writes(peer, cli, planned):
    hub, _ = peer
    hub.update({"independent.txt": b"keep"})
    args = ("sync", planned, TARGET)
    review = json.loads(cli(*args, "--dry-run", exit_code=2))
    assert review["summary"]["extra"] == 1 and not review["ready"]
    stopped = cli(*args, capture=True, exit_code=1)
    assert "EXTRA" in stopped.err and "independent.txt" in stopped.err
    assert "--overwrite-path" not in stopped.err and not hub.commits
    status = json.loads(cli("sync", "status", planned, TARGET, exit_code=2))
    assert status["extra"] == ["independent.txt"] and status["lock"] is None
    assert_metadata_only(hub)


def test_unverifiable_reasons_do_not_require_model_reads(peer, cli, planned):
    hub, _ = peer
    hub.update(hub.hf[hub.ref])
    hub.no_digest = {"a.bin", "empty.txt"}
    status = json.loads(cli("sync", "status", planned, TARGET, exit_code=2))
    assert status["unverifiable_reasons"] == {
        "a.bin": "missing_target_digest",
        "empty.txt": "missing_both_digests",
        "LICENSE": "missing_source_digest",
    }
    assert status["unverifiable"] == sorted(status["unverifiable_reasons"])
    assert_metadata_only(hub)


def test_preview_no_credentials_needed_for_public_metadata(
    peer, cli, planned, monkeypatch
):
    hub, _ = peer
    monkeypatch.delenv("MODELSCOPE_API_TOKEN")

    def anonymous(request):
        assert not {"cookie", "authorization"}.intersection(request.headers)
        if request.url.path.endswith("/revisions"):
            data = {
                "RevisionMap": {"Branches": [{"Revision": "staging", "Sha": hub.head}]}
            }
        elif request.url.path.endswith("/repo/files"):
            data = {"Files": [], "LatestCommitter": {"ShortId": hub.head[:8]}}
        else:
            data = {"Visibility": 5, "Revision": "master"}
        return httpx.Response(200, json={"Success": True, "Code": 200, "Data": data})

    hub.fail = anonymous
    result = json.loads(
        cli("sync", planned, TARGET, "--target-revision", "staging", "--dry-run")
    )
    assert result["target"]["branch"] == "staging" and result["warnings"]
    assert_metadata_only(hub)


@pytest.mark.parametrize("width", [44, 88, 128])
def test_rich_preview_shows_literal_paths_and_expands_on_request(
    peer, cli, planned, monkeypatch, width
):
    hub, _ = peer
    hub.update({f"[red]本地 {n}[/red]": b"!" for n in range(12)})
    report = json.loads(cli("sync", planned, TARGET, "--dry-run", exit_code=2))
    buf = io.StringIO()
    out = Console(
        file=buf,
        width=width,
        height=25,
        legacy_windows=False,
        force_terminal=True,
        color_system=None,
        highlight=False,
        markup=False,
    )
    assert out.width == width
    monkeypatch.setattr(console, "console", lambda: out)
    console.show_preview(report, verbose=False)
    content = buf.getvalue()
    assert "只读预演" in content and "[red]本地 1[/red]" in content
    assert "EXTRA 12" in content and "LICENSE" not in content
    console.show_preview(report, verbose=True)
    assert "LICENSE" in buf.getvalue() and "UNKNOWN" in buf.getvalue()


@pytest.mark.parametrize("other", ["--abort", "--run-id=1234"])
def test_preview_rejects_recovery_options_before_io(peer, cli, planned, other):
    hub, _ = peer
    cli("sync", planned, TARGET, "--dry-run", other, exit_code=2)
    assert not hub.requests


def test_resume_preview_counts_only_pending_batches_and_keeps_owner(
    peer, cli, tmp_path, monkeypatch
):
    hub, _ = peer
    hub.branches["stage/gpu"] = hub.head
    monkeypatch.setattr("ms_io.sync.plan.MAX_ACTIONS", 3)
    hub.hf[hub.ref] = {
        "01.txt": b"ab",
        "02.bin": b"abc",
        "03.txt": b"next",
        "04.bin": b"abc",
        "05.bin": b"later",
    }
    path = str(tmp_path / "multi.json")
    cli("sync", "plan", SOURCE, "--revision", hub.ref, "-o", path)
    args = ("sync", path, TARGET, "--target-revision", "stage/gpu")
    cli(*args, "--allow-batches", "--transfer-budget", "5", exit_code=1)
    before = hub.files("stage/gpu")
    lock = json.loads(before[LOCK])
    assert lock["completed"] == 1
    owner = lock["run_id"]
    hub.requests.clear()
    review = (*args, "--resume", "--dry-run", "--run-id")
    with monkeypatch.context() as env:
        env.setenv("HF_ENDPOINT", "unavailable")
        env.delenv("HF_TOKEN")
        stale = cli(*review, "old-owner", exit_code=1, capture=True)
        assert "RUN_ID" in stale.err
        result = json.loads(cli(*review, owner, "--transfer-budget", "4"))
        assert (
            result["resume"] and result["ready"] and not result["needs_allow_batches"]
        )
        assert result["committed_batches"] == 1 and result["lock"]["run_id"] == owner
        assert result["budget_status"] == "uncertain"
        counts = result["summary"]
        assert counts["batches"] == counts["skip"] == 2
        assert counts["required_read_bytes"] == 4 and counts["pending_lfs_bytes"] == 5
        assert counts["read_upper_bytes"] == 9
        assert [r["transfer"] for r in result["files"]] == [
            "SKIP",
            "SKIP",
            "INLINE",
            "REUSE",
            "UNKNOWN",
        ]
        assert not json.loads(
            cli(*review, owner, "--transfer-budget", "3", exit_code=2)
        )["ready"]
        hub.no_digest = {"01.txt"}
        broken = cli(*review, owner, exit_code=1, capture=True)
        assert "01.txt" in broken.err
        hub.no_digest.clear()
    assert_metadata_only(hub)
    assert hub.files("stage/gpu") == before
    done = json.loads(
        cli(*args, "--resume", "--run-id", owner, "--transfer-budget", "9")
    )
    assert done["completed"] and done["read_bytes"] == counts["read_upper_bytes"]
    assert LOCK not in hub.files("stage/gpu")


def test_resume_preview_requires_matching_plan_and_no_policy_change(
    peer, cli, planned, tmp_path
):
    hub, _ = peer
    args = ("sync", planned, TARGET, "--resume", "--dry-run")
    for option in (
        "--create-private",
        "--allow-batches",
        "--overwrite-path=LICENSE",
        "--abort",
    ):
        cli(*args, option, exit_code=2)
    assert not hub.requests
    cli(*args, exit_code=1)
    assert_metadata_only(hub)
    other = str(tmp_path / "other.json")
    cli("sync", "plan", SOURCE, "--revision", hub.ref, "-o", other)
    cli("sync", other, TARGET, "--transfer-budget", "0", exit_code=1)
    hub.requests.clear()
    failed = cli(*args, capture=True, exit_code=1)
    assert "其他计划" in failed.err
    assert_metadata_only(hub)
