"""Run the suggested next steps through the CLI against an in-memory peer."""

import json
import shlex

import pytest

from ms_io.cli import create_parser
from ms_io.guidance import command_line
from ms_io.sync.model import LOCK
from ms_io.sync.ms import ModelScope

from .hub import SOURCE, TARGET


@pytest.fixture
def model(cli, tmp_path):
    def create(*patterns):
        path = str(tmp_path / "test model.json")
        filters = [item for p in patterns for item in ("--allow-pattern", p)]
        cli("sync", "plan", SOURCE, "--revision", "main", *filters, "-o", path)
        return path

    return create


def commands(stderr):
    assert "secret" not in stderr and "\x1b" not in stderr
    results = []
    for line in stderr.splitlines():
        if line.startswith("ms-io "):
            # The fixtures use paths with spaces, quoted on both platforms.
            words = shlex.split(line)[1:]
            create_parser().parse_args(words)
            results.append(words)
    return results


def test_created_repository_guides_review_and_explicit_start_without_lock(
    peer, model, cli, monkeypatch
):
    hub, _ = peer
    hub.exists = False
    hub.hf[hub.ref] = {
        "README.md": b"model card",
        ".gitattributes": b"*.bin filter=lfs",
        "LICENSE": b"MIT",
    }
    original = ModelScope.create_private

    def initialize(ms, license_id):
        original(ms, license_id)
        hub.update({"README.md": b"seed", ".gitattributes": b"default"})

    monkeypatch.setattr(ModelScope, "create_private", initialize)
    path = model()
    output = cli(
        "sync",
        path,
        TARGET,
        "--create-private",
        "--license",
        "Apache-2.0",
        "--transfer-budget",
        "1K",
        "--workers",
        "2",
        capture=True,
        exit_code=1,
    )
    assert hub.exists and not hub.commits and LOCK not in hub.files()
    assert "已创建" in output.err and "--resume" not in output.err
    status, restart = commands(output.err)
    assert json.loads(cli(*status, exit_code=2))["lock"] is None
    next_args = create_parser().parse_args(restart)
    assert next_args.overwrite_path == [".gitattributes", "README.md"]
    assert next_args.create_private and next_args.license_id == "Apache-2.0"
    assert next_args.workers == 2 and next_args.transfer_budget == 1024
    assert next_args.dry_run and json.loads(cli(*restart))["ready"]
    assert not hub.commits
    restart.remove("--dry-run")
    assert json.loads(cli(*restart))["completed"]
    assert sum(r.url.path == "/api/v1/models" for r in hub.requests) == 1


def test_conflict_review_retains_overrides_and_never_turns_preview_into_write(
    peer, model, cli
):
    hub, _ = peer
    hub.branches["staging"] = hub.head
    hub.hf[hub.ref] = {"-x.txt": b"new", "file [red] $data.txt": b"newer"}
    hub.update(dict.fromkeys(hub.hf[hub.ref], b"old text"), "staging")
    path = model()
    args = (
        "sync",
        path,
        TARGET,
        "--target-revision",
        "staging",
        "--timeout",
        "27",
        "--overwrite-path=-x.txt",
    )
    result = cli(*args, "--dry-run", capture=True, exit_code=2)
    (review,) = commands(result.err)
    assert "--dry-run" in review and json.loads(cli(*review))["ready"]
    failed = cli(*args, capture=True, exit_code=1)
    status, start = commands(failed.err)
    assert "--dry-run" in start and "--resume" not in start
    assert "staging" in status and "27" in status and "[red]" in failed.err
    assert create_parser().parse_args(start).overwrite_path == [
        "-x.txt",
        "file [red] $data.txt",
    ]
    assert json.loads(cli(*start))["ready"] and not hub.commits
    start.remove("--dry-run")
    assert json.loads(cli(*start))["completed"]
    assert all(
        r.url.path.endswith("/staging")
        for r in hub.requests
        if "/commit/" in r.url.path
    )


def test_blocked_file_does_not_get_an_override_suggestion(peer, model, cli):
    hub, _ = peer
    hub.update({"LICENSE": b"old"})
    hub.no_digest.add("LICENSE")
    path = model("LICENSE")
    result = cli("sync", path, TARGET, capture=True, exit_code=1)
    (status,) = commands(result.err)
    assert status[1] == "status" and "--overwrite-path" not in result.err
    assert not hub.commits


def test_equal_size_mismatch_requires_abort_before_changed_policy(peer, model, cli):
    hub, _ = peer
    hub.update({"LICENSE": b"123456"})
    path = model("LICENSE")
    failed = cli("sync", path, TARGET, capture=True, exit_code=1)
    assert "--resume" not in failed.err
    status, abort, preview = commands(failed.err)
    owner = json.loads(cli(*status, exit_code=2))["lock"]["run_id"]
    assert "--abort" in abort and owner in abort
    assert "--dry-run" in preview and "LICENSE" in preview
    assert json.loads(cli(*abort))["aborted"] and LOCK not in hub.files()
    assert json.loads(cli(*preview))["ready"] and hub.files()["LICENSE"] == b"123456"
    preview.remove("--dry-run")
    assert json.loads(cli(*preview))["completed"]


def test_matching_status_offers_recovery_foreign_and_stale_locks_do_not(
    peer, model, cli, tmp_path
):
    hub, _ = peer
    hub.branches["stage/v2"] = hub.head
    path = model()
    args = ("sync", path, TARGET, "--target-revision", "stage/v2")
    stopped = cli(
        *args, "--transfer-budget", "0", "--workers", "3", exit_code=1, capture=True
    )
    status, resume, abort = commands(stopped.err)
    lock = json.loads(hub.files("stage/v2")[LOCK])
    assert "--resume" in resume and "--abort" in abort and "stage/v2" in status
    assert "stage/v2" in abort and "stage/v2" in resume
    assert lock["run_id"] in abort and lock["run_id"] in resume
    assert "0" in resume and "3" in resume and "--workers" not in abort
    assert "--transfer-budget" not in abort and "--transfer-budget" not in status
    refused = cli(*args, exit_code=1, capture=True)
    assert commands(refused.err) == [status]
    other = str(tmp_path / "another plan.json")
    cli("sync", "plan", SOURCE, "--revision", "main", "-o", other)
    foreign = cli(
        "sync",
        "status",
        other,
        TARGET,
        "--target-revision",
        "stage/v2",
        exit_code=2,
        capture=True,
    )
    assert not json.loads(foreign.out)["lock"]["matches_plan"] and not commands(
        foreign.err
    )
    again = cli(*resume, exit_code=1, capture=True)
    assert "--resume" in again.err and lock["run_id"] not in again.err
    stale = cli(*abort, exit_code=1, capture=True)
    assert commands(stale.err) == [status]
    now = cli(*status, exit_code=2, capture=True)
    current = json.loads(now.out)["lock"]["run_id"]
    retry, stop = commands(now.err)
    assert current != lock["run_id"] and current in retry and current in stop
    assert json.loads(cli(*retry))["completed"] and LOCK not in hub.files("stage/v2")


@pytest.mark.parametrize("phase", ["before_lock", "during_put", "unconfirmed_commit"])
def test_interrupt_uses_only_confirmed_checkpoint(peer, model, cli, phase):
    hub, _ = peer
    path = model("LICENSE" if phase == "before_lock" else "a.bin")

    def stop(request):
        if (
            (phase == "before_lock" and "/resolve/" in request.url.path)
            or (phase == "during_put" and request.method == "PUT")
            or (
                phase == "unconfirmed_commit"
                and "/commit/" in request.url.path
                and hub.commits
            )
        ):
            raise KeyboardInterrupt

    hub.fail = stop
    failed = cli("sync", path, TARGET, capture=True, exit_code=130)
    hub.fail = None
    status, *actions = commands(failed.err)
    assert (
        status[1] == "status" and json.loads(failed.err.splitlines()[0])["incomplete"]
    )
    if phase == "before_lock":
        assert not hub.commits and len(actions) == 1 and "--resume" not in failed.err
        assert json.loads(cli(*actions[0]))["completed"]
    elif phase == "during_put":
        assert "--resume" in actions[0] and "--abort" in actions[1]
        assert json.loads(cli(*actions[0]))["completed"]
    else:
        assert not actions and LOCK in hub.files()
        checked = cli(*status, capture=True, exit_code=2)
        assert json.loads(cli(*commands(checked.err)[0]))["completed"]


def test_command_quoting_round_trip_and_unsafe_character_refusal():
    words = [
        "ms-io",
        "sync",
        "plans/a b.json",
        TARGET,
        "--overwrite-path",
        "O'Brien $x; [red]",
    ]
    assert shlex.split(command_line(words, powershell=False)) == words
    assert command_line(words, powershell=True) == (
        "ms-io sync 'plans/a b.json' ms://test/copy --overwrite-path 'O''Brien $x; [red]'"
    )
    for powershell in (True, False):
        assert command_line(words + ["text\nsecond"], powershell=powershell) is None
        assert command_line(words + ["a\u202eb"], powershell=powershell) is None
    assert command_line(words + ["‘smart’"], powershell=True) is None
