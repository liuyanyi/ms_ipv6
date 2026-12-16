"""ModelScope may register individual LFS paths in an out-of-scope attributes file."""

import json

import pytest

from ms_io.sync.attributes import ATTRIBUTES
from ms_io.sync.execute import Executor
from ms_io.sync.model import LOCK, STATE
from ms_io.sync.plan import validate_plan
from ms_io.sync.snapshot import plan_from_sites

from .hub import SOURCE_SHA

ORIGINAL = b"*.bin filter=lfs diff=lfs merge=lfs -text"
RULE = b'\n"/vocab.json" filter=lfs diff=lfs merge=lfs -text'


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


def test_attributes_requires_review_and_out_of_scope(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    with pytest.raises(ValueError, match="gitattributes"):
        plan_from_sites(hf, ms, allow_lfs_attributes=True)
    plan = plan_from_sites(hf, ms, allow=["vocab.json"])
    approved = plan_from_sites(hf, ms, allow=["vocab.json"], allow_lfs_attributes=True)
    assert plan["plan_id"] != approved["plan_id"]
    with pytest.raises(ValueError, match="gitattributes"):
        Executor(hf, ms, plan).run(single_writer=True)
    assert STATE not in hub.files() and LOCK in hub.files()


def test_exact_append_takeover_and_success_replay(peer, monkeypatch):
    hf, ms, hub = attributes_peer(peer, monkeypatch)
    plan = plan_from_sites(hf, ms, ignore=[ATTRIBUTES], allow_lfs_attributes=True)
    assert validate_plan(plan)["policy"]["allow_lfs_attributes"] is True
    runner = Executor(hf, ms, plan)

    def stop():
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_verify", stop)
    with pytest.raises(KeyboardInterrupt):
        runner.run(single_writer=True)
    assert hub.files()[ATTRIBUTES] == ORIGINAL + RULE
    lock = json.loads(hub.files()[LOCK])
    assert lock["completed"] == 1
    report = Executor(hf, ms, plan).run(single_writer=True, take_over=lock["run_id"])
    assert report["verified"] and report["read_bytes"] == 0
    replay = Executor(hf, ms, plan).run(single_writer=True)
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
    plan = plan_from_sites(hf, ms, allow=["vocab.json"], allow_lfs_attributes=True)
    with pytest.raises(ValueError, match="gitattributes"):
        Executor(hf, ms, plan).run(single_writer=True)
    assert STATE not in hub.files()
    lock = json.loads(hub.files()[LOCK])
    with pytest.raises(ValueError, match="gitattributes|范围外"):
        Executor(hf, ms, plan).run(single_writer=True, take_over=lock["run_id"])


def test_delayed_branch_head_only_polls_metadata(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    stale = []
    polls = []
    reads = []
    real_commit = ms.commit
    real_head = ms.head
    real_tree = ms.tree

    def commit(branch, actions, message):
        old = real_head(branch)
        result = real_commit(branch, actions, message)
        stale.extend([old] * 7)
        return result

    def head(*args, **kwargs):
        return stale.pop() if stale else real_head(*args, **kwargs)

    def tree(commit):
        reads.append(commit)
        return real_tree(commit)

    monkeypatch.setattr(ms, "commit", commit)
    monkeypatch.setattr(ms, "head", head)
    monkeypatch.setattr(ms, "tree", tree)
    monkeypatch.setattr("ms_io.sync.execute.time.sleep", polls.append)
    result = Executor(hf, ms, plan).run(single_writer=True)
    assert result["verified"] and result["commit_polls"] == 24
    assert result["commit_wait_seconds"] >= 0
    assert len(polls) == 24 and len(reads) == 5
