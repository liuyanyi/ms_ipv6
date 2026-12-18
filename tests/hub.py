"""Small in-memory protocol peer for tests. Only HTTP requests cross the boundary."""

import base64
import hashlib
import json

import httpx

from ms_io.sync.git_refs import EMPTY_COMMIT, _create_request
from ms_io.sync.hf import HuggingFace
from ms_io.sync.model import LOCK
from ms_io.sync.ms import ModelScope

SOURCE = "hf://test/model"
TARGET = "ms://test/copy"
SOURCE_SHA = "a" * 40


def sha(data: bytes) -> str:
    """Return the digest of actual bytes."""
    return hashlib.sha256(data).hexdigest()


def git_oid(data: bytes) -> str:
    """Git identifies blobs by hashing the object header and raw file."""
    return hashlib.sha1(
        b"blob %d\0" % len(data) + data, usedforsecurity=False
    ).hexdigest()


class Hub:
    """Independent Git-like snapshots with changesets, LFS storage and failure injection."""

    def __init__(self):
        self.requests = []
        self.blobs = {}
        self.history = {}
        self.hf = {
            SOURCE_SHA: {
                "a.bin": b"abc",
                "same.bin": b"abc",
                "LICENSE": b"line\r\n",
                "empty.txt": b"",
            }
        }
        self.ref = SOURCE_SHA
        self.hf_branches = {}
        self.hf_metadata = {}
        self.visibility = 1
        self.exists = True
        self.branches = {}
        self.commits = []
        self.update({})
        self.fail = None
        self.lose = set()
        self.normalize = False
        self.unauthorized = False
        self.no_digest = set()

    @property
    def head(self):
        return self.branches["master"]

    def update(self, changes: dict, branch="master") -> str:
        """Simulate another writer with an immutable new commit."""
        data = self.history[self.branches[branch]].copy() if self.history else {}
        commit = f"{len(self.history) + 1:040x}"
        for path, value in changes.items():
            if value is None:
                del data[path]
            else:
                data[path] = (value, commit, False)
        self.history[commit] = data
        self.branches[branch] = commit
        return commit

    def files(self, branch="master") -> dict:
        """Read the visible target tree without redirects or stale caches."""
        return {k: v[0] for k, v in self.history[self.branches[branch]].items()}

    def connect(self, client: httpx.Client) -> tuple[HuggingFace, ModelScope]:
        """Bind the provider clients to the mocked HTTP peer."""
        return HuggingFace(client, SOURCE), ModelScope(client, TARGET)

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.requests.append(r)
        path = r.url.path
        params = r.url.params
        if self.fail:
            response = self.fail(r)
            if response is not None:
                return response
        if r.url.host == "hf.test":
            assert r.headers["authorization"] == "Bearer hf-secret"
            assert "cookie" not in r.headers
            assert r.method == "GET"
            if path == "/api/models/test/model/refs":
                return httpx.Response(
                    200,
                    json={
                        "branches": [
                            {
                                "name": name,
                                "ref": "refs/heads/" + name,
                                "targetCommit": tip,
                            }
                            for name, tip in {
                                "main": self.ref,
                                **self.hf_branches,
                            }.items()
                        ],
                        "tags": [
                            {
                                "name": "main",
                                "ref": "refs/tags/main",
                                "targetCommit": "d" * 40,
                            }
                        ],
                    },
                )
            if path.startswith("/api/models/test/model/tree/"):
                commit = path.split("/")[-1]
                rows = []
                for name, data in self.hf[commit].items():
                    f = {
                        "path": name,
                        "size": len(data),
                        "oid": git_oid(data),
                        "type": "file",
                    }
                    if name.endswith(".bin"):
                        f["lfs"] = {"oid": sha(data), "size": len(data)}
                        f["xetHash"] = "c" * 64
                    rows.append(f)
                return httpx.Response(200, json=rows)
            if path.startswith("/test/model/resolve/"):
                _, _, _, _, commit, name = path.split("/", 5)
                return httpx.Response(
                    200,
                    content=self.hf[commit][name],
                    headers={"x-repo-commit": commit},
                )
            assert path.startswith("/api/models/test/model")
            ref = path.partition("/revision/")[2]
            tip = self.hf_branches.get(ref, ref if ref in self.hf else self.ref)
            return httpx.Response(
                200,
                json={
                    **self.hf_metadata,
                    "sha": tip,
                    "siblings": [{"rfilename": p} for p in self.hf[tip]],
                },
            )
        if r.url.host == "upload.test":
            assert "cookie" not in r.headers and "authorization" not in r.headers
            assert r.method == "PUT"
            assert int(r.headers["content-length"]) == len(r.content)
            assert "transfer-encoding" not in r.headers
            self.blobs[path[1:]] = r.content
            return httpx.Response(200)
        assert r.url.host == "ms.test"
        assert r.headers["cookie"] == "m_session_id=ms-secret"
        assert r.headers["authorization"] == "Bearer ms-secret"
        if self.unauthorized:
            return httpx.Response(403, json={"Message": "private-secret"})
        if path == "/api/v1/models":
            assert r.method == "POST" and not self.exists
            body = json.loads(r.content)
            assert body == {
                "Path": "test",
                "Name": "copy",
                "Visibility": 1,
                "License": "Apache-2.0",
            }
            self.exists = True
            return httpx.Response(200, json={"Success": True})
        if not self.exists:
            return httpx.Response(404, json={"Code": 10010205001, "Success": False})
        if path.endswith("/revisions"):
            data = {
                "RevisionMap": {
                    "Branches": [
                        {"Revision": name, "Sha": tip}
                        for name, tip in self.branches.items()
                    ],
                    "Tags": [{"Revision": "v0", "Sha": self.head}],
                }
            }
        elif path.endswith("/repo/files"):
            assert params["Recursive"] == "False"
            root = params.get("Root", "")
            prefix = root + "/" if root else ""
            listing = {}
            for name, (value, changed, lfs) in self.history[params["Revision"]].items():
                if not name.startswith(prefix):
                    continue
                relative = name[len(prefix) :]
                if "/" in relative:
                    folder = prefix + relative.split("/")[0]
                    listing[folder] = {"Path": folder, "Type": "tree"}
                else:
                    listing[name] = {
                        "Path": name,
                        "Type": "blob",
                        "Size": len(value),
                        "IsLFS": lfs,
                        "Revision": changed,
                        "Sha256": None if name in self.no_digest else sha(value),
                    }
            data = {
                "Files": list(listing.values()),
                "LatestCommitter": {"ShortId": params["Revision"][:8]},
            }
        elif path.endswith("/repo"):
            return httpx.Response(
                200, content=self.history[params["Revision"]][params["FilePath"]][0]
            )
        elif path.endswith("/info/lfs/objects/batch"):
            assert r.method == "POST"
            obj = json.loads(r.content)["objects"][0]
            if obj["oid"] not in self.blobs:
                obj["actions"] = {
                    "upload": {
                        "href": "https://upload.test/"
                        + obj["oid"]
                        + "?token=signed-secret"
                    }
                }
            data = {"objects": [obj]}
        elif any(path.endswith("/commit/" + name) for name in self.branches):
            assert r.method == "POST"
            payload = json.loads(r.content)
            label = payload["commit_message"].split(" ")[1]
            self.commits.append(payload)
            branch = path.partition("/commit/")[2]
            commit = self.update({}, branch)
            tree = self.history[commit]
            for action in payload["actions"]:
                name = action["path"]
                assert (name in tree) == (action["action"] != "create"), name
                if action["action"] == "delete":
                    del tree[name]
                    continue
                lfs = action["type"] == "lfs"
                if lfs:
                    raw = self.blobs[action["sha256"]]
                else:
                    assert action["encoding"] == "base64"
                    raw = base64.b64decode(action["content"], validate=True)
                assert len(raw) == action["size"]
                if self.normalize:
                    raw = raw.replace(b"\r\n", b"\n")
                tree[name] = (raw, commit, lfs)
            if label in self.lose:
                raise httpx.ReadTimeout("signed-secret")
            data = {"CommitId": commit}
        else:
            assert path.startswith("/api/v1/models/test/")
            data = {
                "Visibility": self.visibility,
                "Revision": "master",
                "IsAccessible": True,
            }
        return httpx.Response(200, json={"Success": True, "Code": 200, "Data": data})


def packet(line):
    return f"{len(line) + 4:04x}".encode() + line


class GitPeer:
    """The normal REST peer still handles model metadata and file commits."""

    def __init__(self, hub, expected=("gpu/测试",)):
        self.hub = hub
        self.expected = expected
        self.name = expected[0] if expected else "unused"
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
        self.name = self.expected[self.pushes]
        assert self.name not in self.hub.branches
        assert req.content == _create_request(self.name)
        self.pushes += 1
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
