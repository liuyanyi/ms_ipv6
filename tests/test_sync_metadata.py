"""Metadata-only planning and status, late Git hashes and checkpoint recovery."""

import json
from copy import deepcopy

import httpx
import pytest

from ms_io.plans import canonical
from ms_io.sync.execute import Executor
from ms_io.sync.model import LOCK, MANIFEST, STATE, TOOLS, File
from ms_io.sync.plan import make_plan, plan_id, validate_plan
from ms_io.sync.snapshot import inspect_target, plan_from_sites

from .hub import SOURCE_SHA, git_oid, sha


def source_reads(hub):
    return [
        r.url.path.split("/resolve/")[1].split("/", 1)[1]
        for r in hub.requests
        if "/resolve/" in r.url.path
    ]


def assert_metadata_only(hub, *, target_only=False):
    assert hub.requests and not source_reads(hub)
    for req in hub.requests:
        assert req.method == "GET"
        if target_only:
            assert req.url.host == "ms.test"
        if req.url.path.endswith("/repo"):
            assert req.url.params["FilePath"] in TOOLS


def test_new_plan_always_reads_git_and_only_skips_lfs(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    first = plan_from_sites(hf, ms)
    assert_metadata_only(hub)
    original = deepcopy(first)
    report = Executor(hf, ms, first).run()
    assert first == original and report["verified"]
    assert sorted(source_reads(hub)) == ["LICENSE", "a.bin", "empty.txt"]
    manifest = json.loads(hub.files()[MANIFEST])
    assert manifest["files"]["LICENSE"] == {"size": 6, "sha256": sha(b"line\r\n")}
    hub.requests.clear()
    before = hub.head
    assert Executor(hf, ms, first).run()["baseline_recorded"]
    assert inspect_target(ms, first)["verified"] and hub.head == before
    assert_metadata_only(hub, target_only=True)

    hub.requests.clear()
    second = plan_from_sites(hf, ms)
    assert_metadata_only(hub)
    assert second["plan_id"] != first["plan_id"]
    assert second["summary"]["read_upper_bytes"] == 6
    assert second["summary"]["skip_bytes"] == 6
    assert {r["path"]: r["publish"] for r in second["files"]} == {
        "LICENSE": "UPDATE",
        "empty.txt": "UPDATE",
        "a.bin": "SKIP",
        "same.bin": "SKIP",
    }
    report = Executor(hf, ms, second).run()
    assert report["verified"] and report["blob_requests"] == 0
    assert source_reads(hub) == ["LICENSE", "empty.txt"]
    assert report["transfers"] == {"LICENSE": "INLINE", "empty.txt": "INLINE"}
    assert hub.head != before


def test_same_size_first_adoption_protects_existing_target(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update({"LICENSE": b"other!"})
    plan = plan_from_sites(hf, ms)
    row = plan["files"][0]
    assert row["require_match"] and row["source"]["sha256"] is None
    assert row["source"]["git_oid"] == git_oid(b"line\r\n")
    assert inspect_target(ms, plan)["unverifiable"] == ["LICENSE"]
    assert_metadata_only(hub)
    changed = deepcopy(plan)
    del changed["files"][0]["require_match"]
    changed["plan_id"] = plan_id(changed)
    with pytest.raises(ValueError):
        validate_plan(changed)
    with pytest.raises(ValueError, match="overwrite-path"):
        Executor(hf, ms, plan).run()
    assert hub.files()["LICENSE"] == b"other!" and STATE not in hub.files()
    assert source_reads(hub) == ["LICENSE"] and not hub.blobs
    Executor(hf, ms, plan).abort()
    approved = plan_from_sites(hf, ms, allow=["LICENSE"], overwrite=["LICENSE"])
    assert Executor(hf, ms, approved).run()["verified"]
    hub.update({"LICENSE": b"newer!"})
    assert plan_from_sites(hf, ms, allow=["LICENSE"])["summary"]["conflicts"] == 1
    assert inspect_target(ms, approved)["mismatch"][0]["path"] == "LICENSE"


@pytest.mark.parametrize("case", ["unchanged", "changed", "no_digest", "lost"])
def test_reconciliation_checks_canonical_bytes_against_fresh_listing(peer, case):
    hub, client = peer
    hf, ms = hub.connect(client)
    first = plan_from_sites(hf, ms, allow=["LICENSE"])
    assert Executor(hf, ms, first).run()["verified"]
    if case == "changed":
        hub.ref = "d" * 40
        hub.hf[hub.ref] = {"LICENSE": b"other!"}
    elif case == "no_digest":
        hub.no_digest = {LOCK, STATE, MANIFEST}
    elif case == "lost":
        hub.lose = {"batch", "verified"}
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    hub.requests.clear()
    result = Executor(hf, ms, plan).run()
    assert result["verified"] and result["baseline_recorded"]
    reads = [
        req.url.params["FilePath"]
        for req in hub.requests
        if req.url.host == "ms.test" and req.url.path.endswith("/repo")
    ]
    # Always read the initial snapshot. Re-fetch all records if the listing
    # lacks hashes or the POST reply did not identify the resulting commit.
    assert reads == (
        [STATE, MANIFEST, LOCK, STATE, MANIFEST, STATE, MANIFEST]
        if case in ("no_digest", "lost")
        else [STATE, MANIFEST]
    )
    assert inspect_target(ms, plan)["verified"]


@pytest.mark.parametrize("path", [LOCK, STATE, MANIFEST])
def test_changed_control_bytes_cannot_be_confirmed_from_intended_record(
    peer, monkeypatch, path
):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    commit = ms.commit

    def corrupt(branch, actions, message):
        result = commit(branch, actions, message)
        if path in hub.files():
            raw = hub.files()[path]
            # The same length and last-change commit are insufficient.
            hub.history[hub.head][path] = (b" " + raw[1:], hub.head, False)
        return result

    monkeypatch.setattr(ms, "commit", corrupt)
    with pytest.raises(ValueError):
        Executor(hf, ms, plan).run()
    assert any(req.url.params.get("FilePath") == path for req in hub.requests)
    assert len(hub.commits) == (1 if path == LOCK else 2)


def test_same_size_publication_corruption_cannot_become_expected_digest(
    peer, monkeypatch
):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    commit = ms.commit

    def corrupt(branch, actions, message):
        result = commit(branch, actions, message)
        if message.startswith("ms-io batch"):
            hub.history[hub.head]["LICENSE"] = (b"other!", hub.head, False)
        return result

    monkeypatch.setattr(ms, "commit", corrupt)
    report = Executor(hf, ms, plan).run()
    assert not report["verified"] and STATE not in hub.files()
    assert report["mismatch"][0]["expected"]["sha256"] == sha(b"line\r\n")
    hub.requests.clear()
    assert inspect_target(ms, plan)["mismatch"] == report["mismatch"]
    with pytest.raises(ValueError, match="LICENSE"):
        Executor(hf, ms, plan).run(resume=True)
    assert_metadata_only(hub, target_only=True)


def test_git_get_retry_discards_partial_data_and_charges_each_read(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    data = b"y" * (1024 * 1024 + 1)
    hub.hf[SOURCE_SHA] = {"text.txt": data}
    plan = plan_from_sites(hf, ms)

    class Partial(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * (len(data) - 1)
            raise httpx.ReadTimeout("retry")

    def drop(req):
        if "/resolve/" in req.url.path:
            hub.fail = None
            return httpx.Response(200, stream=Partial())

    hub.fail = drop
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=len(data)).run()
    assert not hub.blobs and source_reads(hub) == ["text.txt"]
    hub.requests.clear()
    hub.fail = drop
    report = Executor(hf, ms, plan, transfer_budget=2 * len(data)).run(resume=True)
    assert report["verified"] and hub.files()["text.txt"] == data
    assert report["read_bytes"] == len(data) - 1
    assert report["retry_read_bytes"] == report["uploaded_bytes"] == len(data)
    assert report["transfer_reserved_bytes"] == 2 * len(data)
    assert source_reads(hub) == ["text.txt", "text.txt"]


@pytest.mark.parametrize("name", ["LICENSE", "vocab.json"])
def test_wrong_source_git_oid_stops_before_publication(peer, name):
    hub, client = peer
    hf, ms = hub.connect(client)
    size = 65537 if name == "vocab.json" else 6
    hub.hf[SOURCE_SHA] = {name: b"a" * size}
    plan = plan_from_sites(hf, ms)
    hub.hf[SOURCE_SHA][name] = b"b" * size
    with pytest.raises(ValueError, match="Git"):
        Executor(hf, ms, plan).run()
    assert not hub.commits and not hub.files() and not hub.blobs
    assert not any("/lfs/" in r.url.path for r in hub.requests)


def test_git_to_ms_lfs_reads_each_path_once_and_retries_from_staging(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    data = b"x" * 65537
    hub.hf[SOURCE_SHA] = {"a.txt": data, "b.txt": data, "c.txt": b"c" * len(data)}
    plan = plan_from_sites(hf, ms)
    assert_metadata_only(hub)
    assert all(r["transfer"] == "TRANSFER" for r in plan["files"])
    assert plan["summary"]["read_upper_bytes"] == 3 * len(data)
    assert not plan["summary"]["reuse_bytes"]
    # Exercise the spill-to-disk path without making a large fixture.
    monkeypatch.setattr("ms_io.sync.transfer.MAX_BODY", 64)

    def transient(req):
        if req.method == "PUT":
            hub.fail = None
            raise httpx.WriteTimeout("retry")

    hub.fail = transient
    report = Executor(hf, ms, plan, workers=3, transfer_budget=3 * len(data)).run()
    assert report["verified"] and report["retry_put_bytes"] == len(data)
    assert report["retry_read_bytes"] == 0
    assert report["read_bytes"] == report["transfer_reserved_bytes"] == 3 * len(data)
    assert report["uploaded_bytes"] == 2 * len(data)
    assert report["transfers"] == {
        "a.txt": "TRANSFER",
        "b.txt": "REFERENCE",
        "c.txt": "TRANSFER",
    }
    assert source_reads(hub) == ["a.txt", "b.txt", "c.txt"]
    assert all(hub.files()[p] == data for p in ("a.txt", "b.txt"))
    assert hub.files()["c.txt"] == b"c" * len(data)
    hub.requests.clear()
    again = plan_from_sites(hf, ms)
    assert_metadata_only(hub)
    assert not again["summary"]["skip_bytes"]
    second = Executor(hf, ms, again).run()
    assert second["verified"] and second["commit_count"] == 2
    assert second["transfers"] == dict.fromkeys(hub.hf[SOURCE_SHA], "REFERENCE")
    assert source_reads(hub) == ["a.txt", "b.txt", "c.txt"]
    assert not any(r.method == "PUT" for r in hub.requests)


def test_small_batch_recovers_lost_responses_and_rechecks_before_success(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    hub.lose = {"batch", "verified"}
    result = Executor(hf, ms, plan).run()
    assert result["verified"] and result["commit_count"] == len(hub.commits) == 2
    assert [a["path"] for a in hub.commits[0]["actions"]] == ["LICENSE", LOCK]
    assert hub.commits[0]["actions"][-1]["action"] == "create"
    content = result["content_commit"]
    marker = json.loads(hub.history[content][LOCK][0])
    assert marker["parent"] == plan["target"]["commit"] and marker["completed"] == 1
    assert marker["git_sha256"] == {"LICENSE": sha(b"line\r\n")}
    assert STATE not in hub.history[content] and LOCK not in hub.files()
    assert json.loads(hub.files()[STATE])["content_commit"] == content
    assert Executor(hf, ms, plan).run()["commit_count"] == 0


def test_empty_batch_commits_only_verified_baseline(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update({"a.bin": b"abc"})
    plan = plan_from_sites(hf, ms, allow=["a.bin"])
    assert plan["summary"]["batches"] == 0
    hub.lose = {"verified"}
    result = Executor(hf, ms, plan, transfer_budget=0).run()
    assert result["content_commit"] == plan["target"]["commit"]
    assert result["verified"] and result["baseline_recorded"]
    assert result["commit_count"] == len(hub.commits) == 1
    assert [a["path"] for a in hub.commits[0]["actions"]] == [STATE, MANIFEST]
    assert not source_reads(hub) and not result["lock"]
    assert inspect_target(ms, plan)["baseline_recorded"]


def test_resume_after_combined_pointer_and_lock_needs_no_source_or_offer(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    data = b"x" * 65537
    hub.hf[SOURCE_SHA] = {"tokenizer.json": data}
    hub.blobs[sha(data)] = data
    plan = plan_from_sites(hf, ms)

    def interrupt(req):
        if "/commit/" in req.url.path and b"ms-io verified" in req.content:
            raise KeyboardInterrupt

    hub.fail = interrupt
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, plan).run()
    hub.fail = None
    assert len(hub.commits) == 1 and STATE not in hub.files()
    hub.requests.clear()
    pending = inspect_target(ms, plan)
    assert pending["lock"]["matches_plan"] and pending["committed_batches"] == 1
    assert pending["verified"] and not pending["baseline_recorded"]
    with pytest.raises(ValueError, match="已锁定"):
        Executor(hf, ms, plan).run()
    result = Executor(hf, ms, plan, transfer_budget=0).run(
        resume=True, expected_run_id=pending["lock"]["run_id"]
    )
    assert result["verified"] and result["baseline_recorded"] and not result["lock"]
    assert not source_reads(hub) and not result["blob_requests"]
    assert not any(
        req.method == "PUT" or "/lfs/" in req.url.path for req in hub.requests
    )


def test_lock_before_first_put_contains_no_unpublished_hashes(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {"a.txt": b"early", "b.txt": b"x" * 65537}
    plan = plan_from_sites(hf, ms)

    def stop(req):
        if req.method == "PUT":
            assert set(hub.files()) == {LOCK}
            marker = json.loads(hub.files()[LOCK])
            assert marker["completed"] == 0 and "git_sha256" not in marker
            raise KeyboardInterrupt

    hub.fail = stop
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, plan).run()
    assert len(hub.commits) == 1 and source_reads(hub) == ["a.txt", "b.txt"]
    hub.fail = None
    assert inspect_target(ms, plan)["lock"]["matches_plan"]
    hub.requests.clear()
    result = Executor(hf, ms, plan).run(resume=True)
    assert result["commit_count"] == 3 and result["verified"]
    assert source_reads(hub) == ["a.txt", "b.txt"]


@pytest.mark.parametrize("during", ["read", "verify"])
def test_small_batch_stops_if_head_changes(peer, monkeypatch, during):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    runner = Executor(hf, ms, plan)
    read, verify = hf.read, runner._verify

    def change_during_read(*args):
        yield from read(*args)
        hub.update({"other": b"concurrent"})

    def change_during_verify():
        report = verify()
        hub.update({"other": b"concurrent"})
        return report

    if during == "read":
        monkeypatch.setattr(hf, "read", change_during_read)
    else:
        monkeypatch.setattr(runner, "_verify", change_during_verify)
    with pytest.raises(ValueError, match="分支头.*other"):
        runner.run()
    assert len(hub.commits) == (0 if during == "read" else 1)
    assert STATE not in hub.files() and hub.files()["other"] == b"concurrent"


def test_checkpoint_carries_only_published_git_digests_across_clients(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {f"{i:03}.txt": b"i" for i in range(256)}
    plan = plan_from_sites(hf, ms, allow_batches=True)
    assert plan["summary"]["batches"] == 2
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=255).run()
    marker = json.loads(hub.files()[LOCK])
    assert marker["completed"] == 1
    assert marker["git_sha256"] == {f"{i:03}.txt": sha(b"i") for i in range(255)}
    hub.requests.clear()
    status = inspect_target(ms, plan)
    assert status["matched"] == 255 and status["missing"] == ["255.txt"]
    assert status["lock"]["matches_plan"] and not status["baseline_recorded"]
    assert_metadata_only(hub, target_only=True)
    with httpx.Client(transport=httpx.MockTransport(hub)) as other:
        done = Executor(*hub.connect(other), plan, transfer_budget=1).run(resume=True)
    assert source_reads(hub) == ["255.txt"]
    assert done["verified"] and done["matched"] == 256 and LOCK not in hub.files()
    hub.requests.clear()
    assert inspect_target(ms, plan)["verified"]
    assert_metadata_only(hub, target_only=True)


@pytest.mark.parametrize("damage", ["missing", "unexpected", "incorrect"])
def test_incomplete_or_wrong_checkpoint_cannot_be_trusted(peer, monkeypatch, damage):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    runner = Executor(hf, ms, plan)

    def stop():
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_verify", stop)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    lock = json.loads(hub.files()[LOCK])
    hashes = lock["git_sha256"]
    if damage == "missing":
        hashes.clear()
    elif damage == "unexpected":
        hashes["extra"] = sha(b"other")
    else:
        hashes["LICENSE"] = sha(b"wrong!")
    hub.update({LOCK: canonical(lock)})
    hub.requests.clear()
    assert not inspect_target(ms, plan)["verified"]
    with pytest.raises(ValueError):
        Executor(hf, ms, plan).run(resume=True)
    assert STATE not in hub.files()
    assert_metadata_only(hub, target_only=True)


def test_v1_plan_replay_and_lock_preserve_original_digest_and_skip_decisions(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.update({"keep.txt": b"abc"})
    hub.hf[SOURCE_SHA] = {"keep.txt": b"abc", "new.txt": b"next"}
    source = {
        p: File(len(data), sha(data), "git", "computed", git_oid=git_oid(data))
        for p, data in hub.hf[SOURCE_SHA].items()
    }
    plan = make_plan(
        schema_version=1,
        source_uri=hf.uri,
        source_site=hf.site,
        ref=None,
        commit=SOURCE_SHA,
        source=source,
        target_uri=ms.uri,
        target_site=ms.site,
        head=ms.head(),
        target=ms.tree(hub.head),
    )
    assert plan["summary"]["skip_bytes"] == 3
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=0).run()
    assert "git_sha256" not in json.loads(hub.files()[LOCK])
    assert Executor(hf, ms, plan).run(resume=True)["verified"]
    assert source_reads(hub) == ["new.txt"]
    hub.requests.clear()
    assert (
        inspect_target(ms, plan)["verified"]
        and Executor(hf, ms, plan).run()["verified"]
    )
    assert_metadata_only(hub, target_only=True)
