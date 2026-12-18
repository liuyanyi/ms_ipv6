"""Create-only Smart HTTP branch initialization, from CLI through reconciliation."""

import base64
import io
import json
from argparse import Namespace

import httpx
import pytest
from rich.console import Console

from ms_io.console import show_preview
from ms_io.guidance import NextSteps
from ms_io.sync.attributes import ATTRIBUTES
from ms_io.sync.execute import Executor
from ms_io.sync.git_refs import EMPTY_COMMIT, _create_request
from ms_io.sync.model import LOCK, STATE
from ms_io.sync.preview import preview
from ms_io.sync.snapshot import TargetOptions, plan_from_hf

from .hub import SOURCE, SOURCE_SHA, TARGET, sha


def packet(line):
    return f"{len(line) + 4:04x}".encode() + line


class GitPeer:
    """The normal REST peer still handles model metadata and file commits."""

    def __init__(self, hub):
        self.hub = hub
        self.name = "gpu/测试"
        self.capabilities = b"report-status report-status-v2 object-format=sha1"
        self.error = None
        self.pushes = 0
        self.reads = 0
        self.listing = {"Files": None, "LatestCommitter": {"ShortId": EMPTY_COMMIT[:8]}}
        self.aborted = {}

    def __call__(self, req):
        if req.url.path.endswith("/commit/" + self.name):
            msg = json.loads(req.content)["commit_message"]
            if msg.startswith("ms-io abort ") and set(self.hub.files(self.name)) == {
                LOCK
            }:
                parent = self.hub.branches[self.name]
                tip = f"{len(self.hub.history) + 1:040x}"
                self.aborted[tip] = {
                    "Files": None,
                    "LatestCommitter": {
                        "ShortId": tip[:8],
                        "ParentIds": [parent],
                        "Message": msg,
                    },
                }
        if req.url.path.endswith("/repo/files") and (
            req.url.params["Revision"] == EMPTY_COMMIT
            or req.url.params["Revision"] in self.aborted
        ):
            assert not req.url.params.get("Root")
            return httpx.Response(
                200,
                json={
                    "Data": self.aborted.get(req.url.params["Revision"], self.listing)
                },
            )
        if ".git/" not in req.url.path:
            return None
        assert req.url.host == "ms.test" and "cookie" not in req.headers
        assert (
            req.headers["Authorization"]
            == "Basic " + base64.b64encode(b"oauth2:ms-secret").decode()
        )
        if req.method == "GET":
            assert req.url.path == "/test/copy.git/info/refs"
            service = req.url.params["service"]
            assert service in ("git-upload-pack", "git-receive-pack")
            push = service == "git-receive-pack"
            if not push:
                self.reads += 1
            if (self.error == "late-ref" and push) or (
                self.error == "early-ref" and self.reads == 2
            ):
                self.hub.branches[self.name] = self.hub.head
            adv = packet(f"# service={service}\n".encode()) + b"0000"
            refs = [(f"refs/heads/{k}", v) for k, v in self.hub.branches.items()]
            refs.append(("refs/tags/release", next(iter(self.hub.branches.values()))))
            for index, (ref, oid) in enumerate(refs):
                raw = f"{oid} {ref}".encode()
                if index == 0:
                    raw += b"\0" + self.capabilities
                adv += packet(raw + b"\n")
            mime = f"application/x-{service}-advertisement"
            assert req.headers["Accept"] == mime
            return httpx.Response(
                200, headers={"content-type": mime}, content=adv + b"0000"
            )
        assert (
            req.method == "POST" and req.url.path == "/test/copy.git/git-receive-pack"
        )
        assert req.headers["Content-Type"] == "application/x-git-receive-pack-request"
        assert self.name not in self.hub.branches
        assert req.content == _create_request(self.name)
        self.pushes += 1
        assert self.pushes == 1
        if self.error == "redirect":
            return httpx.Response(
                307, headers={"Location": "https://redirect.test/upload"}
            )
        self.hub.history[EMPTY_COMMIT] = {}
        if self.error not in ("rejected", "no-ref"):
            self.hub.branches[self.name] = (
                self.hub.head if self.error == "wrong-tip" else EMPTY_COMMIT
            )
        if self.error == "visibility":
            self.hub.visibility = 5
        if self.error == "lost":
            raise httpx.ReadTimeout("secret")
        mime = "application/x-git-receive-pack-result"
        ok = packet(b"unpack ok\n") + packet(
            b"ok refs/heads/" + self.name.encode() + b"\n"
        )
        reply = {
            "rejected": packet(b"unpack ok\n")
            + packet(b"ng refs/heads/test secret\n")
            + b"0000",
            "truncated": ok,
            "extra": ok + b"0000" + b"0000",
            "wrong-ref": ok.replace(self.name.encode(), b"X" * len(self.name.encode()))
            + b"0000",
            "oversized": b"x" * 65537,
        }.get(self.error, ok + b"0000")
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html" if self.error == "html" else mime},
            content=reply,
        )


@pytest.fixture
def target(peer, cli, tmp_path, monkeypatch):
    hub, _ = peer
    # Existing master files and controls must never be used to seed a new branch.
    hub.update({"private-note.txt": b"keep", STATE: b"foreign", LOCK: b"busy master"})
    hub.hf_metadata = {"cardData": {"license": "apache-2.0"}}
    path = str(tmp_path / "plan.json")
    cli("sync", "plan", SOURCE, "-o", path)
    hub.requests.clear()
    monkeypatch.setattr("ms_io.sync.ms.GIT_REF_SITES", {"https://ms.test"})
    git = GitPeer(hub)
    hub.fail = git
    return git, (path, TARGET, "--target-revision", git.name)


def test_explicit_branch_preview_create_status_replay_and_render(
    target, cli, monkeypatch
):
    git, args = target
    hub = git.hub
    master = hub.head
    for flags in (("--resume",), ("--resume", "--dry-run"), ("--abort",)):
        cli("sync", *args, *flags, exit_code=1)
    missing = json.loads(cli("sync", "status", *args, exit_code=2))
    assert (
        not missing["branch_exists"]
        and missing["commit"] is None
        and not missing["lock"]
    )
    assert missing["target"]["visibility"] == "private" and len(missing["missing"]) == 4
    review = json.loads(cli("sync", *args, "--dry-run"))
    assert review["ready"] and review["create_branch"] and not review["create_private"]
    assert review["target"]["commit"] is None and review["summary"]["create"] == 4
    assert git.name not in hub.branches
    assert all(
        r.method == "GET"
        and r.url.host == "ms.test"
        and r.url.params.get("service") != "git-receive-pack"
        and not r.url.path.endswith("/repo/files")
        for r in hub.requests
    )
    with monkeypatch.context() as env:
        buf = io.StringIO()
        out = Console(
            file=buf, width=100, force_terminal=True, color_system=None, markup=False
        )
        env.setattr("ms_io.console.console", lambda: out)
        env.setattr("ms_io.guidance.console", lambda **kw: out)
        show_preview(review, verbose=True)
        assert "待新建 MS 分支" in buf.getvalue() and git.name in buf.getvalue()
        hints = NextSteps(Namespace(target_revision=git.name))
        hints.report(missing)
        assert "目标分支不存在" in buf.getvalue()
    hub.requests.clear()
    result = json.loads(cli("sync", *args))
    hints.report(result)
    assert "已新建独立 MS 分支" in buf.getvalue()
    assert result["branch_created"] and result["completed"] and git.pushes == 1
    assert result["target"]["branch"] == git.name and hub.head == master
    assert "private-note.txt" not in hub.files(git.name) and LOCK not in hub.files(
        git.name
    )
    assert (
        json.loads(hub.files(git.name)[STATE])["binding"]["target"]["commit"]
        == EMPTY_COMMIT
    )
    posts = [r for r in hub.requests if r.method == "POST"]
    assert posts[0].url.path.endswith("/git-receive-pack")
    assert all(
        r.url.path.endswith("/commit/" + git.name) or "/info/lfs/" in r.url.path
        for r in posts[1:]
    )
    hub.requests.clear()
    for cmd in (
        ("sync", "status", *args),
        ("sync", *args, "--dry-run"),
        ("sync", *args),
    ):
        repeat = json.loads(cli(*cmd))
        assert repeat.get("commit", result["commit"]) == result["commit"]
        assert not repeat.get("branch_created") and not repeat.get("create_branch")
        assert repeat.get("completed") or repeat.get("replay")
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
    assert git.pushes == 1 and hub.head == master


def test_new_private_model_can_start_with_independent_branch(target, cli):
    git, args = target
    hub = git.hub
    hub.exists = False
    hub.update({"README.md": b"automatic"})
    master = hub.head
    error = cli("sync", *args, exit_code=1, capture=True)
    assert "--create-private" in error.err and "--dry-run" in error.err
    cli("sync", *args, "--create-private", "--license", "../x", exit_code=1)
    preview = json.loads(cli("sync", *args, "--dry-run", "--create-private"))
    assert preview["create_branch"] and preview["create_private"]
    assert preview["license"] == "Apache-2.0" and preview["target"]["commit"] is None
    assert not hub.exists and all(r.method == "GET" for r in hub.requests)
    hub.requests.clear()
    done = json.loads(cli("sync", *args, "--create-private"))
    assert (
        done["branch_created"]
        and done["completed"]
        and hub.exists
        and hub.head == master
    )
    assert "README.md" not in hub.files(git.name)
    assert [r.url.path for r in hub.requests if r.method == "POST"][:2] == [
        "/api/v1/models",
        "/test/copy.git/git-receive-pack",
    ]
    assert sum(r.url.path == "/api/v1/models/test/copy" for r in hub.requests[:2]) == 2


def test_budget_can_stop_after_creating_branch_before_first_model_commit(
    target, cli, tmp_path
):
    git, args = target
    plan = str(tmp_path / "config.json")
    cli("sync", "plan", SOURCE, "--allow-pattern", "LICENSE", "-o", plan)
    git.hub.requests.clear()
    args = (plan, *args[1:])
    failure = cli("sync", *args, "--transfer-budget", "0", exit_code=1, capture=True)
    partial = json.loads(failure.err.splitlines()[0])
    assert partial["branch_created"] and partial["incomplete"]
    assert not partial["commit_count"] and not partial["read_bytes"]
    assert "已保留本次新建的 MS 分支" in failure.err
    assert git.hub.branches[git.name] == EMPTY_COMMIT and not git.hub.commits
    assert all(r.url.host == "ms.test" for r in git.hub.requests)
    retry = json.loads(cli("sync", *args))
    assert retry["completed"] and not retry["branch_created"] and git.pushes == 1


def test_branch_creation_respects_private_guard_and_required_batch_consent(
    target, cli, monkeypatch
):
    git, args = target
    git.hub.visibility = 5
    cli("sync", *args, "--create-private", exit_code=1)
    git.hub.visibility = 1
    monkeypatch.setattr("ms_io.sync.plan.MAX_ACTIONS", 3)
    preview = json.loads(cli("sync", *args, "--dry-run", exit_code=2))
    assert preview["needs_allow_batches"] and preview["create_branch"]
    cli("sync", *args, exit_code=1)
    cli("sync", *args, "--overwrite-path", "missing", exit_code=1)
    assert not git.pushes and all(r.method == "GET" for r in git.hub.requests)
    cli("sync", *args, "--allow-batches", "--transfer-budget", "0", exit_code=1)
    lock = json.loads(git.hub.files(git.name)[LOCK])
    assert lock["binding"]["target"]["commit"] == EMPTY_COMMIT
    resume = ("sync", *args, "--resume", "--run-id", lock["run_id"])
    plan = json.loads(cli(*resume, "--dry-run"))
    assert (
        not plan["create_branch"] and plan["resume"] and plan["committed_batches"] == 0
    )
    done = json.loads(cli(*resume))
    assert done["completed"] and not done["branch_created"] and git.pushes == 1


@pytest.mark.parametrize(
    "name",
    ["release", "HEAD", "@", "refs/heads/new", "a" * 40, "master/nested", "a" * 256],
)
def test_collision_or_bad_branch_never_pushes(target, cli, name):
    git, args = target
    cli("sync", *args[:-1], name, exit_code=1)
    assert not git.pushes and all(r.method == "GET" for r in git.hub.requests)


@pytest.mark.parametrize(
    "fault",
    [
        "early-ref",
        "late-ref",
        "rejected",
        "truncated",
        "extra",
        "wrong-ref",
        "oversized",
        "html",
        "redirect",
        "wrong-tip",
        "lost",
        "no-ref",
        "visibility",
    ],
)
def test_ref_race_or_unconfirmed_creation_never_publishes_content(target, cli, fault):
    git, args = target
    git.error = fault
    old = git.hub.head
    failed = cli("sync", *args, exit_code=1, capture=True)
    assert "secret" not in failed.err and "secret" not in failed.out
    assert git.pushes == (0 if fault in ("early-ref", "late-ref") else 1)
    assert not git.hub.commits and git.hub.head == old and not git.hub.blobs
    assert all(
        r.url.host == "ms.test"
        and (r.method == "GET" or r.url.path.endswith("/git-receive-pack"))
        for r in git.hub.requests
    )
    if fault == "lost":
        # Ambiguous acknowledgment is not an automatic retry. Re-observation
        # confirms the existing empty branch on a separate explicit start.
        assert "status" in failed.err
        confirmed = json.loads(cli("sync", *args))
        assert (
            confirmed["completed"]
            and not confirmed["branch_created"]
            and git.pushes == 1
        )


@pytest.mark.parametrize(
    "capabilities", [b"report-status-v2", b"report-status object-format=sha256"]
)
def test_branch_push_requires_supported_server(target, cli, capabilities):
    git, args = target
    git.capabilities = capabilities
    cli("sync", *args, exit_code=1)
    assert not git.pushes and not git.hub.commits


@pytest.mark.parametrize(
    "changes",
    [
        {"Files": [{"Path": "file"}]},
        {"LatestCommitter": None},
        {"LatestCommitter": {"ShortId": "deadbeef"}},
        {"LatestCommitter": {"ShortId": EMPTY_COMMIT[:8], "Id": "f" * 40}},
        {"HasMore": True},
        {"TotalCount": 1},
    ],
)
def test_server_must_confirm_empty_root_and_tip(target, cli, changes):
    git, args = target
    git.listing.update(changes)
    cli("sync", *args, exit_code=1)
    assert git.pushes == 1 and not git.hub.commits
    assert all(r.url.host == "ms.test" for r in git.hub.requests)


def test_missing_default_branch_cannot_trigger_creation(target, cli):
    git, args = target
    hub = git.hub
    hub.branches = {"development": hub.head}
    cli("sync", *args[:2], exit_code=1)
    cli("sync", *args, exit_code=1)
    assert not git.pushes and not hub.commits


@pytest.mark.parametrize("git_first", [False, True])
@pytest.mark.parametrize(
    "suffix", [b"", b'\n"/vocab.json" filter=lfs diff=lfs merge=lfs -text']
)
def test_first_lfs_template_is_bound_to_publication_and_resume(
    target, peer, monkeypatch, git_first, suffix
):
    git, _ = target
    hub, client = peer
    hf, ms = hub.connect(client)
    options = TargetOptions(branch=git.name)
    hub.hf[SOURCE_SHA]["vocab.json"] = b"x" * 65537
    if git_first:
        first = plan_from_hf(hf, allow=["LICENSE"])
        assert Executor(hf, ms, first, options=options).run()["branch_created"]
        assert ATTRIBUTES not in hub.files(git.name)

    template = b"*.bin filter=lfs diff=lfs merge=lfs -text"
    monkeypatch.setattr("ms_io.sync.attributes.INITIAL_SIZE", len(template))
    monkeypatch.setattr("ms_io.sync.attributes.INITIAL_SHA256", sha(template))
    commit = ms.commit

    def register(branch, actions, message):
        result = commit(branch, actions, message)
        if message.startswith("ms-io batch"):
            tip = hub.branches[branch]
            hub.history[tip][ATTRIBUTES] = (template + suffix, tip, False)
        return result

    def stop():
        raise KeyboardInterrupt

    monkeypatch.setattr(ms, "commit", register)
    plan = plan_from_hf(hf, allow=["vocab.json"])
    runner = Executor(hf, ms, plan, options=options)
    monkeypatch.setattr(runner, "_verify", stop)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    lock = json.loads(hub.files(git.name)[LOCK])
    assert lock["completed"] == 1
    if git_first:
        assert lock["binding"]["policy"]["allow_lfs_attributes"]
    hub.requests.clear()
    resume = {"resume": True, "expected_run_id": lock["run_id"]}
    report = preview(ms, plan, options, **resume)
    assert report["ready"] and not report["create_branch"]
    assert any(ATTRIBUTES in w for w in report["warnings"]) == bool(suffix)
    assert all(
        r.method == "GET" and r.url.params.get("FilePath") != ATTRIBUTES
        for r in hub.requests
    )
    for recovery in (resume, {}):
        hub.requests.clear()
        done = Executor(hf, ms, plan, options=options).run(**recovery)
        assert (
            done["completed"] and not done["branch_created"] and not done["read_bytes"]
        )
        assert not done["lock"] and git.pushes == 1
        assert sum(
            r.url.params.get("FilePath") == ATTRIBUTES for r in hub.requests
        ) == bool(suffix)
        if git_first:
            assert hub.files(git.name)["LICENSE"] == hub.hf[SOURCE_SHA]["LICENSE"]


@pytest.mark.parametrize(
    "fault",
    [
        "in-scope",
        "unrelated",
        "wrong-template",
        "wrong-path",
        "git-only",
        "lfs",
        "unknown",
    ],
)
def test_first_lfs_template_does_not_hide_other_changes(
    target, peer, monkeypatch, fault
):
    git, _ = target
    hub, client = peer
    hf, ms = hub.connect(client)
    template = b"*.bin filter=lfs diff=lfs merge=lfs -text"
    monkeypatch.setattr("ms_io.sync.attributes.INITIAL_SIZE", len(template))
    monkeypatch.setattr("ms_io.sync.attributes.INITIAL_SHA256", sha(template))
    commit = ms.commit

    def register(branch, actions, message):
        result = commit(branch, actions, message)
        if message.startswith("ms-io batch"):
            tip = hub.branches[branch]
            data = template
            if fault == "wrong-template":
                data = template.replace(b"bin", b"xyz")
            if fault == "wrong-path":
                data += b'\n"/b.bin" filter=lfs diff=lfs merge=lfs -text'
            if fault == "unrelated":
                hub.history[tip]["other"] = (b"surprise", tip, False)
            if fault == "unknown":
                hub.no_digest.add(ATTRIBUTES)
            hub.history[tip][ATTRIBUTES] = (data, tip, fault == "lfs")
        return result

    monkeypatch.setattr(ms, "commit", register)
    allow = {"in-scope": None, "git-only": ["LICENSE"]}.get(fault, ["a.bin"])
    plan = plan_from_hf(hf, allow=allow)
    options = TargetOptions(branch=git.name)
    with pytest.raises(ValueError, match="gitattributes"):
        Executor(hf, ms, plan, options=options).run()
    files = hub.files(git.name)
    assert STATE not in files and LOCK in files
    with pytest.raises(ValueError, match="gitattributes|范围外"):
        Executor(hf, ms, plan, options=options).run(resume=True)
    assert STATE not in hub.files(git.name) and git.pushes == 1


@pytest.mark.parametrize("lost", [False, True])
def test_abort_keeps_created_branch_and_never_recreates_it(target, cli, lost):
    git, args = target
    master = git.hub.head
    cli("sync", *args, "--transfer-budget", "0", exit_code=1)
    lock = json.loads(git.hub.files(git.name)[LOCK])
    if lost:
        git.hub.lose.add("abort")
    stopped = json.loads(cli("sync", *args, "--abort", "--run-id", lock["run_id"]))
    assert stopped["aborted"] and git.hub.branches[git.name] == stopped["commit"]
    assert stopped["commit"] in git.aborted
    assert not git.hub.files(git.name) and git.hub.head == master
    git.hub.requests.clear()
    info = json.loads(cli("sync", "status", *args, exit_code=2))
    assert info["branch_exists"] and not info["lock"]
    assert not json.loads(cli("sync", *args, "--dry-run"))["create_branch"]
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in git.hub.requests)
    result = json.loads(cli("sync", *args))
    assert result["completed"] and not result["branch_created"] and git.pushes == 1


def test_implicit_and_explicit_new_repo_master_keep_default_initialization(target, cli):
    git, args = target
    hub = git.hub
    hub.exists = False
    for flags in ((), ("--dry-run",)):
        failed = cli(
            "sync",
            *args[:-1],
            "master/other",
            *flags,
            "--create-private",
            exit_code=1,
            capture=True,
        )
        assert "master" in failed.err and "冲突" in failed.err
    for flags in ((), ("--target-revision", "master")):
        report = json.loads(
            cli("sync", *args[:2], *flags, "--dry-run", "--create-private")
        )
        assert report["create_private"] and not report["create_branch"]
        assert report["target"]["branch"] == "master"
        assert report["target"]["commit"] is None
    assert not hub.exists and not git.pushes
    assert all(r.method == "GET" for r in hub.requests)


def test_existing_repo_forbidden_does_not_mean_missing_branch(target, cli):
    git, args = target
    git.hub.unauthorized = True
    for flags in ((), ("--create-private",), ("--dry-run",)):
        cli("sync", *args, *flags, exit_code=1)
    assert not git.pushes and not git.hub.commits
    assert all(
        r.method == "GET" and r.url.path == "/api/v1/models/test/copy"
        for r in git.hub.requests
    )


@pytest.mark.parametrize(
    "fault",
    [
        "no-files",
        "truncated",
        "different-tip",
        "different-full-tip",
        "not-abort",
        "two-parents",
        "truncated-parent",
        "parent-loop",
        "parent-has-files",
        "parent-missing-lock",
        "stale-lock",
        "other-plan",
        "other-branch",
        "other-repo",
        "other-site",
        "published",
        "legacy",
    ],
)
def test_null_root_needs_exact_abort_and_only_own_parent_lock(target, cli, fault):
    git, args = target
    hub = git.hub
    cli("sync", *args, "--transfer-budget", "0", exit_code=1)
    parent = hub.branches[git.name]
    lock = json.loads(hub.files(git.name)[LOCK])
    tip = json.loads(cli("sync", *args, "--abort"))["commit"]
    listing = git.aborted[tip]
    latest = listing["LatestCommitter"]
    if fault == "no-files":
        del listing["Files"]
    elif fault == "truncated":
        listing["NextPageToken"] = "more"
    elif fault == "different-tip":
        latest["ShortId"] = "deadbeef"
    elif fault == "different-full-tip":
        latest["Id"] = "d" * 40
    elif fault == "not-abort":
        latest["Message"] = "other"
    elif fault == "two-parents":
        latest["ParentIds"].append(hub.head)
    elif fault == "truncated-parent":
        latest["ParentIds"] = [parent[:8]]
    elif fault == "parent-loop":
        latest["ParentIds"] = [tip]
    elif fault == "parent-has-files":
        hub.history[parent]["other"] = (b"x", parent, False)
    elif fault == "parent-missing-lock":
        del hub.history[parent][LOCK]
    elif fault == "stale-lock":
        hub.history[parent][LOCK] = (hub.history[parent][LOCK][0], hub.head, False)
    elif fault == "other-plan":
        latest["Message"] = "ms-io abort " + "a" * 64
    else:
        from ms_io.plans import canonical

        if fault == "legacy":
            del lock["binding"]
        elif fault == "published":
            lock["completed"] = 1
        else:
            key, value = {
                "other-branch": ("branch", "master"),
                "other-repo": ("uri", "ms://test/other"),
                "other-site": ("site", "https://other.test"),
            }[fault]
            lock["binding"]["target"][key] = value
        hub.history[parent][LOCK] = (canonical(lock), parent, False)
    hub.requests.clear()
    cli("sync", "status", *args, exit_code=1)
    cli("sync", *args, exit_code=1)
    assert all(r.method == "GET" and r.url.host == "ms.test" for r in hub.requests)
