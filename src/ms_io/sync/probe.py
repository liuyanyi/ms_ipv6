"""Opt-in, small S0 protocol experiments. Never target an existing model."""

import argparse
import hashlib
import json
import secrets
import time
from importlib.metadata import version
from pathlib import Path

import httpx

from ..plans import canonical, digest, read_plan
from .actions import inline, pointer
from .http import RemoteError
from .model import File, Head, hex_id, now, validate_paths
from .ms import ModelScope

DELAYS = {"now": 0, "1h": 3600, "24h": 86400}
SIZE = 128 * 1024


def private_head(ms: ModelScope) -> Head:
    """Restrict all S0 writes to an explicitly designated private test model."""
    if not ms.headers or "deepseek-v4.1-flash-1017-trellismx" in ms.repo.lower():
        raise ValueError("仅允许用令牌访问独立私有测试仓")
    head = ms.head()
    if head.visibility != "private" or not head.commit:
        raise ValueError("拒绝在非私有仓库执行实验")
    return head


def _blob(seed: str) -> bytes:
    return hashlib.shake_256(bytes.fromhex(hex_id(seed))).digest(SIZE)


def _report(ms: ModelScope) -> dict:
    return {
        "sdk": version("modelscope-hub"),
        "site": ms.site,
        "target_fingerprint": digest(ms.uri),
        "time": now(),
    }


def stage(ms: ModelScope, directory: Path, *, delay: str | None = None) -> list[dict]:
    """PUT selected independent samples. Journal each and exit without a commit."""
    if delay is not None and delay not in DELAYS:
        raise ValueError("未知样本间隔")
    head = private_head(ms)
    directory.mkdir(parents=True, exist_ok=False)
    results = []
    for label in DELAYS if delay is None else [delay]:
        seed = secrets.token_hex(32)
        blob = _blob(seed)
        sha = hashlib.sha256(blob).hexdigest()
        if private_head(ms) != head:
            raise ValueError("实验期间分支已移动")
        url = ms.negotiate(sha, SIZE)
        if url is None:
            raise ValueError("随机对象意外命中，无法作为未引用样本")
        ms.put(url, SIZE, [blob])
        receipt = {
            **_report(ms),
            "delay": label,
            "sha256": sha,
            "size": SIZE,
            "start": head.commit,
            "branch_fingerprint": digest(head.branch),
            "uploaded_at": time.time(),
            "put_bytes": SIZE,
        }
        with (directory / f"{label}.json").open("xb") as f:
            f.write(canonical({**receipt, "seed": seed}))
        results.append(receipt)
    return results


def _publish(ms: ModelScope, head: Head, ops: list[dict], sha: str) -> Head:
    """Post just once, even if the reply is lost or the branch is slow to update."""
    try:
        expected = ms.commit(head.branch, ops, "ms-io S0 " + sha[:24])
    except RemoteError as exc:
        if not exc.transient:
            raise
        expected = None
    for delay in (0, 1, 2, 4, 6, 10, 12):
        time.sleep(delay)
        try:
            after = private_head(ms)
        except RemoteError as exc:
            if exc.transient:
                continue
            raise
        if after.branch != head.branch:
            raise ValueError("测试仓默认分支已改变")
        if after.commit != head.commit:
            if expected and after.commit != expected:
                raise ValueError("实验期间分支发生计划外变化")
            return after
    raise ValueError("提交结果不明，重查后再恢复")


def resume(ms: ModelScope, directory: Path, label: str, *, cross: bool = False) -> dict:
    """Renegotiate in a fresh process, publish byte fixtures once, then independently read back."""
    head = private_head(ms)
    receipt = read_plan(str(directory / f"{label}.json"))
    if (
        receipt["site"] != ms.site
        or receipt["delay"] != label
        or (receipt["target_fingerprint"] == digest(ms.uri)) == cross
    ):
        raise ValueError("实验样本与目标不一致")
    if not cross and digest(head.branch) != receipt["branch_fingerprint"]:
        raise ValueError("测试仓默认分支已改变")
    age = time.time() - receipt["uploaded_at"]
    if age < DELAYS[label]:
        raise ValueError("未达到样本的最短等待时间")
    blob = _blob(receipt["seed"])
    sha = hashlib.sha256(blob).hexdigest()
    if sha != receipt["sha256"] or receipt["size"] != SIZE:
        raise ValueError("实验样本摘要不符")
    if cross:
        proof = read_plan(str(directory / f"{label}.result.json"))
        if (
            proof["sha256"] != sha
            or not proof["verified"]
            or proof["target_fingerprint"] != receipt["target_fingerprint"]
        ):
            raise ValueError("跨仓实验需先在原私有测试仓验证同一对象")
    prefix = f"ms-io-s0/{sha[:24]}/"
    files = {
        "probe.bin": blob,
        "crlf.txt": b"a\r\nb\r\n",
        "empty.txt": b"",
        "bytes.dat": b"\x00\xff\r\n\x80",
    }
    before = ms.tree(hex_id(head.commit, 40))
    validate_paths(set(before) | {prefix + k for k in files})
    present = {p for p in before if p.startswith(prefix)}
    suffix = "cross" if cross else "result"
    report_file = directory / f"{label}.{suffix}.json"
    attempt = directory / f"{label}.{suffix}.attempt.json"
    result = {
        **_report(ms),
        "sha256": sha,
        "size": SIZE,
        "delay": label,
        "age_seconds": age,
        "cross_repo": cross,
        "retransmitted_bytes": 0,
        "verified": False,
        "start": head.commit,
        "stage_commit": receipt["start"],
        "attributes_sha256": before[".gitattributes"].sha256
        if ".gitattributes" in before
        else None,
    }
    if present:
        if present != {prefix + k for k in files}:
            raise ValueError("测试路径已被部分占用")
        result["negotiation"] = "already_published"
    else:
        if attempt.exists() or report_file.exists():
            raise ValueError(
                "已有提交尝试但文件尚不可见，禁止重复提交。请核对测试仓或改用新样本"
            )
        url = ms.negotiate(sha, SIZE)
        result["negotiation"] = "hit" if url is None else "miss"
        if url is not None:
            if private_head(ms) != head:
                raise ValueError("实验期间分支已移动")
            ms.put(url, SIZE, [blob])
            result["retransmitted_bytes"] = SIZE
        ops = [pointer(prefix + "probe.bin", File(SIZE, sha, "lfs", "computed"))]
        ops.extend(inline(prefix + k, v) for k, v in files.items() if k != "probe.bin")
        if private_head(ms) != head:
            raise ValueError("实验期间分支已移动")
        # Preserve the first negotiation independently of subsequent read-only checks.
        with attempt.open("xb") as stream:
            stream.write(canonical(result))
        head = _publish(ms, head, ops, sha)
    tree = ms.tree(hex_id(head.commit, 40))
    result["commit"] = head.commit
    result["readback"] = {}
    for name, data in files.items():
        path = prefix + name
        expected = hashlib.sha256(data).hexdigest()
        f = tree.get(path)
        observed = None
        if f and f.size <= SIZE:
            raw = b"".join(ms.read(hex_id(head.commit, 40), path, f.size))
            observed = hashlib.sha256(raw).hexdigest()
        result["readback"][name] = {
            "expected": expected,
            "actual": observed,
            "size": f.size if f else None,
            "platform": f.sha256 if f else None,
            "storage": f.storage if f else None,
            "match": bool(
                f
                and f.size == len(data)
                and observed == expected
                and f.sha256 in (None, expected)
            ),
        }
    result["verified"] = (
        all(v["match"] for v in result["readback"].values())
        and private_head(ms) == head
    )
    if not report_file.exists() or not read_plan(str(report_file)).get("verified"):
        report_file.write_bytes(canonical(result))
    return result


def main() -> None:
    """Run an explicitly selected S0 experiment, without loading any dotenv files implicitly."""
    parser = argparse.ArgumentParser(
        description="S0，独立私有测试仓专用。stage 默认上传三个 128 KiB 对象，可用 --delay 选一个。resume/cross 会提交测试文件。"
    )
    parser.add_argument("operation", choices=["stage", "resume", "cross"])
    parser.add_argument("target", help="独立且允许写入的 ms://owner/test-model")
    parser.add_argument("--confirm-private-test", action="store_true", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--delay", choices=DELAYS)
    args = parser.parse_args()
    if args.operation != "stage" and args.delay is None:
        parser.error("resume/cross 必须指定 --delay")
    events: list[dict] = []
    with httpx.Client(timeout=60) as client:
        try:
            ms = ModelScope(client, args.target)
            ms.trace = events.append
            result: list[dict] | dict
            if args.operation == "stage":
                result = stage(ms, args.directory, delay=args.delay)
            else:
                result = resume(
                    ms, args.directory, args.delay, cross=args.operation == "cross"
                )
            print(json.dumps(result, indent=2))
            if isinstance(result, dict) and not result["verified"]:
                raise SystemExit(2)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.error(
                str(exc) if isinstance(exc, ValueError) else "实验文件或响应无效"
            )
        finally:
            if args.directory.is_dir() and events:
                with (args.directory / "protocol.jsonl").open("ab") as stream:
                    stream.write(
                        canonical(
                            {
                                "time": now(),
                                "operation": args.operation,
                                "delay": args.delay,
                                "responses": events,
                            }
                        )
                        + b"\n"
                    )


if __name__ == "__main__":
    main()
