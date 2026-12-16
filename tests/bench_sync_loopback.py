"""Run with python -m tests.bench_sync_loopback. No external services or models.

Report end-to-end transfer wall time, client CPU seconds and working set in MiB.
The parent serves both HTTPS endpoints and never buffers an entire object.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import ipaddress
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BLOCK = 65536
MIB = 1024 * 1024


def written_bytes():
    """Count filesystem writes attributed to this client process on Linux."""
    if sys.platform.startswith("linux"):
        for line in Path("/proc/self/io").read_text().splitlines():
            if line.startswith("write_bytes:"):
                return int(line.split()[1])
    return None


def blocks(size, index):
    """Stream deterministic bytes, including a non-aligned final block."""
    count, remaining = divmod(size, BLOCK)
    block = bytes([index]) * BLOCK
    for _ in range(count):
        yield block
    if remaining:
        yield block[:remaining]


def working_set():
    """Return current RSS and process high-water mark in bytes."""
    if sys.platform.startswith("linux"):
        values = {}
        for line in Path("/proc/self/status").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in {"VmRSS", "VmHWM"}:
                values[key] = int(value.split()[0]) * 1024
        return values["VmRSS"], values["VmHWM"]
    if sys.platform != "win32":
        raise RuntimeError("Run on Windows or Linux")
    import ctypes.wintypes as w

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", w.DWORD),
            ("faults", w.DWORD),
            ("peak", ctypes.c_size_t),
            ("current", ctypes.c_size_t),
            ("unused", ctypes.c_size_t * 6),
        ]

    record = Counters()
    record.cb = ctypes.sizeof(record)
    proc = ctypes.windll.kernel32.GetCurrentProcess
    proc.restype = w.HANDLE
    f = ctypes.windll.psapi.GetProcessMemoryInfo
    f.argtypes = [w.HANDLE, ctypes.POINTER(Counters), w.DWORD]
    if not f(proc(), ctypes.byref(record), record.cb):
        raise OSError()
    return record.current, record.peak


def pump(cfg):
    """Run in a fresh client process with no access to real credentials."""
    import httpx

    from ms_io.sync.hf import HuggingFace
    from ms_io.sync.model import File, Head
    from ms_io.sync.ms import ModelScope
    from ms_io.sync.plan import make_plan
    from ms_io.sync.transfer import Transfer

    host = cfg["host"]
    if (
        not host.startswith("https://127.0.0.1:")
        or not host.rsplit(":", 1)[1].isdigit()
    ):
        raise ValueError("Only loopback endpoints are allowed")
    os.environ["MODELSCOPE_ENDPOINT"] = os.environ["HF_ENDPOINT"] = host
    context = ssl.create_default_context(cafile=cfg["cert"])
    with httpx.Client(verify=context, trust_env=False, timeout=45) as client:
        hf = HuggingFace(client, "hf://local/producer")
        ms = ModelScope(client, "ms://local/consumer")
        files = {
            f"{i}.bin": File(cfg["size"], s, "lfs", "hf-lfs")
            for i, s in enumerate(cfg["sha"])
        }
        plan = make_plan(
            source_uri=hf.uri,
            source_site=hf.site,
            ref=None,
            commit="a" * 40,
            source=files,
            target_uri=ms.uri,
            target_site=ms.site,
            head=Head("master", "private", "b" * 40),
            target={},
        )
        total = cfg["size"] * len(files)
        transfer = Transfer(
            hf, ms, plan, cfg["workers"], lambda: None, transfer_budget=total
        )
        assert not list(Path.cwd().iterdir())
        before, initial = working_set()
        free = shutil.disk_usage(".").free
        writes = written_bytes()
        start = time.perf_counter()
        cpu = time.process_time()
        actions = transfer.batch(1)
        elapsed = time.perf_counter() - start
        used = time.process_time() - cpu
        end, peak = working_set()
        final_writes = written_bytes()
        assert len(actions) == len(files)
        assert transfer.metrics.uploaded_bytes == total
        assert transfer.metrics.transfer_reserved_bytes == total
        assert not transfer.metrics.retry_read_bytes and not list(Path.cwd().iterdir())
        print(
            json.dumps(
                {
                    "workers": cfg["workers"],
                    "files": len(files),
                    "bytes": total,
                    "mib": total / MIB,
                    "elapsed": round(elapsed, 3),
                    "cpu": round(used, 3),
                    "rss_start": round(before / MIB, 2),
                    "rss_peak": round(peak / MIB, 2),
                    "peak_change": round((peak - initial) / MIB, 2),
                    "rss_after": round(end / MIB, 2),
                    "retry": transfer.metrics.retry_read_bytes,
                    "free_before": free,
                    "free_after": shutil.disk_usage(".").free,
                    "disk_write_bytes": (
                        final_writes - writes
                        if writes is not None and final_writes is not None
                        else None
                    ),
                }
            )
        )


def certs(d):
    """Create a short-lived server certificate trusted only by the local client."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "ms-io loopback")])
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .issuer_name(issuer)
        .subject_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    path = d / "public-cert.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = d / "local-key.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(path, private)
    return path, server_ctx


class Peer(BaseHTTPRequestHandler):
    """Generate fixed blocks and acknowledge each PUT only after digest verification."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def start(self, size):
        assert not self.headers.get("Authorization") and not self.headers.get("Cookie")
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()

    def do_GET(self):
        i = int(self.path.rsplit("/", 1)[-1].split(".")[0])
        self.start(self.server.size)
        for block in blocks(self.server.size, i):
            self.wfile.write(block)

    def do_POST(self):
        assert self.path.endswith("/info/lfs/objects/batch")
        item = json.loads(self.rfile.read(int(self.headers["Content-Length"])))[
            "objects"
        ][0]
        assert item["size"] == self.server.size
        item["actions"] = {
            "upload": {"href": self.server.root + "/objects/" + item["oid"]}
        }
        payload = json.dumps({"objects": [item]}).encode()
        self.start(len(payload))
        self.wfile.write(payload)

    def do_PUT(self):
        assert int(self.headers["Content-Length"]) == self.server.size
        sha = hashlib.sha256()
        remaining = self.server.size
        while remaining:
            size = min(remaining, BLOCK)
            b = self.rfile.read(size)
            assert len(b) == size
            sha.update(b)
            remaining -= len(b)
        assert self.path.endswith("/" + sha.hexdigest())
        self.server.ok.append(sha.hexdigest())
        self.start(0)


def drive(single_bytes=None):
    """Run a matrix or one object, measuring the client in a separate process."""
    cases = [
        (1, 1, 16 * MIB),
        (1, 1, 128 * MIB),
        (1, 4, 16 * MIB),
        (2, 4, 16 * MIB),
        (4, 4, 16 * MIB),
    ]
    if single_bytes is not None:
        if single_bytes <= 0:
            raise ValueError("Object size must be positive")
        cases = [(1, 1, single_bytes)]
    reports = []
    env = os.environ.copy()
    for key in (
        "HF_TOKEN",
        "HUGGINGFACE_API_TOKEN",
        "MODELSCOPE_API_TOKEN",
        "MODELSCOPE_LFS_ENDPOINT",
    ):
        env.pop(key, None)
    env.pop("PYTHONPATH", None)
    src = Path(__file__).resolve().parents[1] / "src"
    if (src / "ms_io").is_dir():
        env["PYTHONPATH"] = str(src)
    with tempfile.TemporaryDirectory() as root:
        d = Path(root).resolve()
        runner = Path(__file__).resolve()
        empty = d / "empty"
        empty.mkdir()
        cert, ctx = certs(d)
        with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as srv:
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            srv.root = "https://127.0.0.1:" + str(srv.server_port)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                for workers, count, size in cases:
                    srv.ok = []
                    srv.size = size
                    digests = []
                    for i in range(count):
                        h = hashlib.sha256()
                        for b in blocks(srv.size, i):
                            h.update(b)
                        digests.append(h.hexdigest())
                    cfg = {
                        "host": srv.root,
                        "size": srv.size,
                        "sha": digests,
                        "workers": workers,
                        "cert": str(cert),
                    }
                    result = subprocess.run(
                        [sys.executable, "-B", str(runner), "worker"],
                        input=json.dumps(cfg),
                        text=True,
                        stdout=subprocess.PIPE,
                        cwd=empty,
                        timeout=80 + count * size // (8 * MIB),
                        env=env,
                    )
                    result.check_returncode()
                    assert sorted(srv.ok) == sorted(digests)
                    data = json.loads(result.stdout)
                    reports.append(data)
            finally:
                srv.shutdown()
                thread.join()
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        pump(json.load(sys.stdin))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        sizes = parser.add_mutually_exclusive_group()
        sizes.add_argument("--single-mib", type=int, help="test a single object in MiB")
        sizes.add_argument("--single-bytes", type=int, help="test an exact object size")
        args = parser.parse_args()
        drive(
            args.single_mib * MIB if args.single_mib is not None else args.single_bytes
        )
