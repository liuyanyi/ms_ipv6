"""Replay saved hfms-bridge inventories offline. Output aggregate counters only."""

import argparse
import json
from collections import Counter
from pathlib import Path

from ms_io.plans import parse_json
from ms_io.sync.model import File, Head, hex_id
from ms_io.sync.plan import make_plan, validate_plan
from ms_io.sync.snapshot import compare


def source_files(entries, hashes):
    """Cross-check Git entries and LFS identities against the saved HF side."""
    source = {}
    for entry in entries:
        path = entry["rfilename"]
        info = hashes[path]
        if path in source or entry["size"] != info["size"]:
            raise ValueError("Duplicate source path or inconsistent size")
        lfs = entry.get("lfs")
        if lfs is not None and (
            lfs["size"] != info["size"]
            or (lfs.get("sha256") or lfs.get("oid")) != info["sha256"]
        ):
            raise ValueError("LFS metadata differs from the archived source")
        source[path] = File(
            entry["size"],
            info["sha256"],
            "lfs" if lfs else "git",
            "hf-lfs" if lfs else "computed",
            git_oid=entry["blobId"],
        )
    if source.keys() != hashes.keys():
        raise ValueError("Incomplete source tree")
    return source


def replay(entries, preview, verification):
    """Use placeholder origins and heads. No live credentials or HTTP clients."""
    commit = hex_id(verification["summary"]["commit"], 40)
    src = source_files(entries, verification["hf"])
    if source_files(entries, preview["hf"]) != src:
        raise ValueError("Archived source differs between snapshots")
    weights = {p for p in src if p.endswith(".safetensors")}
    result = {
        "files": len(src),
        "weights": len(weights),
        "bytes": sum(f.size for f in src.values()),
        "largest": max(f.size for f in src.values()),
    }
    for label, snapshot in (("before", preview), ("after", verification)):
        summary = snapshot["summary"]
        if (
            summary["commit"] != commit
            or summary["hf_files"] != len(src)
            or summary["ms_files"] != len(snapshot["ms"])
        ):
            raise ValueError("Snapshot count or revision differs")
        dst = {
            path: File(item["size"], item["sha256"], "unknown", "ms")
            for path, item in snapshot["ms"].items()
        }
        plan = make_plan(
            schema_version=1,  # Archived manifests already have both sides' digests.
            source_uri="hf://offline/source",
            source_site="https://hf.invalid",
            ref=commit,
            commit=commit,
            source=src,
            target_uri="ms://offline/target",
            target_site="https://ms.invalid",
            head=Head("master", "private", "0" * 40),
            target=dst,
        )
        diff = compare(validate_plan(plan), dst)
        result[label] = {
            "actions": dict(Counter(r["publish"] for r in plan["files"])),
            "matched": diff["matched"],
            "weights_matched": sum(src[p].matches(dst.get(p)) for p in weights),
            "verified": diff["verified"],
            "missing": len(diff["missing"]),
            "extra": len(diff["extra"]),
            "unverifiable": len(diff["unverifiable"]),
            "mismatch": len(diff["mismatch"]),
            "only_license_mismatch": [r["path"] for r in diff["mismatch"]]
            == ["LICENSE"],
            "skip_bytes": plan["summary"]["skip_bytes"],
            "logical_bytes": plan["summary"]["logical_bytes"],
        }
    return result


def main():
    """Read just three explicitly named local JSON files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    directory = parser.parse_args().directory
    names = ("files.json", "preview.json", "verification.json")
    try:
        result = replay(*(parse_json((directory / n).read_bytes()) for n in names))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        parser.error("Missing or inconsistent inventories")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
