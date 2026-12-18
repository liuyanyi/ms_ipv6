"""Offline download decisions never need a provider, file body or writable destination."""

import io
import json

import pytest
from rich.console import Console

from ms_io.console import show_download_preview
from ms_io.download.plan import plan_id


def _args(tmp_path, *, legacy=False):
    plan = tmp_path / "download.json"
    entries = [
        {"path": "nested/[green].bin", "size": 7},
        {"path": "empty", "size": 0},
        {"path": "unknown"},
    ]
    for f in entries:
        f["url"] = "https://example.org/file?sign=not-for-reports"
    data = {"files": entries}
    if not legacy:
        data.update(
            kind="download",
            schema_version=1,
            source="ms://org/repo",
            repo_id="org/repo",
            revision="test",
        )
        data["plan_id"] = plan_id(data)
    plan.write_text(json.dumps(data), encoding="utf-8")
    return ("download", str(plan), "--local-dir", str(tmp_path / "out"), "--dry-run")


@pytest.mark.parametrize("legacy", [True, False])
def test_download_preview_has_no_side_effects(cli, monkeypatch, tmp_path, legacy):
    args = _args(tmp_path, legacy=legacy)
    monkeypatch.setattr(
        "ms_io.cli.ModelScopeDownloader", lambda **kw: pytest.fail("created downloader")
    )
    monkeypatch.setenv("FORCE_COLOR", "1")
    output = cli(*args, capture=True)
    assert not (tmp_path / "out").exists() and not output.err
    assert "example.org" not in output.out and "not-for-reports" not in output.out
    result = json.loads(output.out)
    assert result["ready"] and result["dry_run"]
    assert bool(result["warnings"]) == legacy
    assert result["summary"] == {
        "download": 3,
        "overwrite": 0,
        "skip": 0,
        "blocked": 0,
        "known_download_bytes": 7,
        "unknown_download_sizes": 1,
        "skipped_size_mismatches": 0,
    }
    assert all(
        f["action"] == "DOWNLOAD" and f["local_size"] is None for f in result["files"]
    )
    stream = io.StringIO()
    out = Console(
        file=stream, width=74, force_terminal=True, color_system=None, markup=False
    )
    monkeypatch.setattr("ms_io.console.console", lambda: out)
    show_download_preview(result, verbose=False)
    assert "未校验内容" in stream.getvalue() and "[green].bin" in "".join(
        stream.getvalue().split()
    )


def test_existing_sizes_and_overwrite_forecast(cli, tmp_path):
    args = _args(tmp_path)
    root = tmp_path / "out"
    (root / "nested").mkdir(parents=True)
    model = root / "nested" / "[green].bin"
    model.write_bytes(b"abc")
    (root / "empty").touch()
    (root / "unknown").touch()
    report = json.loads(cli(*args, exit_code=2))
    assert not report["ready"] and "--overwrite" in report["warnings"][0]
    assert report["summary"]["skipped_size_mismatches"] == 1
    assert (
        report["summary"]["known_download_bytes"]
        == report["summary"]["unknown_download_sizes"]
        == 0
    )
    assert report["files"][0]["local_size"] == 3 and report["files"][0]["size_mismatch"]
    assert report["summary"]["skip"] == 3
    overwrite = json.loads(cli(*args, "--overwrite"))
    assert overwrite["ready"] and overwrite["summary"]["overwrite"] == 3
    assert overwrite["summary"]["known_download_bytes"] == 7
    assert overwrite["summary"]["unknown_download_sizes"] == 1
    assert model.read_bytes() == b"abc"
    model.write_bytes(b"1234567")
    assert json.loads(cli(*args))["ready"]


@pytest.mark.parametrize("name", ["nested", "empty", "empty.part"])
def test_download_preview_and_execution_reject_bad_paths(cli, tmp_path, name):
    args = _args(tmp_path)
    root = tmp_path / "out"
    root.mkdir()
    blocked = root / name
    if name == "nested":
        blocked.touch()
    else:
        blocked.mkdir()
    report = json.loads(cli(*args, exit_code=2))
    assert not report["ready"] and report["summary"]["blocked"] == 1
    assert any(r["action"] == "BLOCKED" and r["reason"] for r in report["files"])
    cli(*args[:-1], exit_code=1)
    assert list(root.iterdir()) == [blocked]


def test_download_preview_does_not_trust_a_modified_plan(cli, tmp_path):
    args = _args(tmp_path)
    path = tmp_path / "download.json"
    path.write_text(path.read_text().replace("empty", "../outside"))
    result = cli(*args, capture=True, exit_code=1)
    assert "摘要" in result.err and not result.out and not (tmp_path / "out").exists()
