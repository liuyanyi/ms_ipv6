"""S0 and S1 negative cases on the actual HTTP boundary."""

import json

import httpx
import pytest

from ms_io.sync.http import RemoteError
from ms_io.sync.ms import ModelScope, parse_offer
from ms_io.sync.snapshot import inspect_target, plan_from_sites

from .hub import SOURCE_SHA, sha


def test_lfs_only_explicit_exact_positive_objects(peer):
    expected = sha(b"abc")
    ok = {"oid": expected, "size": 3}
    assert parse_offer({"objects": [ok]}, expected, 3) is None
    href = "https://signed.test/upload?sig=secret"
    assert (
        parse_offer(
            {"objects": [{**ok, "actions": {"upload": {"href": href}}}]}, expected, 3
        )
        == href
    )
    for entries in (
        None,
        [],
        [ok, ok],
        [{"size": 3}],
        [{"oid": expected}],
        [{**ok, "size": 4}],
        [{**ok, "error": {"code": 404, "message": "secret"}}],
        [{**ok, "actions": None}],
        [{**ok, "actions": {"upload": {}}}],
        [{**ok, "actions": {"upload": {"href": "http://example.org/secret"}}}],
    ):
        with pytest.raises(ValueError) as result:
            parse_offer({"objects": entries}, expected, 3)
        assert "secret" not in str(result.value)


def test_hf_fixed_pagination_and_missing_page(peer):
    hub, client = peer
    hf, ms = hub.connect(client)

    def paging(req):
        if "/tree/" not in req.url.path:
            return None
        names = list(hub.hf[SOURCE_SHA])
        page = names[2:] if "cursor" in req.url.params else names[:2]
        headers = (
            {}
            if page == names[2:]
            else {
                "Link": f'<https://hf.test/api/models/test/model/tree/{SOURCE_SHA}?recursive=true&cursor=123>; rel="next"'
            }
        )
        return httpx.Response(
            200,
            json=[
                {"path": p, "type": "file", "size": len(hub.hf[SOURCE_SHA][p])}
                for p in page
            ],
            headers=headers,
        )

    hub.fail = paging
    assert plan_from_sites(hf, ms)["summary"]["files"] == 4
    hub.fail = lambda r: (
        httpx.Response(200, json=[]) if "/tree/" in r.url.path else None
    )
    with pytest.raises(ValueError, match="不完整"):
        hf.snapshot(None)
    hub.fail = lambda r: (
        httpx.Response(
            200, json=[], headers={"Link": '<https://evil.test/a?cursor=x>; rel="next"'}
        )
        if "/tree/" in r.url.path
        else None
    )
    with pytest.raises(ValueError, match="站点"):
        hf.snapshot(None)


@pytest.mark.parametrize(
    ("metadata", "storage"),
    [
        ({"oid": "b" * 40, "lfs": {"size": 3}}, "lfs"),
        ({"oid": "b" * 40, "xetHash": "c" * 64}, "unknown"),
        ({}, "unknown"),
    ],
)
def test_hf_never_downloads_lfs_or_ambiguous_files_to_fill_digests(
    peer, metadata, storage
):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.hf[SOURCE_SHA] = {"config.json": b"abc"}

    def tree(req):
        if "/tree/" in req.url.path:
            return httpx.Response(
                200,
                json=[{"path": "config.json", "type": "file", "size": 3, **metadata}],
            )

    hub.fail = tree
    plan = plan_from_sites(hf, ms, hash_budget=10**12)
    assert plan["files"][0]["source"]["storage"] == storage
    assert plan["summary"]["blocked"] == 1
    assert not any("/resolve/" in r.url.path for r in hub.requests)


@pytest.mark.parametrize("is_lfs", [True, None])
def test_ms_only_hashes_confirmed_git_files_even_with_rehash(peer, is_lfs):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.history[hub.head]["LICENSE"] = (b"line\r\n", hub.head, is_lfs)
    hub.no_digest = {"LICENSE"}
    plan = plan_from_sites(hf, ms, allow=["LICENSE"])
    assert plan["summary"]["blocked"] == 1
    for rehash in (False, True):
        result = inspect_target(ms, plan, hash_budget=10**12, rehash=rehash)
        assert result["unverifiable"] == ["LICENSE"] and not result["verified"]
        assert result["hash_bytes"] == 0
    hub.no_digest.clear()
    result = inspect_target(ms, plan, rehash=True)
    assert result["verified"] and result["evidence"] == {"LICENSE": "ms"}
    assert not any(r.url.path.endswith("/repo") for r in hub.requests)


@pytest.mark.parametrize("is_lfs", [True, None])
def test_control_files_must_be_git_before_reading(peer, is_lfs):
    hub, client = peer
    hf, ms = hub.connect(client)
    hub.history[hub.head][".sync/lock.json"] = (b"{}", hub.head, is_lfs)
    with pytest.raises(ValueError, match="普通 Git"):
        plan_from_sites(hf, ms)
    assert not any(r.url.path.endswith("/repo") for r in hub.requests)


def test_ms_directory_null_missing_truncation_and_root_authority(peer, monkeypatch):
    hub, client = peer
    _, ms = hub.connect(client)
    hub.update({"file": b"root"})
    assert list(ms.tree(hub.head)) == ["file"]
    assert not any("Root" in r.url.params for r in hub.requests)
    monkeypatch.setattr("ms_io.sync.ms.DIRECTORY_LIMIT", 2)
    for data in (
        {},
        {"Files": None},
        {"Files": [], "TotalCount": 1},
        {"Files": [], "HasMore": True},
        {"Files": [{}, {}]},
    ):
        hub.fail = lambda r, data=data: httpx.Response(
            200, json={"Code": 200, "Data": data}
        )
        with pytest.raises(ValueError, match="截断"):
            ms.tree(hub.head)


def test_auth_errors_throttle_timeout_and_api_failure_safe(peer):
    hub, client = peer
    _, ms = hub.connect(client)
    for status in (403, 404, 429, 503):
        hub.fail = lambda r, s=status: httpx.Response(
            s, json={"Message": "signed-secret", "Success": False}
        )
        with pytest.raises(RemoteError) as err:
            ms.head(allow_missing=True)
        assert err.value.status == status and "secret" not in str(err.value)
    hub.fail = lambda r: httpx.Response(
        200, json={"Success": False, "Message": "signed-secret"}
    )
    with pytest.raises(RemoteError):
        ms.commit("master", [], "test")

    def timeout(req):
        raise httpx.ReadTimeout("signed-secret")

    hub.fail = timeout
    with pytest.raises(RemoteError) as exc:
        ms.head()
    assert exc.value.transient and "secret" not in str(exc.value)


def test_no_credentials_on_redirect_or_put_redirect(peer):
    hub, client = peer
    hf, ms = hub.connect(client)

    def redirect(r):
        if r.url.host == "cdn.test":
            assert "authorization" not in r.headers and "cookie" not in r.headers
            return httpx.Response(200, content=b"abc")
        return httpx.Response(
            307,
            headers={
                "location": "https://cdn.test/file?sig=signed-secret",
                "set-cookie": "token=secret; Domain=.test",
            },
        )

    hub.fail = redirect
    assert b"".join(hf.read(SOURCE_SHA, "a.bin", 3)) == b"abc"
    with pytest.raises(RemoteError, match="307"):
        ms.put("https://upload.test/url", 3, [b"abc"])
    assert len(hub.requests) == 3


def test_untrusted_state_and_visibility_do_not_degrade_to_empty(peer):
    hub, client = peer
    hf, ms = hub.connect(client)
    with pytest.raises(ValueError, match="分支"):
        ms.head("v0")
    hub.update({".sync/manifest.json": b"{}"})
    with pytest.raises(ValueError, match="基线"):
        plan_from_sites(hf, ms, ignore=[".sync/"])
    hub.update({".sync/lock.json": json.dumps({"plan_id": "abc"}).encode()})
    with pytest.raises(ValueError, match="本工具"):
        plan_from_sites(hf, ms)
    hub.visibility = None
    with pytest.raises(ValueError, match="可见性"):
        ms.head()


def test_missing_without_token_cannot_be_planned_for_creation(peer, monkeypatch):
    hub, client = peer
    monkeypatch.delenv("MODELSCOPE_API_TOKEN")
    ms = ModelScope(client, "ms://test/copy")
    hub.fail = lambda req: httpx.Response(404, json={"Code": 10010205001})
    with pytest.raises(RemoteError):
        ms.head(allow_missing=True)
