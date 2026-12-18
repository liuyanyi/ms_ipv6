"""Branch discovery and publication through the CLI, with independent branch heads."""

import io
import json

import httpx
import pytest
from rich.console import Console

from ms_io.console import show_branches
from ms_io.plans import read_plan
from ms_io.sync.model import LOCK, STATE

from .hub import SOURCE, SOURCE_SHA, TARGET


def test_multi_revision_plan_pins_each_ref_and_never_contacts_ms(
    cli, peer, tmp_path, monkeypatch
):
    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    hub.hf[SOURCE_SHA] = {"README.md": b"intro"}
    hub.hf_branches = {"device/a": "b" * 40, "device_a": "c" * 40}
    for name, tip in hub.hf_branches.items():
        hub.hf[tip] = {name + ".bin": name.encode()}
    intro = cli("sync", "plan", SOURCE, "-o", "default.json")
    assert "ms-io branches" in intro
    hub.requests.clear()
    result = cli(
        "sync",
        "plan",
        SOURCE,
        "--revision",
        "main",
        "--revision",
        "device/a",
        "--revision",
        "device_a",
    )
    assert ".bin" not in result and "--target-revision" in result
    paths = list(tmp_path.glob("sync__test__model__*.json"))
    assert len(paths) == 3 and len(list(tmp_path.glob("*device_a__*.json"))) == 2
    refs = {}
    for path in paths:
        plan = read_plan(str(path))
        source = plan["source"]
        refs[source["revision"]] = source["commit"]
        assert path.name in result and "target" not in plan
        if source["revision"] == "device/a":
            hardware = path
            assert "device/a.bin" in cli("show", str(path))
    assert refs == {"main": SOURCE_SHA, **hub.hf_branches}
    assert len(hub.requests) == 6 and all(
        r.method == "GET" and r.url.host == "hf.test" and r.url.path.startswith("/api/")
        for r in hub.requests
    )
    review = json.loads(cli("sync", str(hardware), TARGET, "--dry-run"))
    assert review["target"]["branch"] == "master"
    assert any("device/a" in s and "--target-revision" in s for s in review["warnings"])


@pytest.mark.parametrize("group,uri", [("sync", SOURCE), ("download", TARGET)])
def test_multi_revision_invalid_options_fail_before_any_requests(
    cli, peer, tmp_path, monkeypatch, group, uri
):
    monkeypatch.chdir(tmp_path)
    args = (group, "plan", uri, "--revision", "gb202", "--revision")
    for extra in (("gb202",), ("../invalid",), ("main", "-o", "one.json")):
        cli(*args, *extra, exit_code=2)
    for op in ((), ("status",)):
        result = cli(
            "sync",
            *op,
            "any.json",
            TARGET,
            "--target-revision",
            "master",
            "--target-revision",
            "gb202",
            capture=True,
            exit_code=2,
        )
        assert "一个 --target-revision" in result.err
    assert not peer[0].requests and not list(tmp_path.iterdir())


def test_branches_read_only_never_mix_platforms_or_tags(peer, cli, monkeypatch):
    hub, _ = peer
    hub.hf_branches = {"gb202": "b" * 40, "device/中文": "c" * 40}
    hub.branches["gpu/a"] = hub.head
    with monkeypatch.context() as env:
        env.setenv("MODELSCOPE_ENDPOINT", "invalid")
        env.setenv("FORCE_COLOR", "1")
        hf = json.loads(cli("branches", SOURCE))
    assert hf == {
        "uri": SOURCE,
        "site": "https://hf.test",
        "branches": [
            {"name": "device/中文", "commit": "c" * 40},
            {"name": "gb202", "commit": "b" * 40},
            {"name": "main", "commit": SOURCE_SHA},
        ],
    }
    monkeypatch.setenv("HF_ENDPOINT", "invalid")
    ms = json.loads(cli("branches", TARGET))
    assert ms["branches"] == [
        {"name": name, "commit": hub.head} for name in ("gpu/a", "master")
    ]
    assert [(r.method, r.url.path) for r in hub.requests] == [
        ("GET", "/api/models/test/model/refs"),
        ("GET", "/api/v1/models/test/copy/revisions"),
    ]
    old = len(hub.requests)
    for uri in (
        "org/repo",
        "https://example.com",
        "ms://org/repo?token=secret",
        "hf://org/repo/branch",
    ):
        assert not cli("branches", uri, exit_code=1)
    assert len(hub.requests) == old
    stream = io.StringIO()
    out = Console(
        file=stream, width=96, force_terminal=True, color_system=None, markup=False
    )
    monkeypatch.setattr("ms_io.console.console", lambda: out)
    show_branches(hf)
    show_branches(ms)
    assert (
        "device/中文" in stream.getvalue() and "--target-revision" in stream.getvalue()
    )


@pytest.mark.parametrize("uri", [SOURCE, TARGET])
@pytest.mark.parametrize(
    "issue", ["duplicate", "zero", "truncated", "invalid", "short", "missing"]
)
def test_incomplete_or_ambiguous_branch_lists_stop_without_partial_output(
    peer, cli, uri, issue
):
    hub, _ = peer
    name = "../bad" if issue == "invalid" else "gpu"
    sha = {"short": "abcd", "zero": "0" * 40}.get(issue, "a" * 40)
    if uri == SOURCE:
        item = {"name": name, "targetCommit": sha, "ref": "refs/heads/" + name}
    else:
        item = {"Revision": name, "Sha": sha}
    entries = [item, item] if issue == "duplicate" else [item]
    if issue == "missing":
        entries = None
    if uri == SOURCE:
        data = {"branches": entries, "hasMore": issue == "truncated"}
    else:
        data = {
            "Data": {
                "RevisionMap": {"Branches": entries},
                "HasMore": issue == "truncated",
            }
        }
    hub.fail = lambda req: httpx.Response(200, json=data)
    result = cli("branches", uri, capture=True, exit_code=1)
    assert (
        not result.out and "branches 失败" in result.err and "secret" not in result.err
    )


def test_hf_branch_with_tag_ref_or_next_page_fails(peer, cli):
    hub, _ = peer
    data = {
        "branches": [
            {"name": "gpu", "targetCommit": SOURCE_SHA, "ref": "refs/tags/gpu"}
        ]
    }
    hub.fail = lambda req: httpx.Response(200, json=data)
    assert not cli("branches", SOURCE, exit_code=1)
    data["branches"][0]["ref"] = "refs/heads/gpu"
    hub.fail = lambda req: httpx.Response(
        200, json=data, headers={"Link": '<https://elsewhere.test/>; rel="next"'}
    )
    assert not cli("branches", SOURCE, exit_code=1)
    assert len(hub.requests) == 2


def test_independent_branches_keep_lock_baseline_and_pinned_source_isolated(
    peer, cli, tmp_path
):
    hub, _ = peer
    start = hub.head
    hub.hf[SOURCE_SHA] = {"README.md": b"main"}
    hub.hf_branches = {"gb202": "b" * 40, "device/alt": "c" * 40}
    plans = {}
    for name, commit in hub.hf_branches.items():
        hub.hf[commit] = {"weight.bin": name.encode(), "config": b"cfg"}
        hub.branches[name] = start
        path = str(tmp_path / (commit[:2] + ".json"))
        cli("sync", "plan", SOURCE, "--revision", name, "-o", path)
        plan = read_plan(path)
        assert plan["source"]["revision"] == name and plan["source"]["commit"] == commit
        plans[name] = (path, TARGET, "--target-revision", name)
    assert any(b"/revision/device%2Falt" in r.url.raw_path for r in hub.requests)
    hub.hf_branches["gb202"] = SOURCE_SHA
    hub.requests.clear()
    gpu, alt = plans["gb202"], plans["device/alt"]
    cli("sync", *gpu, "--transfer-budget", "0", exit_code=1)
    locked = hub.branches["gb202"]
    run_id = json.loads(hub.files("gb202")[LOCK])["run_id"]
    assert hub.branches["device/alt"] == start
    assert json.loads(cli("sync", *alt))["completed"]
    other = hub.branches["device/alt"]
    assert hub.branches["gb202"] == locked and hub.head == start
    assert json.loads(cli("sync", "status", *gpu, exit_code=2))["lock"]["matches_plan"]
    assert (
        json.loads(cli("sync", *gpu, "--resume", "--dry-run"))["lock"]["run_id"]
        == run_id
    )
    assert json.loads(cli("sync", *gpu, "--resume", "--run-id", run_id))["completed"]
    assert hub.branches["device/alt"] == other
    assert hub.head == start and hub.files() == {}
    for name, args in plans.items():
        assert hub.files(name)["weight.bin"] == name.encode()
        assert json.loads(hub.files(name)[STATE])["target"]["branch"] == name
        assert json.loads(cli("sync", "status", *args))["completed"]
        assert json.loads(cli("sync", *args, "--dry-run"))["replay"]
    assert not any(
        r.url.host == "hf.test" and "/api/" in r.url.path for r in hub.requests
    )
    assert any(b"/commit/device%2Falt" in r.url.raw_path for r in hub.requests)


def test_missing_or_copied_branch_never_adopts_control_or_falls_back(
    peer, cli, tmp_path
):
    hub, _ = peer
    plan = str(tmp_path / "test.json")
    cli("sync", "plan", SOURCE, "-o", plan)
    args = ("sync", plan, TARGET, "--target-revision", "new")
    error = cli(*args, "--create-private", exit_code=1, capture=True)
    assert "ms-io branches" in error.err and not hub.commits
    cli("sync", plan, TARGET, "--transfer-budget", "0", exit_code=1)
    hub.branches["new"] = hub.head
    hub.requests.clear()
    copied = json.loads(cli("sync", "status", *args[1:], exit_code=2))
    assert not copied["lock"]["matches_plan"]
    for mode in (("--resume",), ("--abort",), ("--resume", "--dry-run")):
        cli(*args, *mode, exit_code=1)
    assert all(req.method == "GET" for req in hub.requests)
    cli("sync", plan, TARGET, "--resume")
    hub.branches["new"] = hub.head
    hub.requests.clear()
    error = cli(*args, exit_code=1, capture=True)
    assert "--target-revision" in error.err and ".sync/" in error.err
    assert all(req.method == "GET" for req in hub.requests)
