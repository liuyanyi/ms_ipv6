"""End-to-end CLI behavior for one plan spanning multiple target branches."""

import io
import json

import httpx
import pytest
from rich.console import Console

from ms_io.console import show_branch_interruption, show_branch_report
from ms_io.plans import read_plan
from ms_io.sync.execute import Executor
from ms_io.sync.model import LOCK, STATE, TOOLS
from ms_io.sync.snapshot import plan_from_hf
from ms_io.sync.transfer import Transfer

from .hub import SOURCE, SOURCE_SHA, TARGET, GitPeer


@pytest.fixture
def batch(peer, cli, tmp_path, monkeypatch):
    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    hub.hf = {
        SOURCE_SHA: {"config.json": b"main"},
        "b" * 40: {"config.json": b"gpu", "model.bin": b"weights"},
        "c" * 40: {"config.json": b"source", "model.bin": b"weights"},
    }
    hub.hf_branches = {"gb202": "b" * 40, "source": "c" * 40}
    hub.hf_metadata = {"cardData": {"license": "apache-2.0"}}
    cli("sync", "plan", SOURCE, "-o", "all.json")
    hub.requests.clear()
    monkeypatch.setattr("ms_io.sync.ms.GIT_REF_SITES", {"https://ms.test"})
    git = GitPeer(hub, ("gb202", "source"))
    hub.fail = git
    return git


def report(cli, *flags, code=0, command="run", path="all.json"):
    args = ("sync", "status") if command == "status" else ("sync",)
    return json.loads(cli(*args, path, TARGET, *flags, exit_code=code))


def test_preexisting_default_v3_plan_never_expands_to_other_branches(
    batch, cli, peer, tmp_path
):
    hub, client = peer
    hf, _ = hub.connect(client)
    old = plan_from_hf(hf)
    assert old["schema_version"] == 3 and old["source"]["revision"] is None
    path = tmp_path / "old.json"
    path.write_text(json.dumps(old), encoding="utf8")
    hub.requests.clear()
    dry = report(cli, "--dry-run", path=str(path))
    assert dry["target"]["branch"] == "master" and "branches" not in dry
    assert report(cli, path=str(path))["completed"]
    assert report(cli, command="status", path=str(path))["completed"]
    assert set(hub.branches) == {"master"} and not batch.pushes
    assert not any(
        r.url.host == "hf.test" and r.url.path.startswith("/api/") for r in hub.requests
    )


def test_one_shot_dry_run_sync_check_and_replay(batch, cli, monkeypatch):
    hub = batch.hub
    plan = read_plan("all.json")
    assert plan["summary"]["logical_bytes"] == 27
    previous = hub.head
    with monkeypatch.context() as env:
        env.setenv("HF_ENDPOINT", "invalid")
        before = report(cli, command="status", code=2)
        assert len(before["branches"]) == 3 and not before["verified"]
        assert before["summary"]["missing"] == 5 and not before["summary"]["locked"]
        assert [r["branch_exists"] for r in before["branches"]] == [True, False, False]
        dry = report(cli, "--dry-run", "--transfer-budget", "20")
    assert (
        dry["ready"]
        and not dry["create_private"]
        and dry["create_branches"] == ["gb202", "source"]
    )
    assert dry["budget_status"] == "uncertain" and dry["summary"]["batches"] == 3
    assert dry["summary"]["create"] == 5 and dry["summary"]["required_read_bytes"] == 13
    assert (
        dry["summary"]["pending_lfs_bytes"] == 14
        and dry["summary"]["read_upper_bytes"] == 27
    )
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    assert not batch.pushes and hub.head == previous
    hub.requests.clear()
    # Only the reviewed plan matters once the HF branch list has moved.
    hub.hf_branches = {"source": SOURCE_SHA, "new-hardware": "b" * 40}
    result = report(cli, "--workers", "3", "--transfer-budget", "20")
    assert (
        result["completed"] and result["verified"] and result["summary"]["matched"] == 5
    )
    assert not result["pending_branches"] and not result["repository_created"]
    assert "new-hardware" not in hub.branches
    assert result["plan_id"] == plan["plan_id"]
    assert [b["branch_created"] for b in result["branches"]] == [False, True, True]
    assert [b["plan_id"] for b in result["branches"]] == [
        b["plan_id"] for b in plan["branches"]
    ]
    assert result["commit_count"] == 8 and batch.pushes == 2
    assert result["read_bytes"] == result["transfer_reserved_bytes"] == 20
    assert result["uploaded_bytes"] == result["reused_bytes"] == 7
    assert (
        result["inline_bytes"] == 13
        and sum(r.method == "PUT" for r in hub.requests) == 1
    )
    assert all(
        "/api/" not in r.url.path for r in hub.requests if r.url.host == "hf.test"
    )
    for item in plan["branches"]:
        name = item["target_branch"]
        files = hub.files(name)
        for path, data in hub.hf[item["commit"]].items():
            assert files[path] == data
        state = json.loads(files[STATE])
        assert (
            state["binding"]["target"]["branch"] == name
            and state["plan_id"] == item["plan_id"]
        )
        assert LOCK not in files
    before = dict(hub.branches)
    hub.requests.clear()
    after = report(cli, command="status")
    assert after["completed"] and after["summary"]["completed"] == 3
    for extra in ((), ("--resume",)):
        dry = report(cli, "--dry-run", *extra)
        assert dry["summary"]["skip"] == 5 and not dry["summary"]["read_upper_bytes"]
        assert not dry["create_branches"] and all(r["replay"] for r in dry["branches"])
        replay = report(cli, *extra)
        assert (
            replay["completed"]
            and not replay["commit_count"]
            and not replay["read_bytes"]
        )
    assert before == hub.branches
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)


def test_cross_process_resume_uses_remainder_without_repeating_finished_branch(
    batch, cli
):
    hub = batch.hub
    failed = cli(
        "sync", "all.json", TARGET, "--transfer-budget", "11", capture=True, exit_code=1
    )
    partial = json.loads(failed.err.splitlines()[0])
    assert partial["incomplete"] and partial["transfer_reserved_bytes"] == 11
    assert [r["source_branch"] for r in partial["branches"]] == ["main"]
    assert partial["interrupted"]["source_branch"] == "gb202"
    assert partial["pending_branches"] == ["gb202", "source"]
    stream = io.StringIO()
    show_branch_interruption(
        Console(file=stream, force_terminal=True, color_system=None), partial
    )
    assert "已完成 main" in stream.getvalue() and "gb202、source" in stream.getvalue()
    assert "已预留 11 字节" in stream.getvalue() and "plan_id" not in stream.getvalue()
    assert "--branch gb202" in failed.err and "--target-revision" not in failed.err
    first = hub.head
    lock = json.loads(hub.files("gb202")[LOCK])
    assert LOCK not in hub.files() and "source" not in hub.branches
    hub.requests.clear()
    failed = cli("sync", "all.json", TARGET, exit_code=1, capture=True)
    assert "已锁定" in failed.err and "--branch gb202" in failed.err
    status = cli("sync", "status", "all.json", TARGET, exit_code=2, capture=True)
    info = json.loads(status.out)
    assert info["summary"]["completed"] == info["summary"]["locked"] == 1
    assert "--branch gb202" in status.err and "--run-id " + lock["run_id"] in status.err
    assert "--target-revision" not in status.err
    review = report(cli, "--resume", "--dry-run", "--transfer-budget", "9")
    assert (
        review["resume"] and review["ready"] and review["budget_status"] == "uncertain"
    )
    main, gpu, source = review["branches"]
    assert main["replay"] and gpu["resume"] and gpu["lock"]["run_id"] == lock["run_id"]
    assert not source["resume"] and source["create_branch"]
    assert review["summary"]["required_read_bytes"] == 9
    assert json.loads(hub.files("gb202")[LOCK]) == lock
    cli(
        "sync",
        "all.json",
        TARGET,
        "--branch",
        "gb202",
        "--resume",
        "--run-id",
        "1" * 32,
        exit_code=1,
    )
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    done = report(cli, "--resume", "--transfer-budget", "9")
    assert done["completed"] and done["read_bytes"] == 9 and done["uploaded_bytes"] == 0
    assert done["reused_bytes"] == 14 and done["branches"][0]["commit_count"] == 0
    assert hub.head == first and batch.pushes == 2
    assert not any(r.method == "PUT" for r in hub.requests)


def test_only_explicit_source_can_release_its_own_lock(batch, cli):
    hub = batch.hub
    args = ("all.json", TARGET)
    cli("sync", *args, "--branch", "gb202", "--transfer-budget", "0", exit_code=1)
    lock = json.loads(hub.files("gb202")[LOCK])
    original = dict(hub.branches)
    for flags in (
        ("--abort",),
        ("--branch", "main", "--abort"),
        ("--branch", "gb202", "--abort", "--run-id", "1" * 32),
    ):
        cli("sync", *args, *flags, exit_code=1)
        assert hub.branches == original
    aborted = report(cli, "--branch", "gb202", "--abort", "--run-id", lock["run_id"])
    assert aborted["aborted"] and aborted["released"] == lock["run_id"]
    assert (
        not hub.files("gb202") and hub.head == original["master"] and batch.pushes == 1
    )
    assert not report(cli, "--branch", "gb202", "--dry-run")["create_branches"]
    assert report(cli, "--branch", "gb202")["completed"]
    assert "source" not in hub.branches and not hub.files()
    assert report(cli, "--resume")["completed"]


def test_interrupt_preserves_mapped_lock_and_recovers_only_selected_branch(
    batch, cli, monkeypatch
):
    hub = batch.hub
    args = ("sync", "mapped.json", TARGET)
    cli("sync", "plan", SOURCE, "--branches", "gb202:gpu", "main", "-o", "mapped.json")
    batch.expected = ("gpu",)

    def cancel(self, number):
        raise KeyboardInterrupt

    with monkeypatch.context() as env:
        env.setattr(Transfer, "batch", cancel)
        msg = cli(*args, capture=True, exit_code=130)
    partial = json.loads(msg.err.splitlines()[0])
    assert partial["interrupted"]["target_branch"] == "gpu"
    assert partial["pending_branches"] == ["gb202", "main"]
    assert not hub.files() and set(hub.files("gpu")) == {LOCK}
    run_id = json.loads(hub.files("gpu")[LOCK])["run_id"]
    assert "--branch gb202" in msg.err and "--run-id " + run_id in msg.err
    flags = ("--branch", "gb202", "--resume", "--run-id", run_id)
    assert report(cli, *flags, "--dry-run", path="mapped.json")["ready"]
    done = report(cli, *flags, path="mapped.json")
    assert done["completed"] and done["summary"]["branches"] == 1
    assert STATE in hub.files("gpu") and not hub.files()
    assert report(cli, "--resume", path="mapped.json")["completed"]


def test_preflight_reuses_existing_tree_and_blocks_public_target(batch, cli):
    hub = batch.hub
    hub.visibility = 5
    cli("sync", "all.json", TARGET, "--create-private", exit_code=1)
    assert not hub.commits and all(r.method == "GET" for r in hub.requests)
    hub.requests.clear()
    hub.visibility = 1
    prior = hub.head
    done = report(cli, "--branch", "main")
    assert done["completed"]
    assert (
        sum(
            r.url.path.endswith("/repo/files") and r.url.params["Revision"] == prior
            for r in hub.requests
        )
        == 1
    )


def test_origin_read_once_per_invocation_on_resume_and_replay(batch, cli):
    hub = batch.hub
    args = ("--branch", "gb202")
    cli("sync", "all.json", TARGET, *args, "--transfer-budget", "0", exit_code=1)
    lock = json.loads(hub.files("gb202")[LOCK])
    origin = lock["binding"]["target"]["commit"]
    for flags in (("--resume",), (), ()):
        hub.requests.clear()
        assert report(cli, *args, *flags)["completed"]
        assert (
            sum(
                r.url.path.endswith("/repo/files")
                and r.url.params["Revision"] == origin
                for r in hub.requests
            )
            == 1
        )
        if not flags:
            assert all(r.method == "GET" for r in hub.requests)


def test_status_keeps_unverifiable_lfs_separate_without_downloading(batch, cli):
    hub = batch.hub
    assert report(cli)["completed"]
    hub.no_digest.add("model.bin")
    hub.requests.clear()
    status = report(cli, command="status", code=2)
    assert status["summary"]["unverifiable"] == 2
    assert not status["verified"] and status["summary"]["completed"] == 1
    assert all(
        r.method == "GET"
        and r.url.host == "ms.test"
        and (not r.url.path.endswith("/repo") or r.url.params["FilePath"] in TOOLS)
        for r in hub.requests
    )
    cli("sync", "all.json", TARGET, "--resume", exit_code=1)
    assert all(r.method == "GET" for r in hub.requests)


@pytest.mark.parametrize(
    "flags",
    [
        ("--branch", "unknown"),
        ("--branch", "master"),
        ("--target-revision", "master"),
        ("--overwrite-path", "config.json"),
        ("--resume", "--run-id", "b" * 32),
        ("--abort",),
        ("--resume",),
        ("--resume", "--dry-run"),
        ("--branch", "main", "--resume"),
    ],
)
def test_invalid_group_action_never_creates_or_writes(batch, cli, flags):
    hub = batch.hub
    cli("sync", "all.json", TARGET, *flags, exit_code=1)
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    assert not hub.commits and not batch.pushes


def test_mapping_is_not_an_execution_time_redirect(batch, cli):
    hub = batch.hub
    cli(
        "sync",
        "plan",
        SOURCE,
        "--branches",
        "main",
        "gb202:blackwell",
        "-o",
        "mapped.json",
    )
    hub.requests.clear()
    batch.expected = ("blackwell",)
    cli("sync", "mapped.json", TARGET, "--branch", "blackwell", exit_code=1)
    cli(
        "sync",
        "mapped.json",
        TARGET,
        "--branch",
        "gb202",
        "--branch",
        "main",
        exit_code=2,
    )
    assert not hub.requests
    done = report(cli, "--branch", "gb202", path="mapped.json")
    assert done["completed"] and done["branches"][0]["target_branch"] == "blackwell"
    assert "gb202" not in hub.branches and not hub.files()
    assert report(cli, "--branch", "gb202", command="status", path="mapped.json")[
        "completed"
    ]
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", "one.json")
    cli("sync", "one.json", TARGET, "--branch", "main", exit_code=1)
    cli("sync", "status", "one.json", TARGET, "--branch", "main", exit_code=1)


def test_fresh_private_once_validates_init_and_never_creates_on_read(batch, cli):
    hub = batch.hub
    hub.exists = False
    msg = cli("sync", "all.json", TARGET, exit_code=1, capture=True)
    assert "--create-private" in msg.err and "--branch" not in msg.err
    assert not report(cli, command="status", code=2)["verified"]
    assert not hub.exists and not batch.pushes
    dry = report(cli, "--dry-run", "--create-private")
    assert dry["create_private"] and dry["create_branches"] == ["gb202", "source"]
    assert dry["license"] == "Apache-2.0" and not hub.exists
    assert all(r.method == "GET" for r in hub.requests)
    result = report(cli, "--create-private")
    assert result["completed"] and result["repository_created"]
    assert (
        batch.pushes == 2
        and sum(
            r.method == "POST" and r.url.path == "/api/v1/models" for r in hub.requests
        )
        == 1
    )
    assert not report(cli, "--create-private")["repository_created"]


@pytest.mark.parametrize("license_id", ["mit", None])
def test_missing_or_mixed_license_cannot_inherit_first_branch_even_for_selection(
    batch, cli, license_id
):
    hub = batch.hub
    old = hub.fail

    def license(req):
        if req.url.host == "hf.test" and req.url.path.endswith("/revision/" + "c" * 40):
            return httpx.Response(
                200, json={"sha": "c" * 40, "cardData": {"license": license_id}}
            )
        return old(req)

    hub.fail = license
    cli("sync", "plan", SOURCE, "-o", "mixed.json")
    assert read_plan("mixed.json")["license"] is None
    hub.requests.clear()
    hub.exists = False
    for choice in ((), ("--branch", "main")):
        out = cli(
            "sync",
            "mixed.json",
            TARGET,
            *choice,
            "--create-private",
            exit_code=1,
            capture=True,
        )
        assert "--license" in out.err and not hub.exists
    assert all(req.method == "GET" for req in hub.requests)
    review = report(
        cli,
        "--create-private",
        "--license",
        "Apache-2.0",
        "--dry-run",
        path="mixed.json",
    )
    assert review["license"] == "Apache-2.0"
    assert report(
        cli, "--create-private", "--license", "Apache-2.0", path="mixed.json"
    )["completed"]


def test_initialized_master_blocks_other_branches_before_any_content(batch, cli):
    hub = batch.hub
    hub.update({"config.json": b"seeded"})
    hub.exists = False
    cli("sync", "plan", SOURCE, "--branches", "gb202", "main", "-o", "ordered.json")
    msg = cli(
        "sync", "ordered.json", TARGET, "--create-private", capture=True, exit_code=1
    )
    assert "初始化" in msg.err and hub.exists and not batch.pushes and not hub.commits
    assert "--branch main" in msg.err and "--dry-run" in msg.err
    assert hub.files() == {"config.json": b"seeded"}
    preview = report(cli, "--dry-run", path="ordered.json", code=2)
    assert preview["summary"]["conflicts"] == 1 and preview["create_branches"] == [
        "gb202"
    ]
    assert report(
        cli, "--branch", "main", "--overwrite-path", "config.json", path="ordered.json"
    )["completed"]
    assert report(cli, path="ordered.json")["completed"]


def test_conflict_in_final_branch_blocks_earlier_writes_and_requires_scoped_consent(
    batch, cli
):
    hub = batch.hub
    hub.branches["source"] = hub.head
    hub.update({"config.json": b"private-edit"}, "source")
    before = dict(hub.branches)
    preview = cli("sync", "all.json", TARGET, "--dry-run", exit_code=2, capture=True)
    assert (
        "--branch source" in preview.err
        and "--overwrite-path config.json" in preview.err
    )
    assert "--target-revision" not in preview.err
    assert json.loads(preview.out)["summary"]["conflicts"] == 1
    cli("sync", "all.json", TARGET, exit_code=1)
    assert hub.branches == before and not hub.commits
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    assert report(cli, "--branch", "source", "--overwrite-path", "config.json")[
        "completed"
    ]
    assert hub.head == before["master"] and not hub.files()
    assert report(cli)["completed"] and batch.pushes == 1


@pytest.mark.parametrize("mode", ["altered", "foreign", "unrelated"])
def test_whole_resume_stops_on_moved_success_foreign_lock_or_extra(batch, cli, mode):
    hub = batch.hub
    args = ("sync", "all.json", TARGET)
    assert report(cli, "--branch", "main")["completed"]
    if mode == "altered":
        hub.update({"scratch": b"outside"})
    elif mode == "foreign":
        cli("sync", "plan", SOURCE, "--branches", "gb202", "-o", "other.json")
        cli("sync", "other.json", TARGET, "--transfer-budget", "0", exit_code=1)
    else:
        hub.branches["source"] = next(iter(hub.history))
        hub.update({"unrelated": b"other"}, "source")
    before = dict(hub.branches)
    hub.requests.clear()
    cli(*args, "--resume", exit_code=1)
    assert before == hub.branches and all(
        r.method == "GET" and r.url.host == "ms.test" for r in hub.requests
    )


@pytest.mark.parametrize("was_present", [True, False])
def test_target_changed_after_preflight_cannot_be_rebound_silently(
    batch, cli, monkeypatch, was_present
):
    hub = batch.hub
    initial = hub.head
    if was_present:
        hub.branches["gb202"] = initial
    execute = Executor.run

    def run(self, **kw):
        result = execute(self, **kw)
        if self.branch == "master":
            hub.branches["gb202"] = initial
            hub.update({"config.json": b"gpu"}, "gb202")
        return result

    monkeypatch.setattr(Executor, "run", run)
    failed = cli("sync", "all.json", TARGET, exit_code=1, capture=True)
    assert (
        "预检后" if was_present else "创建前"
    ) in failed.err and "gb202" in failed.err
    assert hub.files("gb202") == {"config.json": b"gpu"}
    assert STATE in hub.files() and not batch.pushes
    assert all(
        r.url.path.endswith("/commit/master")
        for r in hub.requests
        if r.method == "POST"
    )


def test_all_share_budget_and_retries_use_reserved_bytes(batch, cli, monkeypatch):
    hub = batch.hub
    attempt = False
    original = batch

    def temporary(req):
        nonlocal attempt
        if req.url.host == "hf.test" and not attempt:
            attempt = True
            return httpx.Response(503)
        return original(req)

    hub.fail = temporary
    monkeypatch.setattr("ms_io.sync.transfer.time.sleep", lambda n: None)
    review = report(cli, "--dry-run", "--transfer-budget", "12", code=2)
    assert review["budget_status"] == "insufficient" and not review["ready"]
    assert (
        report(cli, "--dry-run", "--transfer-budget", "1K")["budget_status"]
        == "sufficient"
    )
    failed = cli(
        "sync", "all.json", TARGET, "--transfer-budget", "20", capture=True, exit_code=1
    )
    partial = json.loads(failed.err.splitlines()[0])
    assert partial["transfer_reserved_bytes"] == 18 and partial["retry_read_bytes"] == 4
    assert partial["interrupted"]["source_branch"] == "source"
    done = report(cli, "--resume", "--transfer-budget", "6")
    assert done["completed"] and done["transfer_reserved_bytes"] == 6


def test_batched_pending_requires_consent_but_active_lock_keeps_its_policy(
    batch, cli, monkeypatch
):
    monkeypatch.setattr("ms_io.sync.plan.MAX_ACTIONS", 2)
    preview = report(cli, "--dry-run", code=2)
    assert not preview["ready"] and preview["needs_allow_batches"]
    cli("sync", "all.json", TARGET, exit_code=1)
    assert not batch.pushes and not batch.hub.commits
    cli(
        "sync",
        "all.json",
        TARGET,
        "--allow-batches",
        "--transfer-budget",
        "4",
        exit_code=1,
    )
    lock = json.loads(batch.hub.files("gb202")[LOCK])
    assert lock["binding"]["policy"]["publication"] == "batched"
    dry = report(cli, "--resume", "--dry-run", code=2)
    assert dry["branches"][1]["resume"] and dry["branches"][2]["needs_allow_batches"]
    assert report(cli, "--resume", "--allow-batches")["completed"]


def test_terminal_summary_and_json_are_separate(batch, cli, monkeypatch):
    reports = [
        report(cli, "--dry-run"),
        report(cli, code=2, command="status"),
        report(cli),
    ]
    for width in [42, 80, 100, 128]:
        output = io.StringIO()
        out = Console(
            file=output,
            width=width,
            force_terminal=True,
            color_system=None,
            markup=False,
        )
        monkeypatch.setattr("ms_io.console.console", lambda out=out: out)
        for result in reports:
            show_branch_report(result, verbose=True)
        text = output.getvalue()
        assert text.count("将创建独立空分支") == 1
        assert all(
            s in text
            for s in (
                "待新建分支",
                "gb202",
                "master",
                "model.bin",
                "缺少分支",
                "已完成",
            )
        )
