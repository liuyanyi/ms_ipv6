"""Exercise plan generation with the installed Hub client and mocked HTTP."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import requests
from modelscope_hub import (
    HubApi,
    NetworkError,
    NotExistError,
    PermissionDeniedError,
)

from ms_io.download.downloader import ModelScopeDownloader


@pytest.fixture
def hub_environment(tmp_path, monkeypatch):
    """Isolate credentials and prevent endpoint discovery from using the network."""
    monkeypatch.setenv("MODELSCOPE_HOME", str(tmp_path / "hub"))
    monkeypatch.setenv("MODELSCOPE_ENDPOINT", "https://modelscope.cn")
    monkeypatch.delenv("MODELSCOPE_API_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)


def test_download_model_revisions_pin_trees_urls_and_output_paths(
    peer, cli, tmp_path, monkeypatch
):
    from ms_io.download.plan import load_plan, plan_id

    hub, _ = peer
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODELSCOPE_HOME", str(tmp_path / "hub"))
    hub.branches.update({"gpu/台": "b" * 40, "gpu_台": "c" * 40})
    listings, probes = [], []

    def list_files(session, method, url, **kw):
        assert method.upper() == "GET" and url.endswith("/repo/files")
        assert kw["headers"]["Authorization"] == "Bearer ms-secret"
        listings.append(kw["params"]["Revision"])
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps(
            {"Data": {"Files": [{"Path": "abc+1.bin", "Size": 3}]}}
        ).encode()
        return resp

    def probe(url, **kwargs):
        probes.append(parse_qs(urlparse(url).query))

    monkeypatch.setattr(requests.Session, "request", list_files)
    monkeypatch.setattr("ms_io.download.downloader._resolve_raw_url", probe)
    args = ("download", "plan", "model", "ms://test/copy")
    result = cli(*args, "--revision", "gpu/台", "--revision", "gpu_台")
    outputs = sorted(tmp_path.glob("model__test__copy__gpu_台__*.json"))
    assert len(outputs) == 2 and all(p.name in result for p in outputs)
    assert listings == ["b" * 40, "c" * 40]
    assert probes == [
        {"Revision": [sha], "FilePath": ["abc+1.bin"]} for sha in listings
    ]
    assert len(hub.requests) == 2 and all(
        r.url.path.endswith("/revisions") for r in hub.requests
    )
    for path in outputs:
        plan = load_plan(str(path))
        tip = plan["commit"]
        assert tip == hub.branches[plan["revision"]]
        assert "ms-secret" not in path.read_text(encoding="utf-8")
        assert tip in cli("show", str(path))
        hub.branches[plan["revision"]] = "f" * 40
        report = json.loads(
            cli("download", str(path), "--local-dir", "out", "--dry-run")
        )
        assert report["commit"] == tip and not (tmp_path / "out").exists()
    assert len(hub.requests) == 2
    cli(*args, "--revision", "d" * 40, "-o", "pinned.json")
    assert len(hub.requests) == 2 and listings[-1] == "d" * 40
    pinned = load_plan("pinned.json")
    pinned["files"][0]["url"] += "&Revision=master"
    pinned["plan_id"] = plan_id(pinned)
    Path("pinned.json").write_text(json.dumps(pinned), encoding="utf-8")
    with pytest.raises(ValueError, match="固定提交"):
        load_plan("pinned.json")
    cli(*args, "--revision", "v0", "-o", "tag.json", exit_code=1)
    assert len(listings) == 3 and not Path("tag.json").exists()


def test_download_dataset_revision_does_not_request_model_refs(
    hub_environment, monkeypatch
):
    from modelscope_hub import FileInfo

    calls = []

    def list_files(self, repo, kind, *, revision, recursive):
        calls.append((repo, kind, revision))
        return [FileInfo(path="row", size=1)]

    monkeypatch.setattr(HubApi, "list_repo_files", list_files)
    monkeypatch.setattr(
        "ms_io.download.downloader._resolve_raw_url", lambda *a, **kw: None
    )
    path = ModelScopeDownloader().generate_plan(
        repo_id="test/set", repo_type="dataset", revision="v1/中文"
    )
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert calls == [("test/set", "dataset", "v1/中文")] and "commit" not in data
    assert parse_qs(urlparse(data["files"][0]["url"]).query)["Revision"] == ["v1/中文"]


@pytest.mark.parametrize(
    "repo_type,token_source",
    [("model", "anonymous"), ("model", "environment"), ("dataset", "explicit")],
)
def test_generate_plan_with_hub_client(
    repo_type, token_source, hub_environment, tmp_path, monkeypatch
):
    """Keep the plan format, URL escaping, filters and authenticated probes."""
    token = None
    expected_token = None
    if token_source != "anonymous":
        monkeypatch.setenv("MODELSCOPE_API_TOKEN", "environment-token")
        expected_token = "environment-token"
    if token_source == "explicit":
        token = expected_token = "explicit-token"

    api_calls = []
    monkeypatch.setattr(
        HubApi,
        "repo_exists",
        lambda *args, **kwargs: pytest.fail("Explicit types must skip auto detection"),
    )
    sha256 = "a" * 64
    metadata = [
        {"Path": "weights", "Type": "tree"},
        {"Path": "weights/中文 + shard.bin", "Size": 2048, "Sha256": sha256},
        {"Path": "weights/skip.tmp", "Size": 3},
        {"Path": "weights/skip.BIN", "Size": 3},
        {"Path": "config.json", "Size": 2},
    ]

    def api_request(session, method, url, **kwargs):
        api_calls.append((method, url, kwargs))
        assert kwargs["headers"].get("Authorization") == (
            f"Bearer {expected_token}" if expected_token else None
        )
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"Data": {"Files": metadata}}).encode()
        return response

    probe_calls = []

    def probe_request(request):
        probe_calls.append(request)
        if request.url.host == "modelscope.cn":
            if expected_token:
                assert f"m_session_id={expected_token}" in request.headers["cookie"]
            else:
                assert "cookie" not in request.headers
            if repo_type == "model":
                assert request.headers["Snapshot"] == "True"
            return httpx.Response(
                302, headers={"Location": "https://cdn.example/weights.bin"}
            )
        assert "cookie" not in request.headers
        return httpx.Response(200)

    client_class = httpx.Client
    monkeypatch.setattr(requests.Session, "request", api_request)
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client_class(
            transport=httpx.MockTransport(probe_request), **kwargs
        ),
    )

    path = ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
        repo_type=repo_type,
        repo_id="owner/repo",
        token=token,
        allow_pattern="weights/",
        ignore_pattern=["*.tmp", "*.BIN"],
    )
    plan_text = Path(path).read_text(encoding="utf-8")
    plan = json.loads(plan_text)
    assert path == str(tmp_path / f"{repo_type}__owner__repo.json")
    assert plan["schema_version"] == 1
    assert plan["kind"] == "download"
    assert plan["source"] == "ms://owner/repo"
    assert plan["revision"] == "master"
    assert plan["repo_type"] == repo_type
    assert plan["endpoint"] == "https://modelscope.cn"
    assert plan["file_count"] == 1
    file = plan["files"][0]
    assert file["path"] == "weights/中文 + shard.bin"
    assert file["remote_path"] == "weights/中文 + shard.bin"
    assert file["sha256"] == sha256
    assert file["size"] == 2048
    assert file["size_human"] == "2.00 KB"
    assert file["raw_url"] == "https://cdn.example/weights.bin"
    url = urlparse(file["url"])
    assert url.path == f"/api/v1/{repo_type}s/owner/repo/repo"
    assert parse_qs(url.query) == {
        "Revision": ["master"],
        "FilePath": [file["remote_path"]],
    }
    assert len(api_calls) == 1
    suffix = "repo/files" if repo_type == "model" else "repo/tree"
    assert api_calls[0][1].endswith(suffix)
    assert len(probe_calls) == 2
    assert "environment-token" not in plan_text
    assert "explicit-token" not in plan_text


@pytest.mark.parametrize("probe_status", [200, 403])
def test_plan_without_usable_redirect(
    probe_status, hub_environment, tmp_path, monkeypatch
):
    """Keep the API URL when there is no redirect or its target rejects access."""
    from modelscope_hub import FileInfo, HubApi

    monkeypatch.setattr(
        HubApi,
        "list_repo_files",
        lambda *args, **kwargs: [FileInfo(path="config.json", size=2)],
    )
    client_class = httpx.Client

    def probe_request(request):
        if probe_status == 403 and request.url.host == "modelscope.cn":
            return httpx.Response(
                302, headers={"Location": "https://cdn.example/denied"}
            )
        return httpx.Response(probe_status)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client_class(
            transport=httpx.MockTransport(probe_request), **kwargs
        ),
    )
    path = ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
        repo_type="model", repo_id="owner/repo"
    )
    with open(path, encoding="utf-8") as stream:
        file = json.load(stream)["files"][0]
    assert "raw_url" not in file
    assert "sha256" not in file
    assert file["url"].startswith("https://modelscope.cn/api/v1/models/")


@pytest.mark.parametrize(
    "detected_type,token_source", [("model", "environment"), ("dataset", "explicit")]
)
def test_auto_repo_type(
    detected_type, token_source, hub_environment, tmp_path, monkeypatch
):
    """Detect a unique visible type and write its actual type and filename."""
    monkeypatch.setenv("MODELSCOPE_API_TOKEN", "environment-token")
    token = "explicit-token" if token_source == "explicit" else None
    expected_token = token or "environment-token"
    probes = []
    listings = []

    def repo_exists(api, repo_id, repo_type):
        assert repo_id == "owner/repo"
        assert api.legacy.token == expected_token
        assert api.legacy.endpoint == "https://modelscope.cn"
        probes.append(repo_type)
        return repo_type == detected_type

    def list_files(api, repo_id, repo_type, **kwargs):
        assert api.legacy.token == expected_token
        listings.append(repo_type)
        return []

    monkeypatch.setattr(HubApi, "repo_exists", repo_exists)
    monkeypatch.setattr(HubApi, "list_repo_files", list_files)
    path = ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
        repo_id="owner/repo", token=token
    )
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    assert probes == ["model", "dataset"]
    assert listings == [detected_type]
    assert Path(path).name == f"{detected_type}__owner__repo.json"
    assert plan["repo_type"] == detected_type
    assert plan["endpoint"] == "https://modelscope.cn"


def test_auto_repo_type_preserves_endpoint_selection(
    hub_environment, tmp_path, monkeypatch
):
    """A model probe must not pin the subsequent dataset probe to its site."""
    probes = []

    def resolve(api, repo_id, *, repo_type):
        assert api.legacy.endpoint == "https://modelscope.cn"
        probes.append(repo_type)
        return (
            "https://modelscope.cn" if repo_type == "model" else "https://modelscope.ai"
        )

    monkeypatch.setattr(HubApi, "resolve_endpoint_for_read", resolve)
    monkeypatch.setattr(
        HubApi, "repo_exists", lambda api, repo_id, repo_type: repo_type == "dataset"
    )

    def list_files(api, *args, **kwargs):
        assert api.legacy.endpoint == "https://modelscope.ai"
        return []

    monkeypatch.setattr(HubApi, "list_repo_files", list_files)
    path = ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
        repo_id="owner/repo", repo_type="auto"
    )
    assert probes == ["model", "dataset"]
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    assert plan["repo_type"] == "dataset"
    assert plan["endpoint"] == "https://modelscope.ai"


@pytest.mark.parametrize(
    "exists,error_type,message",
    [(True, ValueError, "同时存在"), (False, NotExistError, "未找到可访问")],
)
def test_auto_repo_type_rejects_ambiguous_or_missing_repo(
    exists, error_type, message, hub_environment, tmp_path, monkeypatch
):
    """Never choose a type or enumerate files when detection is inconclusive."""
    if not exists:
        monkeypatch.delenv("MODELSCOPE_ENDPOINT")
    monkeypatch.setattr(HubApi, "repo_exists", lambda *args: exists)
    monkeypatch.setattr(
        HubApi,
        "list_repo_files",
        lambda *args, **kwargs: pytest.fail("Detection failed; do not list files"),
    )
    output = tmp_path / "plan.json"
    with pytest.raises(error_type, match=message):
        ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
            repo_id="owner/repo", output=str(output)
        )
    assert not output.exists()


@pytest.mark.parametrize(
    "failed_type,error_type",
    [("model", NetworkError), ("dataset", PermissionDeniedError)],
)
def test_auto_repo_type_propagates_probe_errors(
    error_type, failed_type, hub_environment, tmp_path, monkeypatch
):
    """A failed second probe must not silently select an already-found model."""
    error = error_type("probe failed")

    def repo_exists(api, repo_id, repo_type):
        if repo_type == failed_type:
            raise error
        return True

    monkeypatch.setattr(HubApi, "repo_exists", repo_exists)
    monkeypatch.setattr(
        HubApi,
        "list_repo_files",
        lambda *args, **kwargs: pytest.fail("Detection failed; do not list files"),
    )
    output = tmp_path / "plan.json"
    with pytest.raises(error_type) as caught:
        ModelScopeDownloader(cache_dir=str(tmp_path / "cache")).generate_plan(
            repo_id="owner/repo", output=str(output)
        )
    assert caught.value is error
    assert not output.exists()


@pytest.mark.parametrize(
    "data",
    [
        '{"kind":"sync","schema_version":1,"files":[]}',
        '{"kind":"download","schema_version":2,"files":[]}',
        '{"files":[],"files":[]}',
        '{"files":[{"path":"../bad","url":"https://example.org"}]}',
        '{"files":[{"path":"a","url":"https://a"},{"path":"a/b","url":"https://b"}]}',
    ],
)
def test_reject_bad_plan_before_download(data, tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(data)
    with pytest.raises(ValueError):
        ModelScopeDownloader().download_from_plan(
            str(path), local_dir=str(tmp_path / "out")
        )
    assert not (tmp_path / "out").exists()


def test_signed_redirect_and_plan_digest(hub_environment, tmp_path, monkeypatch):
    from modelscope_hub import FileInfo

    from ms_io.download import downloader
    from ms_io.download.plan import load_plan

    monkeypatch.setattr(
        HubApi,
        "list_repo_files",
        lambda *a, **kw: [FileInfo(path="weights.bin", size=3)],
    )
    urls = iter(
        ["https://example.org/bin?sig=old", "https://example.org/bin?sig=fresh"]
    )
    monkeypatch.setattr(downloader, "_resolve_raw_url", lambda *a, **kw: next(urls))
    client = ModelScopeDownloader()
    path = Path(client.generate_plan(repo_id="ms://owner/repo", repo_type="model"))
    assert "sig=old" not in path.read_text()
    plan = load_plan(str(path))
    assert plan["files"][0]["refresh_raw"]

    def serve(request):
        assert request.url.params["sig"] == "fresh"
        return httpx.Response(200, content=b"abc")

    with httpx.Client(transport=httpx.MockTransport(serve)) as session:
        client._session = session
        result = client.download_from_plan(
            str(path), local_dir=str(tmp_path / "out"), allow_raw_direct=True, workers=1
        )
        assert result["success"] == 1
    assert (tmp_path / "out/weights.bin").read_bytes() == b"abc"
    plan["files"][0]["path"] = "other"
    path.write_text(json.dumps(plan))
    with pytest.raises(ValueError, match="摘要"):
        load_plan(str(path))
