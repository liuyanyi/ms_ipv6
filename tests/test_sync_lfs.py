"""Regression coverage for the two distinct ModelScope LFS batch protocols."""

import base64
import json

import httpx
import pytest

from ms_io.sync.http import RemoteError
from ms_io.sync.ms import parse_offer

from .hub import sha

OID = sha(b"abc")
OBJ = {"oid": OID, "size": 3}
EMPTY = {"objects": [], "reused-objects": []}


def test_explicit_reuse_requires_one_matching_error_free_object():
    assert parse_offer({**EMPTY, "reused-objects": [OBJ]}, OID, 3) is None
    for invalid in (
        EMPTY,
        {"reused-objects": [OBJ]},
        {"objects": [OBJ], "reused-objects": [OBJ]},
        {**EMPTY, "reused-objects": [{**OBJ, "size": 2}]},
        {**EMPTY, "reused-objects": [{**OBJ, "oid": "a" * 64}]},
        {**EMPTY, "reused-objects": [{**OBJ, "error": {}}]},
        {**EMPTY, "reused-objects": [OBJ, OBJ]},
        {**EMPTY, "reused-objects": [OBJ], "Success": False},
    ):
        with pytest.raises(ValueError):
            parse_offer(invalid, OID, 3)


def test_partial_upload_offer_does_not_trigger_whole_put():
    full = {
        "href": "https://upload.test/object",
        "offset": 0,
        "upload_parameters": {},
        "upload_header": {"Range": "bytes=0-"},
    }

    def offer(**changes):
        obj = {**OBJ, "actions": {"upload": {**full, **changes}}}
        return parse_offer({"objects": [obj], "reused-objects": []}, OID, 3)

    assert offer() == full["href"]
    for update in (
        {"offset": 2},
        {"offset": False},
        {"offset": "0"},
        {"upload_header": {"Range": "bytes=1-"}},
        {"upload_parameters": {"part": 2}},
        {"header": {"Authorization": "secret"}},
    ):
        with pytest.raises(ValueError, match="部分上传"):
            offer(**update)


def git_probe(peer, monkeypatch, *, obj=None, length=3, href=None, login=True):
    """Build the REST omission, Git download action and signed CDN redirect."""
    hub, client = peer
    monkeypatch.setenv("MODELSCOPE_LFS_ENDPOINT", "https://lfs.test")
    _, ms = hub.connect(client)
    trace = []
    ms.trace = trace.append
    download = {
        "href": href or "https://lfs.test/file?signed-secret",
        "header": {"Authorization": "Bearer object-secret"},
    }

    def respond(req):
        if req.url.path == "/api/v1/login":
            assert json.loads(req.content) == {"AccessToken": "ms-secret"}
            assert req.headers["Authorization"] == "Bearer ms-secret"
            data = {"Username": "test", "AccessToken": "git-secret"} if login else {}
            return httpx.Response(200, json={"Data": data})
        if req.url.path == "/test/copy.git/info/lfs/objects/batch":
            assert req.url.host == "ms.test" and req.method == "POST"
            assert "cookie" not in req.headers
            assert (
                req.headers["Authorization"]
                == "Basic " + base64.b64encode(b"test:git-secret").decode()
            )
            assert json.loads(req.content) == {
                "objects": [OBJ],
                "operation": "download",
                "transfers": ["basic"],
            }
            item = {**OBJ, "actions": {"download": download}} if obj is None else obj
            return httpx.Response(200, json={"objects": [item]})
        if req.url.path.endswith("/info/lfs/objects/batch"):
            assert req.headers["Authorization"] == "Bearer ms-secret"
            assert json.loads(req.content)["operation"] == "upload"
            return httpx.Response(200, json={"Data": EMPTY})
        if req.url.host == "lfs.test":
            assert req.method == "HEAD" and "cookie" not in req.headers
            assert req.headers["Authorization"] == "Bearer object-secret"
            return httpx.Response(
                302, headers={"Location": "https://cdn.test/signed-secret"}
            )
        if req.url.host == "cdn.test":
            assert req.method == "HEAD" and "cookie" not in req.headers
            assert "Authorization" not in req.headers
            return httpx.Response(200, headers={"Content-Length": str(length)})
        raise AssertionError("unexpected request")

    hub.fail = respond
    return ms, hub.requests, trace


def test_omitted_object_requires_git_lfs_and_head_without_credential_leaks(
    peer, monkeypatch
):
    ms, requests, trace = git_probe(peer, monkeypatch)
    assert ms.negotiate(OID, 3) is None
    assert ms.negotiate(OID, 3) is None
    assert sum(r.url.path == "/api/v1/login" for r in requests) == 1
    assert [r.method for r in requests].count("HEAD") == 4
    assert "secret" not in json.dumps(trace) and OID not in json.dumps(trace)


@pytest.mark.parametrize(
    "overrides",
    [
        {"length": 4},
        {"login": False},
        {"href": "https://evil.test/object"},
        {"obj": {**OBJ, "error": {"code": 404}}},
        {"obj": {**OBJ, "actions": {}}},
        {
            "obj": {
                **OBJ,
                "size": 4,
                "actions": {"download": {"href": "https://lfs.test/file"}},
            }
        },
        {
            "obj": {
                **OBJ,
                "Success": False,
                "actions": {"download": {"href": "https://lfs.test/file"}},
            }
        },
    ],
)
def test_missing_or_wrong_git_proof_fails_closed(peer, monkeypatch, overrides):
    ms, requests, trace = git_probe(peer, monkeypatch, **overrides)
    with pytest.raises((ValueError, RemoteError)) as exc:
        ms.negotiate(OID, 3)
    assert "secret" not in str(exc.value) + json.dumps(trace)
    assert not any(r.method == "PUT" or r.url.host == "evil.test" for r in requests)
