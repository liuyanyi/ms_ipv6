"""Portable HF plans, execution-time target selection and remote recovery."""

import json
from copy import deepcopy

import httpx
import pytest

from ms_io.plans import canonical
from ms_io.sync.execute import Executor
from ms_io.sync.model import LOCK, STATE
from ms_io.sync.ms import ModelScope
from ms_io.sync.plan import plan_id, validate_plan
from ms_io.sync.snapshot import (
    TargetOptions,
    inspect_target,
    plan_from_hf,
    plan_from_sites,
)

from .hub import TARGET, Hub


def test_source_evidence_revalidated_even_with_recomputed_digest(peer):
    hub, client = peer
    hf, _ = hub.connect(client)
    plan = plan_from_hf(hf, allow=["*.bin", "LICENSE"])
    assert plan["summary"]["logical_bytes"] == 12
    assert plan["summary"]["read_upper_bytes"] == 9
    plan["files"].reverse()
    assert validate_plan(plan)["plan_id"] == plan["plan_id"]
    with pytest.raises(ValueError, match="不包含源文件"):
        plan_from_hf(hf, ignore=["*"])
    for change in (
        {"target": {"uri": TARGET}},
        {"policy": {"overwrite": ["LICENSE"]}},
        {"summary": {}},
        {"files": plan["files"] * 2},
        {"source": {**plan["source"], "revision": "0" * 40}},
        {"license": "invalid ID"},
        {"license": "Other"},
        {"schema_version": True},
    ):
        modified = {**plan, **change}
        modified["plan_id"] = plan_id(modified)
        with pytest.raises(ValueError):
            validate_plan(modified)
    for field, value in (
        ("path", ".sync/lock.json"),
        ("path", "../foo"),
        ("path", "outside"),
        ("target", {}),
        ("publish", "SKIP"),
        ("transfer", "SKIP"),
        ("storage", "other"),
        (
            "source",
            {"size": 1, "sha256": "a" * 64, "storage": "git", "evidence": "computed"},
        ),
    ):
        modified = deepcopy(plan)
        modified["files"][0][field] = value
        modified["plan_id"] = plan_id(modified)
        with pytest.raises(ValueError):
            validate_plan(modified)


def test_same_source_plan_is_independent_per_destination(peer):
    first, client = peer
    hf, ms = first.connect(client)
    plan = plan_from_hf(hf)
    snapshot = deepcopy(plan)
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=0).run()
    lock = json.loads(first.files()[LOCK])
    second = Hub()
    second.update({"a.bin": first.hf[first.ref]["a.bin"]})
    with httpx.Client(transport=httpx.MockTransport(second)) as other:
        dst = ModelScope(other, "ms://test/other")
        result = Executor(hf, dst, plan).run()
        assert result["verified"] and result["skipped_bytes"] == 3
        assert result["plan_id"] == plan["plan_id"] == lock["plan_id"]
        assert result["target"]["uri"] == dst.uri
        assert inspect_target(dst, plan)["baseline_recorded"]
        state = json.loads(second.files()[STATE])
        assert state["binding"]["execution_id"] != lock["binding"]["execution_id"]
        assert not any(r.url.host == "hf.test" for r in second.requests)
    assert inspect_target(ms, plan)["lock"]["matches_plan"]
    assert Executor(hf, ms, plan).run(resume=True)["verified"]
    assert plan == snapshot


def test_replay_preserves_success_but_replanning_reuploads_git(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_hf(hf)
    first = Executor(hf, ms, plan).run()
    hub.requests.clear()
    replay = Executor(hf, ms, deepcopy(plan)).run()
    assert replay["commit_count"] == replay["read_bytes"] == 0
    assert replay["commit"] == first["commit"]
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    newer = plan_from_hf(hf)
    assert newer["plan_id"] != plan["plan_id"]
    report = Executor(hf, ms, newer).run()
    assert report["commit_count"] == 2 and report["read_bytes"] == 6
    assert report["skipped_bytes"] == 6 and report["verified"]
    assert inspect_target(ms, newer)["baseline_recorded"]


def test_build_after_ms_snapshot_preserves_conflicts_and_stops_on_new_commit(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_hf(hf, allow=["LICENSE"])
    hub.update({"LICENSE": b"target-only change"})
    with pytest.raises(ValueError, match="LICENSE"):
        Executor(hf, ms, plan).run()
    assert not hub.commits
    with pytest.raises(ValueError, match="覆盖"):
        Executor(hf, ms, plan, options=TargetOptions(overwrite=["other"])).run()

    # A write between initial listing and the first guarded commit must not
    # silently change a previously resolved conflict or grant new authority.
    def race(request):
        if request.url.path.endswith("/repo/files"):
            hub.fail = None
            hub.update({"LICENSE": b"newer edit"})

    hub.fail = race
    with pytest.raises(ValueError, match="分支头"):
        Executor(hf, ms, plan, options=TargetOptions(overwrite=["LICENSE"])).run()
    assert not hub.commits and hub.files()["LICENSE"] == b"newer edit"


def test_cross_machine_recovery_rebuilds_old_batches_without_hf_listing(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[hub.ref] = {f"weights/{i:03}.bin": b"i" for i in range(256)}
    hub.update({"weights/255.bin": b"old"})
    plan = plan_from_hf(hf)
    with pytest.raises(ValueError, match="allow-batches"):
        Executor(
            hf, ms, plan, options=TargetOptions(overwrite=["weights/255.bin"])
        ).run()
    assert not hub.commits
    before = hub.head

    def interrupt(request):
        if "/commit/" in request.url.path and b"ms-io batch 2" in request.content:
            raise KeyboardInterrupt

    hub.fail = interrupt
    with pytest.raises(KeyboardInterrupt):
        Executor(
            hf,
            ms,
            plan,
            options=TargetOptions(overwrite=["weights/255.bin"], allow_batches=True),
        ).run()
    hub.fail = None
    lock = json.loads(hub.files()[LOCK])
    assert lock["target_start"] == before and lock["completed"] == 1
    hub.requests.clear()
    with httpx.Client(transport=httpx.MockTransport(hub)) as remote:
        other_hf, other_ms = hub.connect(remote)
        original = json.loads(json.dumps(plan))
        report = inspect_target(other_ms, original)
        assert report["lock"]["matches_plan"] and report["committed_batches"] == 1
        assert report["mismatch"][0]["path"] == "weights/255.bin"
        result = Executor(other_hf, other_ms, original).run(
            resume=True, expected_run_id=lock["run_id"]
        )
        assert result["verified"] and result["uploaded_bytes"] == 0
        assert not any(r.url.host == "hf.test" for r in hub.requests)
        assert [len(c["actions"]) for c in hub.commits] == [1, 256, 1, 2, 3]
        assert inspect_target(other_ms, original)["baseline_recorded"]


def test_lock_cannot_be_transplanted_or_silently_change_policy(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_hf(hf)
    with pytest.raises(ValueError, match="传输预算"):
        Executor(hf, ms, plan, transfer_budget=0).run()
    clone = ModelScope(client, "ms://test/foreign")
    assert not inspect_target(clone, plan)["lock"]["matches_plan"]
    with pytest.raises(ValueError, match="其他计划"):
        Executor(hf, clone, plan).abort()
    hub.visibility = 5
    assert not inspect_target(ms, plan)["lock"]["matches_plan"]
    with pytest.raises(ValueError, match="可见性"):
        Executor(hf, ms, plan).run(resume=True)
    hub.visibility = 1
    lock = json.loads(hub.files()[LOCK])
    lock["binding"]["policy"]["publication"] = "batched"
    hub.update({LOCK: canonical(lock)})
    with pytest.raises(ValueError, match="无法复现"):
        Executor(hf, ms, plan).run(resume=True)
    with pytest.raises(ValueError, match="无法复现"):
        Executor(hf, ms, plan).abort()
    assert len(hub.commits) == 1


@pytest.mark.parametrize("filtered", [True, False])
def test_private_initialization_only_continues_for_excluded_files(
    peer, monkeypatch, filtered
):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.exists = False
    hub.hf_metadata = {"tags": ["license:apache-2.0"]}
    initial = {"README.md": b"seed", ".gitattributes": b"*.bin filter=lfs\n"}
    source = plan_from_hf(hf, allow=["LICENSE"] if filtered else None)
    create = ms.create_private

    def initialize(license_id):
        create(license_id)
        hub.update(initial)

    monkeypatch.setattr(ms, "create_private", initialize)
    executor = Executor(hf, ms, source, options=TargetOptions(create_private=True))
    if filtered:
        report = executor.run()
        assert report["verified"] and report["commit_count"] == 2
        assert json.loads(hub.files()[STATE])["binding"]["target"]["commit"] is not None
        assert inspect_target(ms, source)["baseline_recorded"]
        assert Executor(hf, ms, source).run()["commit_count"] == 0
    else:
        with pytest.raises(ValueError, match="初始化"):
            executor.run()
        assert not hub.commits and not hub.blobs
    assert all(hub.files()[k] == v for k, v in initial.items())
    assert (
        sum(r.url.path == "/api/v1/models" and r.method == "POST" for r in hub.requests)
        == 1
    )


def test_v3_status_after_success_reads_only_the_current_tree(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_hf(hf, allow=["LICENSE"])
    assert Executor(hf, ms, plan).run()["verified"]
    hub.update({"LICENSE": b"local!"})
    hub.requests.clear()
    status = inspect_target(ms, plan)
    assert (
        status["mismatch"][0]["path"] == "LICENSE" and not status["baseline_recorded"]
    )
    assert all(
        r.method == "GET"
        and r.url.host == "ms.test"
        and r.url.params.get("Revision", hub.head) == hub.head
        for r in hub.requests
    )
    with pytest.raises(ValueError, match="LICENSE"):
        Executor(hf, ms, plan).run()
    assert not any(r.method != "GET" for r in hub.requests)
    assert Executor(hf, ms, plan, options=TargetOptions(overwrite=["LICENSE"])).run()[
        "verified"
    ]
    assert inspect_target(ms, plan)["baseline_recorded"]


def test_v3_can_resume_published_git_over_a_v2_baseline_on_another_client(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    old = plan_from_sites(hf, ms, allow=["LICENSE"])
    assert Executor(hf, ms, old).run()["verified"]
    before = hub.head
    hub.ref = "d" * 40
    hub.hf[hub.ref] = {"LICENSE": b"new revision"}
    source = plan_from_hf(hf)

    def stop_before_success(request):
        if "/commit/" in request.url.path and b"ms-io verified" in request.content:
            raise KeyboardInterrupt

    hub.fail = stop_before_success
    with pytest.raises(KeyboardInterrupt):
        Executor(hf, ms, source).run()
    hub.fail = None
    assert json.loads(hub.files()[STATE])["plan_id"] == old["plan_id"]
    assert json.loads(hub.files()[LOCK])["target_start"] == before
    hub.requests.clear()
    with httpx.Client(transport=httpx.MockTransport(hub)) as fresh:
        other_hf, other_ms = hub.connect(fresh)
        pending = inspect_target(other_ms, source)
        assert pending["verified"] and pending["lock"]["matches_plan"]
        assert pending["completed"] is False
        assert pending["committed_batches"] == 1 and not pending["baseline_recorded"]
        result = Executor(other_hf, other_ms, source, transfer_budget=0).run(
            resume=True
        )
        assert result["verified"] and result["baseline_recorded"]
        assert result["completed"] is True
        assert result["read_bytes"] == 0 and LOCK not in hub.files()
        assert inspect_target(other_ms, source)["verified"]
    assert all(r.url.host == "ms.test" for r in hub.requests)


def test_private_target_appearing_after_first_lookup_never_triggers_create(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.exists = False
    hub.hf_metadata = {"tags": ["license:apache-2.0"]}
    plan = plan_from_hf(hf)
    hub.requests.clear()

    def appear(request):
        if request.url.path == ms.base:
            hub.fail = None
            hub.exists = True
            return httpx.Response(404, json={"Code": 10010205001, "Success": False})

    hub.fail = appear
    with pytest.raises(ValueError, match="不允许创建"):
        Executor(hf, ms, plan, options=TargetOptions(create_private=True)).run()
    assert all(r.url.host == "ms.test" and r.method == "GET" for r in hub.requests)
