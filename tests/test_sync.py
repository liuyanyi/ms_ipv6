"""Transport, publication, strict verification and recovery through the wire protocol."""

import json

import httpx
import pytest

from ms_io.sync.execute import Executor
from ms_io.sync.http import RemoteError
from ms_io.sync.model import LOCK, MANIFEST, STATE
from ms_io.sync.snapshot import inspect_target, plan_from_sites

from .hub import SOURCE_SHA, sha


def test_pinned_publication_lost_responses_and_incremental_update(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, ref="gb202")
    assert all(r.method == "GET" for r in hub.requests)
    assert "secret" not in json.dumps(plan)
    assert plan["summary"]["upload_upper_bytes"] == 9
    assert plan["summary"]["reuse_bytes"] == 3
    hub.ref = "d" * 40
    hub.hf[hub.ref] = {**hub.hf[SOURCE_SHA], "LICENSE": b"new\r\n"}
    hub.lose = {"lock", "batch", "verified"}
    result = Executor(hf, ms, plan, workers=2).run()
    assert result["verified"] and result["baseline_recorded"]
    assert result["put_bytes"] == 3 and result["inline_bytes"] == 6
    assert len(hub.commits) == 3 and len(hub.commits[1]["actions"]) == 5
    assert hub.files()["LICENSE"] == b"line\r\n"
    assert hub.files()["empty.txt"] == b""
    assert json.loads(hub.files()[STATE])["content_commit"] == result["content_commit"]
    assert LOCK not in hub.files()
    hub.requests.clear()
    repeated = Executor(hf, ms, plan).run()
    assert repeated["verified"] and not repeated["read_bytes"]
    with pytest.raises(ValueError, match="没有锁"):
        Executor(hf, ms, plan).run(resume=True)
    with pytest.raises(ValueError, match="没有锁"):
        Executor(hf, ms, plan).abort()
    assert all(r.method == "GET" for r in hub.requests)
    new = plan_from_sites(hf, ms)
    assert new["summary"]["logical_bytes"] == 5
    assert [f["path"] for f in new["files"] if f["publish"] == "UPDATE"] == [
        "LICENSE",
        "empty.txt",
    ]
    assert Executor(hf, ms, new).run()["verified"]
    assert hub.files()["LICENSE"] == b"new\r\n"
    hub.update({"LICENSE": None})
    assert plan_from_sites(hf, ms)["summary"]["conflicts"] == 1
    restored = plan_from_sites(hf, ms, overwrite=["LICENSE"])
    assert Executor(hf, ms, restored).run()["verified"]


def test_commit_with_truncated_success_reply_only_posts_once(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def broken_response(r):
        if "/commit/" in r.url.path and b"ms-io batch" in r.content:
            hub.fail = None
            hub(r)
            return httpx.Response(200, content=b'{"Data":')

    hub.fail = broken_response
    result = Executor(hf, ms, plan).run()
    assert result["verified"] and len(hub.commits) == 3
    assert result["transfers"] == {
        "LICENSE": "INLINE",
        "empty.txt": "INLINE",
        "a.bin": "TRANSFER",
        "same.bin": "REUSE",
    }


def test_changed_outside_filter_reports_path_before_lock(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update({"outside": b"A"})
    plan = plan_from_sites(hf, ms, allow=["a.bin"])
    hub.update({"outside": b"B"})
    with pytest.raises(ValueError, match="outside"):
        Executor(hf, ms, plan).run()
    assert not hub.commits


def test_interrupt_after_put_explicit_takeover_and_blob_reuse(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def kill(r):
        if "/commit/" in r.url.path and b"ms-io batch" in r.content:
            raise KeyboardInterrupt

    hub.fail = kill
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, plan).run()
    hub.fail = None
    assert hub.blobs[sha(b"abc")] == b"abc"
    status = inspect_target(ms, plan)
    assert status["committed_batches"] == 0 and status["uncommitted_blobs"] == "unknown"
    assert set(hub.files()) == {LOCK}
    with pytest.raises(ValueError, match="--resume"):
        Executor(hf, ms, plan).run()
    with pytest.raises(ValueError, match="RUN_ID"):
        Executor(hf, ms, plan).run(resume=True, expected_run_id="0" * 32)
    with httpx.Client(transport=httpx.MockTransport(hub)) as other:
        result = Executor(*hub.connect(other), plan).run(
            resume=True, expected_run_id=status["lock"]["run_id"]
        )
    assert result["verified"] and result["reused_bytes"] == 6
    assert len([r for r in hub.requests if r.method == "PUT"]) == 1


def test_same_executor_restores_remote_progress_only(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    runner = Executor(hf, ms, plan, transfer_budget=plan["summary"]["read_upper_bytes"])

    def interrupt(req):
        if req.method == "PUT":
            raise KeyboardInterrupt

    hub.fail = interrupt
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    hub.fail = None
    owner = inspect_target(ms, plan)["lock"]["run_id"]
    assert runner.transfer.metrics.transfer_reserved_bytes == 3
    resumed = runner.run(resume=True, expected_run_id=owner)
    assert resumed["verified"] and runner.run_id != owner
    assert resumed["transfer_reserved_bytes"] == plan["summary"]["read_upper_bytes"]
    replay = runner.run()
    assert replay["verified"] and replay["transfer_reserved_bytes"] == 0
    assert replay["commit_bytes"] == 0 and not replay["transfers"]


def test_recovery_after_content_before_state(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def stop(r):
        if "/commit/" in r.url.path and b"ms-io verified" in r.content:
            raise KeyboardInterrupt

    hub.fail = stop
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, plan).run()
    hub.fail = None
    pending = inspect_target(ms, plan)
    assert (
        pending["verified"]
        and not pending["baseline_recorded"]
        and pending["committed_batches"] == 1
    )
    hub.requests.clear()
    done = Executor(hf, ms, plan).run(
        resume=True, expected_run_id=pending["lock"]["run_id"]
    )
    assert done["baseline_recorded"]
    assert all(
        r.url.host == "ms.test" and "/objects/" not in r.url.path for r in hub.requests
    )


def test_drift_or_wrong_site_stops_before_writing(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    with monkeypatch.context() as context:
        context.delenv("MODELSCOPE_API_TOKEN")
        with pytest.raises(ValueError, match="MODELSCOPE_API_TOKEN"):
            Executor(*hub.connect(client), plan).run()
    monkeypatch.setenv("HF_ENDPOINT", "https://other.test")
    with pytest.raises(ValueError, match="站点"):
        Executor(*hub.connect(client), plan)
    hub.update({"unexpected": b"changed"})
    with pytest.raises(ValueError, match="unexpected"):
        Executor(hf, ms, plan).run()
    assert all(r.method == "GET" for r in hub.requests)


def test_old_writer_loses_authority_and_cannot_publish(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def takeover(r):
        if r.method == "PUT":
            hub.update({"rogue": b"new"})

    hub.fail = takeover
    with pytest.raises(ValueError, match="变化"):
        Executor(hf, ms, plan).run()
    assert set(hub.files()) == {"rogue", LOCK}
    status = inspect_target(ms, plan)
    assert not status["lock"]["matches_plan"] and status["committed_batches"] is None
    with pytest.raises(ValueError, match="分支头"):
        Executor(hf, ms, plan).run(
            resume=True, expected_run_id=json.loads(hub.files()[LOCK])["run_id"]
        )
    with pytest.raises(ValueError, match="分支头"):
        Executor(hf, ms, plan).abort()
    assert len(hub.commits) == 1


def test_other_plan_cannot_steal_or_clear_lock_even_with_owner_id(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    first = plan_from_sites(hf, ms, allow=["a.bin"])
    second = plan_from_sites(hf, ms, allow=["LICENSE"])
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, first, transfer_budget=0).run()
    hub.requests.clear()
    status = inspect_target(ms, second)
    assert not status["lock"]["matches_plan"] and status["committed_batches"] is None
    owner = status["lock"]["run_id"]
    with pytest.raises(ValueError, match="锁"):
        plan_from_sites(hf, ms)
    with pytest.raises(ValueError, match="其他计划"):
        Executor(hf, ms, second).run()
    with pytest.raises(ValueError, match="其他计划"):
        Executor(hf, ms, second).run(resume=True, expected_run_id=owner)
    with pytest.raises(ValueError, match="其他计划"):
        Executor(hf, ms, second).abort(expected_run_id=owner)
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)


@pytest.mark.parametrize("action", ["resume", "abort"])
def test_lock_replaced_between_snapshot_and_commit_blocks_writes(
    peer, monkeypatch, action
):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=0).run()
    original_head = ms.head
    old_head = hub.head

    def replace_after_observation(*args, **kwargs):
        observed = original_head(*args, **kwargs)
        monkeypatch.setattr(ms, "head", original_head)
        other = Executor(hf, ms, plan, transfer_budget=0)
        with pytest.raises(ValueError, match="传输预算"):
            other.run(resume=True)
        return observed

    monkeypatch.setattr(ms, "head", replace_after_observation)
    stale = Executor(hf, ms, plan)
    with pytest.raises(ValueError, match="分支头"):
        if action == "abort":
            stale.abort()
        else:
            stale.run(resume=True)
    assert len(hub.commits) == 2
    assert json.loads(hub.files()[LOCK])["parent"] == old_head
    assert not hub.blobs


def test_extra_blocks_before_publication_and_crlf_failure_preserves_old_state(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    assert Executor(hf, ms, plan_from_sites(hf, ms)).run()["verified"]
    old = hub.files()
    hub.update({"keep": b"extra"})
    hub.ref = "d" * 40
    hub.hf[hub.ref] = {**hub.hf[SOURCE_SHA], "LICENSE": b"a\r\nb\r\n"}
    hub.normalize = True
    plan = plan_from_sites(hf, ms)
    hub.requests.clear()
    with pytest.raises(ValueError, match="EXTRA.*keep"):
        Executor(hf, ms, plan).run()
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    assert hub.files() == {**old, "keep": b"extra"}
    plan = plan_from_sites(hf, ms, ignore=["keep"])
    report = Executor(hf, ms, plan).run()
    assert not report["verified"] and report["extra"] == []
    assert hub.files()["keep"] == b"extra" and LOCK in hub.files()
    assert report["mismatch"][0]["path"] == "LICENSE"
    assert report["mismatch"][0]["matches_after_crlf_to_lf"] is True
    assert hub.files()[STATE] == old[STATE] and hub.files()[MANIFEST] == old[MANIFEST]
    n = len(hub.commits)
    assert not inspect_target(ms, plan)["verified"] and n == len(hub.commits)
    before = hub.files()
    run_id = json.loads(before.pop(LOCK))["run_id"]
    with pytest.raises(ValueError, match="RUN_ID"):
        Executor(hf, ms, plan).abort(expected_run_id="b" * 32)
    hub.lose = {"abort"}
    released = Executor(hf, ms, plan).abort(expected_run_id=run_id)
    assert released["aborted"] and released["released"] == run_id
    assert hub.files() == before
    assert plan_from_sites(hf, ms)["summary"]["conflicts"] == 1


def test_missing_ms_digest_cannot_be_filled_or_force_overwritten(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update(hub.hf[SOURCE_SHA])
    hub.no_digest = {"LICENSE"}
    plan = plan_from_sites(hf, ms)
    assert plan["summary"]["blocked"] == 1 and plan["summary"]["skip_bytes"] == 6
    with pytest.raises(ValueError, match="证据"):
        Executor(hf, ms, plan).run()
    with pytest.raises(ValueError, match="覆盖"):
        plan_from_sites(hf, ms, overwrite=["LICENSE"])
    assert inspect_target(ms, plan)["unverifiable"] == ["LICENSE", "empty.txt"]
    assert not any(
        "/resolve/" in r.url.path or r.url.path.endswith("/repo") for r in hub.requests
    )


def test_missing_lfs_digest_blocks_success_and_resume_without_reading_target(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["a.bin"])
    hub.no_digest = {"a.bin"}
    report = Executor(hf, ms, plan).run()
    assert report["uploaded_bytes"] == 3
    assert report["unverifiable"] == ["a.bin"] and not report["verified"]
    assert LOCK in hub.files() and STATE not in hub.files()
    before = hub.head
    with pytest.raises(ValueError, match="证据不足"):
        Executor(hf, ms, plan).run(resume=True)
    assert hub.head == before
    hub.no_digest.clear()
    assert Executor(hf, ms, plan).run(resume=True)["baseline_recorded"]
    assert not any(r.url.params.get("FilePath") == "a.bin" for r in hub.requests)


def test_private_creation_only_on_confirmed_missing(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.exists = False
    with pytest.raises(RemoteError):
        plan_from_sites(hf, ms)
    with pytest.raises(ValueError, match="master"):
        plan_from_sites(hf, ms, branch="new", create_private=True)
    hub.unauthorized = True
    with pytest.raises(RemoteError, match="403"):
        plan_from_sites(hf, ms, create_private=True)
    hub.unauthorized = False
    with pytest.raises(ValueError, match="--license"):
        plan_from_sites(hf, ms, create_private=True)
    plan = plan_from_sites(hf, ms, create_private=True, license_id="Apache-2.0")
    assert plan["target"]["commit"] is None and not hub.exists
    with pytest.raises(ValueError, match="没有锁"):
        Executor(hf, ms, plan).run(resume=True)
    with pytest.raises(ValueError, match="没有锁"):
        Executor(hf, ms, plan).abort()
    assert not hub.exists and not hub.commits
    assert Executor(hf, ms, plan).run()["verified"]
    assert hub.exists


def test_library_does_not_overwrite_provider_initialization(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.exists = False
    plan = plan_from_sites(hf, ms, create_private=True, license_id="Apache-2.0")
    create = ms.create_private
    initial = {".gitattributes": b"*.bin filter=lfs", "README.md": b"# seed"}

    def initialize(license_id):
        create(license_id)
        hub.update(initial)

    monkeypatch.setattr(ms, "create_private", initialize)
    with pytest.raises(ValueError, match="初始化"):
        Executor(hf, ms, plan).run()
    assert hub.files() == initial and not hub.commits and not hub.blobs
    fresh = plan_from_sites(hf, ms, ignore=list(initial))
    result = Executor(hf, ms, fresh).run()
    assert result["verified"] and all(hub.files()[p] == v for p, v in initial.items())


def test_creation_license_is_an_explicit_part_of_the_plan(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    with pytest.raises(ValueError, match="--license"):
        plan_from_sites(hf, ms, license_id="Apache-2.0")
    hub.exists = False
    for value in ("", "Apache-2.0\n", "../other"):
        with pytest.raises(ValueError, match="许可"):
            plan_from_sites(hf, ms, create_private=True, license_id=value)
    first = plan_from_sites(hf, ms, create_private=True, license_id="Apache-2.0")
    second = plan_from_sites(hf, ms, create_private=True, license_id="MIT")
    assert first["plan_id"] != second["plan_id"]
    assert not any(req.method != "GET" for req in hub.requests)


def test_put_retry_and_hash_mismatch(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def transient(r):
        if r.method == "PUT":
            hub.fail = None
            raise httpx.WriteTimeout("signed-secret")

    hub.fail = transient
    result = Executor(hf, ms, plan).run()
    assert result["retry_put_bytes"] == 3 and result["uploaded_bytes"] == 3
    hub.ref = "d" * 40
    hub.hf[hub.ref] = {"new.bin": b"abcde"}
    new = plan_from_sites(hf, ms, allow=["new.bin"])
    hub.hf[hub.ref]["new.bin"] = b"wrong"
    with pytest.raises(ValueError, match="SHA-256"):
        Executor(hf, ms, new).run()
    assert "new.bin" not in hub.files()


def test_zero_budget_accepts_reuse_and_no_source_body(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["*.bin"])
    hub.requests.clear()
    first = Executor(hf, ms, plan, transfer_budget=0)
    with pytest.raises(ValueError, match="传输预算"):
        first.run()
    assert not first.transfer.realized
    assert first.transfer.metrics.reused_bytes == 0
    assert len(hub.commits) == 1
    owner = json.loads(hub.files()[".sync/lock.json"])["run_id"]
    hub.blobs[sha(b"abc")] = b"abc"
    r = Executor(hf, ms, plan, transfer_budget=0).run(
        resume=True, expected_run_id=owner
    )
    assert r["verified"] and r["reused_bytes"] == 6
    assert r["peak_puts"] == r["put_window_seconds"] == 0
    assert r["transfer_reserved_bytes"] == r["read_bytes"] == 0
    assert not any(
        "/resolve/" in req.url.path or req.method == "PUT" for req in hub.requests
    )


def test_retry_limit_stops_before_content(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def unavailable(req):
        if req.method == "PUT":
            return httpx.Response(503)

    hub.fail = unavailable
    with pytest.raises(RemoteError):
        Executor(hf, ms, plan).run()
    assert sum(r.method == "PUT" for r in hub.requests) == 3
    assert len(hub.commits) == 1


def test_reviewed_batches_resume_without_replaying_first_batch(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {f"weights/{i:03}.bin": b"i" for i in range(256)}
    plan = plan_from_sites(hf, ms, allow_batches=True)
    assert plan["summary"]["batches"] == 2

    def exit_before_second(r):
        if "/commit/" in r.url.path and b"ms-io batch 2" in r.content:
            raise KeyboardInterrupt

    hub.fail = exit_before_second
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, plan).run()
    hub.fail = None
    progress = inspect_target(ms, plan)
    assert progress["committed_batches"] == 1 and progress["missing"] == [
        "weights/255.bin"
    ]
    with pytest.raises(ValueError, match="锁"):
        plan_from_sites(hf, ms)
    report = Executor(hf, ms, plan).run(
        resume=True, expected_run_id=progress["lock"]["run_id"]
    )
    assert report["verified"] and report["uploaded_bytes"] == 0
    assert [len(commit["actions"]) for commit in hub.commits] == [1, 256, 1, 2, 3]


def test_same_size_hash_mismatch_not_masked_by_identical_metadata(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update(hub.hf[SOURCE_SHA])
    plan = plan_from_sites(hf, ms)
    assert plan["summary"]["batches"] == 1
    assert [r["path"] for r in plan["files"] if r.get("require_match")] == [
        "LICENSE",
        "empty.txt",
    ]
    assert Executor(hf, ms, plan).run()["verified"]
    hub.update({"a.bin": b"def"})
    assert inspect_target(ms, plan)["mismatch"][0]["path"] == "a.bin"
    with pytest.raises(ValueError):
        Executor(hf, ms, plan).run()
    assert len(hub.commits) == 3


def test_concurrent_distinct_objects_and_cancelled_batch(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {f"part-{i}.bin": bytes([i]) for i in range(12)}
    plan = plan_from_sites(hf, ms)

    def deny_one(req):
        if req.method == "PUT" and req.url.path == "/" + sha(bytes([0])):
            return httpx.Response(403)

    hub.fail = deny_one
    with pytest.raises(RemoteError, match="403"):
        Executor(hf, ms, plan, workers=3).run()
    assert set(hub.files()) == {LOCK}
    hub.fail = None
    result = Executor(hf, ms, plan, workers=4).run(
        resume=True, expected_run_id=json.loads(hub.files()[LOCK])["run_id"]
    )
    assert (
        result["verified"] and result["uploaded_bytes"] + result["reused_bytes"] == 12
    )
