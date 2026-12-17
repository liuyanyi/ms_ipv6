"""Offline diff, budgets, canonical review and synthetic historical regressions."""

from copy import deepcopy

import pytest

from ms_io.plans import parse_json
from ms_io.sync.actions import MAX_BODY, storage
from ms_io.sync.model import File, Head, repo_id
from ms_io.sync.plan import make_plan, plan_id, validate_plan
from ms_io.sync.snapshot import compare

from .hub import git_oid, sha
from .replay_sync_history import replay


def build(src, dst, **options):
    """Build a reviewed plan from synthetic immutable inputs."""
    return make_plan(
        source_uri="hf://test/source",
        source_site="https://hf.test",
        ref="gb202",
        commit="1" * 40,
        source=src,
        target_uri="ms://test/target",
        target_site="https://ms.test",
        head=Head("master", "private", "2" * 40),
        target=dst,
        **options,
    )


def file(data):
    """Represent an MS listing with a platform SHA-256."""
    return File(len(data), sha(data), "git", "ms")


def git_file(data):
    """HF exposes an ordinary Git blob ID, not its content SHA-256."""
    return File(len(data), None, "git", "unknown", git_oid=git_oid(data))


def test_history_shaped_169_files_and_crlf_difference():
    # Synthetic sizes and names. No production manifests or weights are included.
    license_bytes = (b"line\r\n" * 20) + b"x" * 964
    src = {"LICENSE": git_file(license_bytes)}
    src.update({f"metadata-{i}": git_file(bytes([i])) for i in range(5)})
    src.update(
        {
            f"weights/{i}.bin": File(
                2_000_000_000, sha(str(i).encode()), "lfs", "hf-lfs"
            )
            for i in range(163)
        }
    )
    dst = {
        p: File(v.size, v.sha256, v.storage, "ms") for p, v in src.items() if v.sha256
    }
    dst.update({f"metadata-{i}": file(bytes([i])) for i in range(5)})
    dst["LICENSE"] = file(license_bytes.replace(b"\r\n", b"\n"))
    plan = build(src, dst)
    hashes = {f"metadata-{i}": sha(bytes([i])) for i in range(5)}
    hashes["LICENSE"] = sha(license_bytes)
    report = compare(plan, dst, hashes)
    assert plan["summary"]["files"] == 169
    assert plan["summary"]["conflicts"] == 1
    assert report["matched"] == 168 and not report["verified"]
    assert report["mismatch"] == [
        {
            "path": "LICENSE",
            "expected": file(license_bytes).identity(),
            "actual": dst["LICENSE"].identity(),
        }
    ]
    assert src["LICENSE"].size == 1084 and dst["LICENSE"].size == 1064


def test_increment_17_objects_separate_from_upper_bound_and_reuse():
    chunks = [120_000_000] * 16 + [132_713_051]
    src = {
        f"delta-{i}.bin": File(
            size,
            sha(str(i % 8).encode()) if i < 16 else sha(b"tail"),
            "lfs",
            "hf-lfs",
            git_oid=f"{i:040x}",
        )
        for i, size in enumerate(chunks)
    }
    dst = {p: file(b"old") for p in src}
    src["weights/huge.bin"] = File(49_000_000_000, sha(b"same"), "lfs", "hf-lfs")
    dst["weights/huge.bin"] = File(49_000_000_000, sha(b"same"), "lfs", "ms")
    plan = build(
        src,
        dst,
        prior_state="f" * 64,
        baseline={k: v.identity() for k, v in dst.items()},
    )
    assert len([r for r in plan["files"] if r["publish"] == "UPDATE"]) == 17
    assert plan["summary"]["logical_bytes"] == 2_052_713_051
    assert plan["summary"]["skip_bytes"] == 49_000_000_000
    assert plan["summary"]["reuse_bytes"] == 960_000_000
    assert plan["summary"]["upload_upper_bytes"] == 1_092_713_051


def test_archive_replay_checks_both_sources_and_lfs_oid():
    entries = [
        {"rfilename": "LICENSE", "size": 3, "blobId": "1" * 40},
        {
            "rfilename": "a.safetensors",
            "size": 49_154_165_248,
            "blobId": "2" * 40,
            "lfs": {"size": 49_154_165_248, "sha256": "b" * 64},
        },
    ]
    preview = {
        "summary": {"commit": "a" * 40, "hf_files": 2, "ms_files": 1},
        "hf": {
            "LICENSE": file(b"x\r\n").identity(),
            "a.safetensors": entries[1]["lfs"].copy(),
        },
        "ms": {"LICENSE": file(b"x\n").identity()},
    }
    final = deepcopy(preview)
    final["ms"]["a.safetensors"] = entries[1]["lfs"].copy()
    final["summary"]["ms_files"] = 2
    report = replay(entries, preview, final)
    assert report["largest"] == 49_154_165_248
    assert report["before"]["actions"] == {"CONFLICT": 1, "CREATE": 1}
    assert report["after"]["actions"] == {"CONFLICT": 1, "SKIP": 1}
    assert report["after"]["only_license_mismatch"]
    assert report["after"]["weights_matched"] == 1
    assert not report["after"]["verified"]
    changed = deepcopy(final)
    changed["hf"]["LICENSE"]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="source differs"):
        replay(entries, preview, changed)
    entries[1]["lfs"]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="LFS metadata"):
        replay(entries, preview, final)


def test_conflicts_only_explicit_paths_and_case_sensitive_scope():
    old, new = map(git_file, [b"abc", b"123"])
    other = file(b"4567")
    source = {
        "change": new,
        "gone": old,
        "both": new,
        "takeover": new,
        "new": old,
        "x/ok": new,
        "x/TMP": old,
    }
    target = {
        "change": file(b"abc"),
        "both": other,
        "takeover": other,
        "extra": other,
        "x/ok": file(b"123"),
        "x/tmp": file(b"abc"),
    }
    options = {
        "prior_state": "a" * 64,
        "baseline": {p: file(b"abc").identity() for p in ("change", "gone", "both")},
        "ignore": ["x/TMP"],
    }
    plan = build(source, target, **options)
    assert {r["path"]: r["publish"] for r in plan["files"]} == {
        "change": "UPDATE",
        "gone": "CONFLICT",
        "both": "CONFLICT",
        "takeover": "CONFLICT",
        "new": "CREATE",
        "x/ok": "UPDATE",
        "extra": "EXTRA",
        "x/tmp": "EXTRA",
    }
    allowed = build(source, target, overwrite=["gone", "both", "takeover"], **options)
    assert (
        allowed["summary"]["conflicts"] == 0 and allowed["plan_id"] != plan["plan_id"]
    )
    with pytest.raises(ValueError):
        build(source, target, overwrite=["x/TMP"], **options)
    filtered = build(source, target, allow=["x/"], **options)
    assert [r["path"] for r in filtered["files"]] == ["x/ok", "x/tmp"]


def test_plan_identity_replays_actions_and_statistics():
    p = build({"a": git_file(b"a"), "b": git_file(b"b")}, {"a": file(b"xx")})
    p["files"].reverse()
    p["created_at"] = "2026-01-01T00:00:00+00:00"
    assert validate_plan(p)["plan_id"] == p["plan_id"]
    for key, value in (
        ("publish", "UPDATE"),
        ("batch", 99),
        ("transfer", "SKIP"),
        ("storage", "lfs"),
        ("path", "../x"),
    ):
        changed = deepcopy(p)
        changed["files"][1][key] = value
        changed["plan_id"] = plan_id(changed)
        with pytest.raises(ValueError):
            validate_plan(changed)
    p["summary"]["logical_bytes"] = 0
    with pytest.raises(ValueError):
        validate_plan(p)
    with pytest.raises(ValueError):
        parse_json('{"source":{"uri":"a","uri":"b"}}')


def test_undeclared_actions_false_schema_and_repeated_paths():
    plan = build({"a": git_file(b"ok")}, {})
    for extra in (
        {"schema_version": True},
        {"files": plan["files"] * 2},
        {"extra": "x"},
        {"created_at": "bad"},
    ):
        altered = {**plan, **extra}
        altered["plan_id"] = plan_id(altered)
        with pytest.raises(ValueError):
            validate_plan(altered)


def test_storage_and_batch_limits_before_publish():
    assert storage("folder/README.MD", MAX_BODY) == "git"
    assert (
        storage("sample.txt", 65536) == "git" and storage("sample.txt", 65537) == "lfs"
    )
    assert storage("weights.PT", 1) == "lfs"
    huge = File(MAX_BODY, None, "git", "unknown", git_oid="1" * 40)
    assert build({"config.json": huge}, {})["summary"]["blocked"] == 1
    rows = {str(i): git_file(b"") for i in range(256)}
    with pytest.raises(ValueError, match="allow-batches"):
        build(rows, {})
    plan = build(rows, {}, allow_batches=True)
    assert plan["summary"]["batches"] == 2
    assert [r["batch"] for r in plan["files"]] == [1] * 255 + [2]
    inline = File(4 * 1024 * 1024, None, "git", "unknown", git_oid="1" * 40)
    assert (
        build({"config.json": inline, "a/README.md": inline}, {}, allow_batches=True)[
            "summary"
        ]["batches"]
        == 2
    )


@pytest.mark.parametrize(
    "uri",
    [
        "user/model",
        "ms://x/y",
        "hf://token@owner/model",
        "hf://owner/model#main",
        "hf://x/y?token=z",
        "hf://a/../b",
        "hf://a/%2E%2E",
        "hf://a/b/c",
    ],
)
def test_explicit_hf_uris_only(uri):
    with pytest.raises(ValueError):
        repo_id(uri, "hf")


def test_no_control_or_structural_collisions_even_outside_filters():
    f = git_file(b"x")
    for src, dst in [
        ({"data": f, ".sync/lock.json": f}, {}),
        ({"data": f}, {".sync/foreign": f}),
        ({"data": f}, {"data/child": f}),
    ]:
        with pytest.raises(ValueError):
            build(src, dst, allow=["data"])
