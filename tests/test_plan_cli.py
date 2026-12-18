"""CLI compatibility and error handling for automatic repository types."""

import sys

import pytest
from modelscope_hub import NetworkError

from ms_io import __version__
from ms_io.cli import create_parser, main
from ms_io.download.downloader import ModelScopeDownloader


def test_version_flag_is_the_only_version_command(capsys):
    parser = create_parser()
    with pytest.raises(SystemExit) as done:
        parser.parse_args(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out.strip() == f"ms-io {__version__}"
    with pytest.raises(SystemExit, match="2"):
        parser.parse_args(["version"])


def test_overwrite_is_the_only_download_replacement_flag():
    parser = create_parser()
    args = ["download", "plan.json", "--local-dir", "."]
    assert not parser.parse_args(args).overwrite
    assert parser.parse_args([*args, "--overwrite"]).overwrite
    with pytest.raises(SystemExit, match="2"):
        parser.parse_args([*args, "--no-skip-existing"])


def test_plan_parser_explicit_type():
    args = create_parser().parse_args(
        [
            "download",
            "plan",
            "model",
            "owner/repo",
            "--allow-pattern",
            "*.bin",
            "--token",
            "token",
        ]
    )
    assert args.repo_type == "model"
    assert args.repo_id == "owner/repo"
    assert args.allow_pattern == ["*.bin"]
    assert args.token == "token"


def test_plan_main_forwards_auto_type(monkeypatch):
    captured = {}

    def generate_plan(self, **kwargs):
        captured.update(kwargs)
        return "plan.json"

    monkeypatch.setattr(ModelScopeDownloader, "generate_plan", generate_plan)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ms-io",
            "download",
            "plan",
            "--output",
            "plan.json",
            "owner/repo",
            "--token",
            "token",
        ],
    )
    main()
    assert captured["repo_type"] == "auto"
    assert captured["repo_id"] == "owner/repo"
    assert captured["output"] == "plan.json"
    assert captured["token"] == "token"


@pytest.mark.parametrize("error_type", [ValueError, NetworkError])
def test_plan_main_reports_detection_error(error_type, monkeypatch, capsys):
    def generate_plan(self, **kwargs):
        raise error_type("probe failed")

    monkeypatch.setattr(ModelScopeDownloader, "generate_plan", generate_plan)
    monkeypatch.setattr(sys, "argv", ["ms-io", "download", "plan", "owner/repo"])
    with pytest.raises(SystemExit) as caught:
        main()
    assert caught.value.code == 1
    assert "probe failed" in capsys.readouterr().out


def test_download_uri_and_short_output(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        ModelScopeDownloader, "generate_plan", lambda self, **kw: captured.update(kw)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["ms-io", "download", "plan", "ms://owner/repo", "-o", "files.json"],
    )
    main()
    assert captured["repo_id"] == "owner/repo"
    assert captured["output"] == "files.json"


@pytest.mark.parametrize(
    "uri",
    [
        "hf://owner/repo",
        "ms://user@owner/repo",
        "ms://owner/repo?a=b",
        "ms://owner/repo/dir",
        "../repo",
    ],
)
def test_invalid_download_source(uri, monkeypatch):
    monkeypatch.setattr(
        ModelScopeDownloader,
        "generate_plan",
        lambda *a, **kw: pytest.fail("unexpected network access"),
    )
    monkeypatch.setattr(sys, "argv", ["ms-io", "download", "plan", uri])
    with pytest.raises(SystemExit, match="1"):
        main()


def test_download_cli_legacy_plan(tmp_path, monkeypatch, capsys):
    plan = tmp_path / "old.json"
    plan.write_text(
        '{"version":1,"files":[{"path":"file.bin","url":"https://example.org/data","size":3}]}'
    )
    monkeypatch.setattr(sys, "argv", ["ms-io", "show", str(plan)])
    main()
    output = capsys.readouterr().out
    assert "file.bin" in output and "3 known bytes" in output
    assert "example.org" not in output
    monkeypatch.setattr(sys, "argv", ["ms-io", "download", "test", str(plan)])
    main()
    assert "raw_files=0" in capsys.readouterr().out
    assert not (tmp_path / "file.bin").exists()
    (tmp_path / "file.bin").write_bytes(b"abc")
    monkeypatch.setattr(
        sys, "argv", ["ms-io", "download", str(plan), "--local-dir", str(tmp_path)]
    )
    main()
    assert "skipped=1" in capsys.readouterr().out


def test_failed_download_exit_status(monkeypatch):
    monkeypatch.setattr(
        ModelScopeDownloader,
        "download_from_plan",
        lambda *a, **kw: {"total": 1, "success": 0, "failed": 1, "skipped": 0},
    )
    monkeypatch.setattr(
        sys, "argv", ["ms-io", "download", "plan.json", "--local-dir", "."]
    )
    with pytest.raises(SystemExit, match="1"):
        main()
