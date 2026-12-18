"""Source-only v4 planning, branch mapping and offline integrity checks."""

import io
import json

import httpx
import pytest
from rich.console import Console

from ms_io.plans import read_plan
from ms_io.sync.plan import branch_source, plan_id, validate_plan

from .hub import SOURCE, SOURCE_SHA, TARGET


@pytest.fixture
def model(peer, tmp_path, monkeypatch):
    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    hub.hf = {
        SOURCE_SHA: {"README.md": b"main"},
        "b" * 40: {"config.json": b"gpu", "model.bin": b"weights"},
        "c" * 40: {"config.json": b"source", "model.bin": b"weights"},
    }
    hub.hf_branches = {"source": "c" * 40, "gb202": "b" * 40}
    hub.hf_metadata = {"cardData": {"license": "apache-2.0"}}
    monkeypatch.setenv("MODELSCOPE_ENDPOINT", "invalid")
    return hub


@pytest.mark.parametrize("flags", [(), ("--all-branches",)])
def test_all_branches_freeze_a_single_advertisement_and_show_offline(
    model, cli, tmp_path, monkeypatch, flags
):
    hub = model
    hub.hf_branches["alias"] = "b" * 40

    def move(req):
        if "/revision/" in req.url.path:
            hub.hf_branches["gb202"] = "c" * 40

    hub.fail = move
    result = cli("sync", "plan", SOURCE, *flags)
    (path,) = tmp_path.glob("sync__test__model__*.json")
    assert path.name in result and "model.bin" not in result
    plan = validate_plan(read_plan(str(path)))
    assert plan["schema_version"] == 4 and plan["source"]["uri"] == SOURCE
    assert plan["license"] == "Apache-2.0" and plan["summary"]["branches"] == 4
    assert "target" not in plan and "ms://" not in path.read_text(encoding="utf8")
    rows = plan["branches"]
    assert [(r["source_branch"], r["target_branch"], r["commit"][0]) for r in rows] == [
        ("main", "master", "a"),
        ("alias", "alias", "b"),
        ("gb202", "gb202", "b"),
        ("source", "source", "c"),
    ]
    assert len({b["plan_id"] for b in rows}) == 4
    assert all(
        validate_plan(branch_source(plan, r))["source"]["revision"]
        == r["source_branch"]
        for r in rows
    )
    assert len(hub.requests) == 7
    assert all(
        r.method == "GET"
        and r.url.host == "hf.test"
        and r.url.path.startswith("/api/models/")
        for r in hub.requests
    )
    assert sum(r.url.path.endswith("/refs") for r in hub.requests) == 1
    hub.requests.clear()
    monkeypatch.setenv("HF_ENDPOINT", "invalid")
    assert "model.bin" in cli("show", str(path), "-v")
    out = io.StringIO()
    monkeypatch.setattr(
        "ms_io.console.console",
        lambda: Console(
            file=out, width=115, force_terminal=True, color_system=None, markup=False
        ),
    )
    cli("show", str(path))
    assert all(
        s in out.getvalue()
        for s in ("main", "master", "gb202", "source", "许可", "4 个分支")
    )
    assert not hub.requests


def test_default_without_main_preserves_all_branch_names_and_excludes_tags(model, cli):
    def refs(req):
        if req.url.path.endswith("/refs"):
            return httpx.Response(
                200,
                json={
                    "branches": [
                        {"name": name, "ref": "refs/heads/" + name, "targetCommit": tip}
                        for name, tip in model.hf_branches.items()
                    ],
                    "tags": [
                        {
                            "name": "main",
                            "ref": "refs/tags/main",
                            "targetCommit": SOURCE_SHA,
                        }
                    ],
                },
            )

    model.fail = refs
    cli("sync", "plan", SOURCE, "-o", "group.json")
    plan = validate_plan(read_plan("group.json"))
    assert [
        (row["source_branch"], row["target_branch"]) for row in plan["branches"]
    ] == [("gb202", "gb202"), ("source", "source")]
    assert not any(SOURCE_SHA in r.url.path for r in model.requests)


def test_selected_names_order_filters_and_custom_mapping(model, cli):
    model.hf_branches["master"] = "b" * 40
    model.hf_branches["设备/新"] = "c" * 40
    error = cli("sync", "plan", SOURCE, capture=True, exit_code=1)
    assert "都映射" in error.err and len(model.requests) == 1
    result = cli(
        "sync",
        "plan",
        SOURCE,
        "--branches",
        "设备/新:设备/上海",
        "main",
        "master:hf-master",
        "--ignore-pattern",
        "*.bin",
        "-o",
        "one.json",
        "-v",
    )
    assert "model.bin" not in result and "config.json" in result
    plan = validate_plan(read_plan("one.json"))
    assert [r["target_branch"] for r in plan["branches"]] == [
        "设备/上海",
        "master",
        "hf-master",
    ]
    assert plan["summary"]["files"] == 3 and plan["scope"]["ignore"] == ["*.bin"]
    cli("sync", "plan", SOURCE, "--branches", "main", "-o", "main.json")
    assert read_plan("main.json")["branches"][0]["target_branch"] == "master"


@pytest.mark.parametrize(
    "flags",
    [
        ("--branches",),
        ("--branches", "main", "main:copy"),
        ("--branches", "main", "master"),
        ("--branches", "main", "a:master/test"),
        ("--branches", "main:gpu", "gb202:gpu"),
        ("--branches", "main:refs/heads/a"),
        ("--branches", "main:HEAD"),
        ("--branches", "main:"),
        ("--branches", ":master"),
        ("--branches", "a:b:c"),
        ("--branches", "a:../b"),
        ("--branches", "main", "--all-branches"),
        ("--branches", "gb202", "--revision", "other"),
        ("--revision", "x", "--all-branches"),
    ],
)
def test_invalid_branch_choices_do_not_contact_either_site(model, cli, flags, tmp_path):
    cli("sync", "plan", SOURCE, *flags, exit_code=2)
    assert not model.requests and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "fault", ["unknown", "no-branches", "empty-scope", "wrong-tip", "service"]
)
def test_planning_has_no_partial_output_and_does_not_replace_existing_plan(
    model, cli, tmp_path, fault
):
    output = tmp_path / "group.json"
    output.write_bytes(b"previous")

    def fail(req):
        if fault == "no-branches" and req.url.path.endswith("/refs"):
            return httpx.Response(200, json={"branches": []})
        if req.url.path.endswith("b" * 40):
            if fault == "service":
                return httpx.Response(403, text="secret")
            if fault == "wrong-tip":
                return httpx.Response(200, json={"sha": "c" * 40})

    model.fail = fail
    args = ["--branches", "main", "missing"] if fault == "unknown" else []
    if fault == "empty-scope":
        args.extend(["--allow-pattern", "README.md"])
    reply = cli(
        "sync", "plan", SOURCE, *args, "-o", str(output), exit_code=1, capture=True
    )
    assert not reply.out and "secret" not in reply.err
    assert output.read_bytes() == b"previous"
    assert len(list(tmp_path.iterdir())) == 1
    if fault in ("unknown", "no-branches"):
        assert len(model.requests) == 1


@pytest.mark.parametrize(
    "field",
    [
        "mapping",
        "collision",
        "files",
        "scope",
        "child-summary",
        "child-id",
        "total",
        "license",
        "duplicate",
        "extra",
        "type",
        "no-branches",
        "created",
        "nonbranch",
    ],
)
def test_v4_validates_every_member_and_the_ordered_mapping_before_network(
    model, cli, tmp_path, field
):
    cli("sync", "plan", SOURCE, "--all-branches", "-o", "all.json")
    p = read_plan("all.json")
    b = p["branches"][1]
    if field == "mapping":
        b["target_branch"] = "other"
    elif field == "collision":
        b["target_branch"] = "master"
    elif field == "files":
        b["files"][0]["transfer"] = "SKIP"
    elif field == "scope":
        p["scope"]["allow"] = ["README.md"]
    elif field == "child-summary":
        b["summary"]["files"] += 1
    elif field == "child-id":
        b["plan_id"] = "f" * 64
    elif field == "total":
        p["summary"]["read_upper_bytes"] += 1
    elif field == "license":
        p["license"] = "MIT"
    elif field == "duplicate":
        p["branches"].append(b)
    elif field == "extra":
        b["target"] = {"uri": TARGET}
    elif field == "type":
        p["branches"] = [None]
    elif field == "no-branches":
        p["branches"] = []
    elif field == "created":
        p["created_at"] = "oops"
    elif field == "nonbranch":
        b["source_branch"] = None
    if field != "mapping":
        p["plan_id"] = plan_id(p)
    (tmp_path / "all.json").write_text(json.dumps(p), encoding="utf8")
    model.requests.clear()
    cli("show", "all.json", exit_code=1)
    cli("sync", "all.json", TARGET, "--branch", "main", exit_code=1)
    assert not model.requests
