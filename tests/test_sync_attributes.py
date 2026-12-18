"""ModelScope may register individual LFS paths in an out-of-scope attributes file."""

import json

import pytest

from ms_io.sync.attributes import ATTRIBUTES, check_append, is_initial_template
from ms_io.sync.execute import Executor
from ms_io.sync.model import LOCK, STATE, File
from ms_io.sync.plan import validate_plan
from ms_io.sync.preview import preview
from ms_io.sync.snapshot import TargetOptions, plan_from_hf, plan_from_sites

from .hub import SOURCE_SHA

ORIGINAL = b"*.bin filter=lfs diff=lfs merge=lfs -text"
RULE = b'\n"/vocab.json" filter=lfs diff=lfs merge=lfs -text'


def test_initial_rules_match_observed_provider_digest_without_raw_read(peer):
    hub, client = peer
    _, ms = hub.connect(client)
    template = File(
        2835,
        "65d2ec85b10990104f16b6ee6a67d96e3f3727237964007a9a501dd5ac559e14",
        "git",
        "ms",
    )
    assert is_initial_template(template)
    check_append(ms, hub.head, None, hub.head, template, {"a.safetensors"})
    with pytest.raises(ValueError, match="gitattributes"):
        check_append(ms, hub.head, None, hub.head, template, set())
    assert not hub.requests


def attributes_peer(peer, monkeypatch, new=ORIGINAL + RULE, *, unrelated=False):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {"vocab.json": b"a" * 65537}
    hub.update({ATTRIBUTES: ORIGINAL})
    commit = ms.commit

    def append(branch, actions, message):
        out = commit(branch, actions, message)
        if message.startswith("ms-io batch"):
            data = hub.history[hub.head]
            data[ATTRIBUTES] = (new, hub.head, False)
            if unrelated:
                data["other.txt"] = (b"other", hub.head, False)
        return out

    monkeypatch.setattr(ms, "commit", append)
    return hf, ms, hub


def test_default_append_excludes_in_scope_files_and_preserves_old_policy(
    peer, monkeypatch
):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    assert "allow_lfs_attributes" not in plan_from_sites(hf, ms)["policy"]
    with pytest.raises(ValueError, match="gitattributes"):
        plan_from_sites(hf, ms, allow_lfs_attributes=True)
    plan = plan_from_sites(hf, ms, allow=["vocab.json"], allow_lfs_attributes=False)
    approved = plan_from_sites(hf, ms, allow=["vocab.json"])
    assert approved["policy"]["allow_lfs_attributes"] is True
    assert "allow_lfs_attributes" not in validate_plan(plan)["policy"]
    assert plan["plan_id"] != approved["plan_id"]
    with pytest.raises(ValueError, match="gitattributes"):
        Executor(hf, ms, plan).run()
    assert STATE not in hub.files() and LOCK in hub.files()


def test_auto_append_requires_an_existing_verifiable_attributes_file(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    hub.no_digest.add(ATTRIBUTES)
    plan = plan_from_sites(hf, ms, allow=["vocab.json"])
    assert "allow_lfs_attributes" not in plan["policy"]
    hub.update({ATTRIBUTES: None})
    assert (
        "allow_lfs_attributes"
        not in plan_from_sites(hf, ms, allow=["vocab.json"])["policy"]
    )


def test_single_append_checked_once_per_attempt_including_replay(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    plan = plan_from_sites(hf, ms, ignore=[ATTRIBUTES])
    runner = Executor(hf, ms, plan)
    for count in (3, 0):
        hub.requests.clear()
        result = runner.run()
        assert result["verified"] and result["commit_count"] == count
        reads = [
            req.url.params["Revision"]
            for req in hub.requests
            if req.url.params.get("FilePath") == ATTRIBUTES
        ]
        assert len(reads) == 2 and len(set(reads)) == 2
        if count:
            assert reads[1] == result["content_commit"]
        else:
            assert reads == [plan["target"]["commit"], result["commit"]]


def test_preview_never_reads_attributes_even_when_replay_would(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    plan = plan_from_hf(hf, ignore=[ATTRIBUTES])
    for replay in (False, True):
        hub.requests.clear()
        result = preview(ms, plan, TargetOptions())
        assert result["ready"] and result["replay"] == replay
        assert result["summary"]["required_read_bytes"] == (0 if replay else 65537)
        assert result["summary"]["pending_lfs_bytes"] == 0
        assert all(
            r.method == "GET"
            and r.url.host == "ms.test"
            and r.url.params.get("FilePath") != ATTRIBUTES
            for r in hub.requests
        )
        if not replay:
            assert Executor(hf, ms, plan).run()["completed"]


def test_exact_append_takeover_and_success_replay(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    plan = plan_from_sites(hf, ms, ignore=[ATTRIBUTES])
    assert validate_plan(plan)["policy"]["allow_lfs_attributes"] is True
    runner = Executor(hf, ms, plan)

    def stop():
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_verify", stop)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert hub.files()[ATTRIBUTES] == ORIGINAL + RULE
    lock = json.loads(hub.files()[LOCK])
    assert lock["completed"] == 1
    hub.requests.clear()
    review = preview(
        ms, plan, TargetOptions(), resume=True, expected_run_id=lock["run_id"]
    )
    assert review["summary"]["batches"] == review["summary"]["read_upper_bytes"] == 0
    assert any(ATTRIBUTES in item for item in review["warnings"])
    assert all(
        r.method == "GET" and r.url.params.get("FilePath") != ATTRIBUTES
        for r in hub.requests
    )
    assert lock == json.loads(hub.files()[LOCK])
    report = Executor(hf, ms, plan).run(resume=True, expected_run_id=lock["run_id"])
    assert report["verified"] and report["read_bytes"] == 0
    assert sum(r.url.params.get("FilePath") == ATTRIBUTES for r in hub.requests) == 2
    replay = Executor(hf, ms, plan).run()
    assert replay["verified"] and replay["commit_bytes"] == 0


@pytest.mark.parametrize(
    "new,unrelated",
    [
        (b"changed" + RULE, False),
        (ORIGINAL + RULE + RULE, False),
        (ORIGINAL + RULE.replace(b"vocab.json", b"*.json"), False),
        (ORIGINAL + RULE.replace(b"vocab.json", b"outside.txt"), False),
        (ORIGINAL + RULE.replace(b"-text", b"text"), False),
        (ORIGINAL + RULE + b"\nother", False),
        (ORIGINAL + RULE, True),
    ],
)
def test_attributes_never_masks_unplanned_mutation(peer, monkeypatch, new, unrelated):
    hf, ms, hub = attributes_peer(peer, monkeypatch, new, unrelated=unrelated)
    plan = plan_from_sites(hf, ms, allow=["vocab.json"])
    with pytest.raises(ValueError, match="gitattributes"):
        Executor(hf, ms, plan).run()
    assert STATE not in hub.files()
    lock = json.loads(hub.files()[LOCK])
    with pytest.raises(ValueError, match="gitattributes|范围外"):
        Executor(hf, ms, plan).run(resume=True, expected_run_id=lock["run_id"])
