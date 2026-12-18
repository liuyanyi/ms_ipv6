"""Branch discovery, publication checks and timing with no network access."""

import base64
import hashlib
import json
import zlib

import httpx
import pytest

from ms_io.sync.execute import Executor
from ms_io.sync.git_refs import ADVERTISEMENT, EMPTY_COMMIT, GitRefs, _create_request
from ms_io.sync.http import RemoteError
from ms_io.sync.model import LOCK
from ms_io.sync.ms import ModelScope
from ms_io.sync.snapshot import inspect_target, plan_from_sites

from .hub import SOURCE_SHA, TARGET


def packet(line):
    return f"{len(line) + 4:04x}".encode() + line


SERVICE = packet(b"# service=git-upload-pack\n") + b"0000"
HEAD = packet(b"a" * 40 + b" HEAD\0multi_ack symref=HEAD:refs/heads/master\n")
MASTER = packet(b"b" * 40 + b" refs/heads/master\n")


def advertisement(data):
    return httpx.Response(200, content=data, headers={"Content-Type": ADVERTISEMENT})


def test_anonymous_default_site_reads_exact_git_branch(monkeypatch):
    monkeypatch.delenv("MODELSCOPE_API_TOKEN", raising=False)
    monkeypatch.delenv("MODELSCOPE_ENDPOINT", raising=False)
    branch = "dev/样本"
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.url.host == "modelscope.cn" and req.method == "GET"
        assert "authorization" not in req.headers and "cookie" not in req.headers
        if req.url.path == "/api/v1/models/test/copy":
            return httpx.Response(
                200, json={"Data": {"Visibility": 5, "DefaultBranch": branch}}
            )
        assert req.url.path == "/test/copy.git/info/refs"
        # No trailing LF is also legal. Neither HEAD nor a same-name tag is a branch.
        return advertisement(
            packet(b"# service=git-upload-pack")
            + b"0000"
            + HEAD
            + packet(b"b" * 40 + b" refs/heads/" + branch.encode())
            + packet(b"c" * 40 + b" refs/tags/" + branch.encode())
            + b"0000"
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        head = ModelScope(client, TARGET).head()
    assert head.branch == branch and head.visibility == "public"
    assert head.commit == "b" * 40 and len(calls) == 2


def use_git(hub, monkeypatch, respond):
    """The mock site mimics MS China and deliberately rejects REST head reads."""
    monkeypatch.setattr("ms_io.sync.ms.GIT_REF_SITES", {"https://ms.test"})

    def intercept(req):
        assert req.url.path != "/api/v1/login"
        assert not req.url.path.endswith("/revisions")
        if req.url.path == "/test/copy.git/info/refs":
            assert req.url.host == "ms.test" and req.method == "GET"
            assert dict(req.url.params) == {"service": "git-upload-pack"}
            assert (
                req.headers["Authorization"]
                == "Basic " + base64.b64encode(b"oauth2:ms-secret").decode()
            )
            assert "cookie" not in req.headers
            return respond()

    hub.fail = intercept


def test_ms_git_lists_only_complete_branch_refs(peer, cli, monkeypatch):
    hub, _ = peer
    extra = packet(b"c" * 40 + b" refs/heads/gpu/a\n")
    tag = packet(b"e" * 40 + b" refs/tags/gpu/a\n")
    use_git(
        hub,
        monkeypatch,
        lambda: advertisement(SERVICE + HEAD + MASTER + extra + tag + b"0000"),
    )
    assert json.loads(cli("branches", TARGET))["branches"] == [
        {"name": "gpu/a", "commit": "c" * 40},
        {"name": "master", "commit": "b" * 40},
    ]
    assert len(hub.requests) == 1


def current(hub):
    return advertisement(
        SERVICE + HEAD + packet(hub.head.encode() + b" refs/heads/master\n") + b"0000"
    )


def test_fresh_branch_used_for_plan_guards_lost_replies_and_status(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.lose = {"lock", "batch", "verified"}
    use_git(hub, monkeypatch, lambda: current(hub))
    trace = []
    ms.trace = trace.append
    plan = plan_from_sites(hf, ms)
    assert plan["target"]["commit"] == hub.head
    assert len(trace) == sum(r.url.host == "ms.test" for r in hub.requests)
    assert "secret" not in str(trace) and hub.head not in str(trace)
    result = Executor(hf, ms, plan).run()
    assert len(hub.commits) == result["commit_polls"] == 3
    assert result["commit_stale_polls"] == result["commit_sleep_seconds"] == 0
    assert result["verified"] and result["baseline_recorded"]
    hub.requests.clear()
    assert inspect_target(ms, plan)["verified"]
    assert Executor(hf, ms, plan).run()["commit"] == hub.head
    assert all(r.method == "GET" for r in hub.requests)


@pytest.mark.parametrize(
    "data",
    [
        b"# service=git-upload-pack\n0000" + HEAD + MASTER + b"0000",
        SERVICE + HEAD + MASTER,  # Missing final flush
        SERVICE + HEAD + MASTER + b"0000" + MASTER,
        SERVICE + HEAD + MASTER + MASTER + b"0000",
        SERVICE + HEAD + packet(b"b" * 40 + b" refs/tags/master") + b"0000",
        SERVICE + HEAD + packet(b"b" * 40 + b" refs/heads/master-old") + b"0000",
        SERVICE + HEAD + packet(b"0" * 40 + b" refs/heads/master") + b"0000",
        SERVICE + HEAD + packet(b"abcd refs/heads/master") + b"0000",
        SERVICE + HEAD + MASTER + b"fffftruncated",
        SERVICE + HEAD + MASTER + b"xyz",
        SERVICE + HEAD + MASTER + b"0001",
        SERVICE + HEAD + MASTER + b"0000" + b"0000",
    ],
)
def test_bad_git_advertisement_never_falls_back_to_stale_rest(peer, monkeypatch, data):
    hub, client = peer
    _, ms = hub.connect(client)
    use_git(hub, monkeypatch, lambda: advertisement(data))
    with pytest.raises(ValueError, match="Git|分支"):
        ms.head("master")


def test_ref_response_rejects_redirects_auth_failure_html_and_oversize(
    peer, monkeypatch
):
    hub, client = peer
    _, ms = hub.connect(client)
    for response in (
        httpx.Response(302, headers={"location": "https://other.test/secret"}),
        httpx.Response(403, content=b"secret"),
        httpx.Response(200, text="secret"),
    ):
        use_git(hub, monkeypatch, lambda response=response: response)
        with pytest.raises(ValueError) as error:
            ms.head()
        assert "secret" not in str(error.value)
    assert all(req.url.host == "ms.test" for req in hub.requests)
    monkeypatch.setattr("ms_io.sync.git_refs.MAX_REF_BYTES", 32)
    use_git(hub, monkeypatch, lambda: current(hub))
    with pytest.raises(ValueError, match="过大"):
        ms.head()


def test_permission_change_stops_before_git_and_unexpected_tip_stops_after_post(
    peer, monkeypatch
):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)

    def advance():
        if hub.commits:
            hub.update({"elsewhere": b"change"})
        return current(hub)

    use_git(hub, monkeypatch, advance)
    hub.unauthorized = True
    hub.requests.clear()
    with pytest.raises(RemoteError):
        Executor(hf, ms, plan).run()
    assert len(hub.requests) == 1 and not hub.commits
    hub.unauthorized = False
    with pytest.raises(ValueError, match="计划外分支头"):
        Executor(hf, ms, plan).run()
    assert len(hub.commits) == 1 and LOCK in hub.files()


class Clock:
    """Isolate the publishing loop from wall-clock scheduling."""

    def __init__(self):
        self.now = 0.0
        self.pauses = []

    def monotonic(self):
        return self.now

    def process_time(self):
        return 0.0

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


def test_delayed_branch_head_only_polls_metadata(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    stale = []
    reads = []
    clock = Clock()
    real_commit = ms.commit
    real_head = ms.head
    real_tree = ms.tree

    def commit(branch, actions, message):
        old = real_head(branch)
        result = real_commit(branch, actions, message)
        stale.extend([old] * 7)
        return result

    def head(*args, **kwargs):
        clock.now += 0.125
        return stale.pop() if stale else real_head(*args, **kwargs)

    def tree(commit):
        clock.now += 0.25
        reads.append(commit)
        return real_tree(commit)

    monkeypatch.setattr(ms, "commit", commit)
    monkeypatch.setattr(ms, "head", head)
    monkeypatch.setattr(ms, "tree", tree)
    monkeypatch.setattr("ms_io.sync.execute.time", clock)
    result = Executor(hf, ms, plan).run()
    assert result["verified"] and result["commit_polls"] == 24
    assert result["commit_stale_polls"] == len(clock.pauses) == 21
    assert len(reads) == len(set(reads)) == 4 and max(clock.pauses) == 4
    assert clock.pauses == [0.5, 1, 2, 4, 4, 4, 4] * 3
    assert result["commit_sleep_seconds"] == 3 * 19.5
    assert result["commit_head_seconds"] == 24 * 0.125
    assert result["commit_reconcile_seconds"] == 3 * 0.25
    assert result["commit_wait_seconds"] == 62.25
    assert result["commit_count"] == 3
    assert result["preflight_seconds"] == 0.375
    assert result["commit_guard_seconds"] == 3 * 0.125
    assert result["verify_seconds"] == 0
    assert result["final_check_seconds"] == 0.125


def test_real_put_fallback_does_not_charge_lock_time_to_preparation(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {"vocab.json": b"v" * 65537}
    plan = plan_from_sites(hf, ms)
    clock = Clock()

    def delay(req):
        if "/commit/" in req.url.path:
            clock.now += 2
        if req.method == "PUT":
            assert LOCK in hub.files()
            clock.now += 1

    hub.fail = delay
    monkeypatch.setattr("ms_io.sync.execute.time", clock)
    monkeypatch.setattr("ms_io.sync.transfer.time", clock)
    result = Executor(hf, ms, plan).run()
    assert result["commit_count"] == 3
    assert result["commit_seconds"] == 6 and result["seconds"] == 7
    assert result["prepare_seconds"] == result["put_window_seconds"] == 1


def test_stale_tip_timeout_includes_backoff_without_resubmitting(peer, monkeypatch):
    hub, client = peer
    hf, ms = hub.connect(client)
    plan = plan_from_sites(hf, ms)
    original = ms.head()
    clock = Clock()
    monkeypatch.setattr("ms_io.sync.execute.time", clock)
    monkeypatch.setattr(ms, "head", lambda *_args, **_kwargs: original)
    runner = Executor(hf, ms, plan)
    with pytest.raises(ValueError, match="提交结果未确认"):
        runner.run()
    metrics = runner.transfer.metrics.report()
    assert metrics["commit_sleep_seconds"] == metrics["commit_wait_seconds"] == 35.5
    assert metrics["commit_polls"] == metrics["commit_stale_polls"] == 12
    assert len(hub.commits) == 1 and LOCK in hub.files()


@pytest.mark.parametrize("branch", ["gb202", "gpu/测试"])
def test_create_only_branch_pack(branch):
    """Independently unpack the exact command and two parentless bootstrap objects."""
    body = _create_request(branch)
    end = int(body[:4], 16)
    assert body[4:end] == (
        b"0" * 40
        + b" "
        + EMPTY_COMMIT.encode()
        + b" refs/heads/"
        + branch.encode()
        + b"\0 report-status\n"
    )
    assert body[end : end + 4] == b"0000"
    pack = body[end + 4 :]
    assert pack[:12] == b"PACK\0\0\0\2\0\0\0\2"
    assert hashlib.sha1(pack[:-20], usedforsecurity=False).digest() == pack[-20:]
    data = pack[12:-20]
    for kind, name, oid in (
        (1, "commit", "4098d44ef1dd9bf3f153ea86ba6a8a8197f9c726"),
        (2, "tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904"),
    ):
        b, data = data[0], data[1:]
        assert (b >> 4) & 7 == kind
        size, shift = b & 15, 4
        while b & 128:
            b, data = data[0], data[1:]
            size += (b & 127) << shift
            shift += 7
        inflater = zlib.decompressobj()
        raw = inflater.decompress(data)
        assert inflater.eof and len(raw) == size
        data = inflater.unused_data
        full = f"{name} {size}\0".encode() + raw
        assert hashlib.sha1(full, usedforsecurity=False).hexdigest() == oid
        assert b"parent " not in raw
        if name == "tree":
            assert raw == b""
    assert not data


def test_branch_prefix_and_empty_inventory_rejected():
    with pytest.raises(ValueError, match="清单"):
        GitRefs().check_new("x")
    with pytest.raises(ValueError, match="冲突"):
        GitRefs(branches={"x/y": "a" * 40}).check_new("x")


def test_branch_writes_require_a_verified_site_and_credentials(peer, monkeypatch):
    hub, client = peer
    _, ms = hub.connect(client)
    with pytest.raises(ValueError, match="站点"):
        ms.create_branch("gb202")
    monkeypatch.setattr("ms_io.sync.ms.GIT_REF_SITES", {ms.site})
    monkeypatch.delenv("MODELSCOPE_API_TOKEN")
    _, anonymous = hub.connect(client)
    with pytest.raises(ValueError, match="MODELSCOPE_API_TOKEN"):
        anonymous.create_branch("gb202")
    assert not hub.requests


def test_pending_branch_is_not_an_actual_head(peer, monkeypatch):
    hub, client = peer
    _, ms = hub.connect(client)
    use_git(hub, monkeypatch, lambda: current(hub))
    proposal = ms.branch_start("gb202")
    assert proposal.initial_head.commit == EMPTY_COMMIT and not proposal.new_repo
    with pytest.raises(ValueError, match="不存在"):
        ms.head("gb202")
    assert all(r.method == "GET" for r in hub.requests)
