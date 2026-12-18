"""Terminal rendering must preserve literal paths, IDs and redirected formats."""

import io
import json

import pytest
from rich.console import Console

from ms_io.download.plan import show_plan
from ms_io.plans import read_plan
from ms_io.sync.plan import show
from ms_io.sync.snapshot import plan_from_hf, plan_from_sites

from .hub import SOURCE, TARGET


@pytest.mark.parametrize("width", [38, 80, 132])
def test_plan_tables_show_literal_paths_without_ellipses(
    peer, tmp_path, monkeypatch, width
):
    hub, client = peer
    hf, ms = hub.connect(client)
    name = "long/[green]" + "模型" * 24 + ".bin"
    hub.hf[hub.ref] = {name: b"demo"}
    plans = [plan_from_hf(hf), plan_from_sites(hf, ms)]
    download = tmp_path / "old.json"
    download.write_text(
        json.dumps(
            {
                "version": 1,
                "files": [{"path": name, "url": "https://example.org/data", "size": 4}],
            }
        ),
        encoding="utf-8",
    )
    hub.requests.clear()
    output = io.StringIO()
    out = Console(
        file=output,
        width=width,
        height=25,
        legacy_windows=False,
        force_terminal=True,
        color_system=None,
        highlight=False,
        markup=False,
    )
    assert out.width == width
    monkeypatch.setattr("ms_io.sync.plan.console", lambda: out)
    monkeypatch.setattr("ms_io.download.plan.console", lambda: out)
    for plan in plans:
        show(plan)
        assert plan["plan_id"] in output.getvalue()
    show_plan(str(download))
    text = output.getvalue()
    # Rich may fold between any two CJK characters.
    assert text.count("模") == text.count("型") == 3 * 24
    assert "".join(text.split()).count(".bin") == 3
    assert "[green]" in text and "…" not in text and "example.org" not in text
    assert "下载路径" in text and "--dry-run" in text and not hub.requests


def test_redirected_output_keeps_json_and_tsv_with_forced_color(
    peer, tmp_path, cli, monkeypatch
):
    monkeypatch.setenv("FORCE_COLOR", "1")
    path = str(tmp_path / "plan.json")
    plan_text = cli("sync", "plan", SOURCE, "--revision", "main", "-o", path)
    assert "\x1b" not in plan_text
    assert "UNKNOWN\tlfs\t3\ta.bin\t\n" in cli("show", path)
    plan_id = read_plan(path)["plan_id"]
    assert json.loads(cli("sync", path, TARGET, "--dry-run"))["plan_id"] == plan_id
    assert json.loads(cli("sync", path, TARGET))["completed"]
    assert json.loads(cli("sync", "status", path, TARGET))["completed"]
