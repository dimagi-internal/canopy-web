#!/usr/bin/env python3
"""Per-platform build records and the release manifest.json built from them.

    manifest.py record   --platform windows-x86_64 --sha <sha> --installer X.exe --update X.exe \
                         [--signed] [--notarized] --out windows-x86_64.json
    manifest.py assemble --sha <sha> --committed-at <epoch> --built-at <iso> --records DIR --out manifest.json \
                         [--allow-partial]
    manifest.py next-step --sha <sha> [--force] --before "windows-x86_64" --ready "macos-arm64 windows-x86_64"

A record is what one build job knows: its files' sha256 + size and whether it was
ACTUALLY signed / notarized (macos/build_app.sh writes the same shape itself).
`assemble` is the publish job's: it refuses records for another sha or a missing
platform, so a manifest can never describe a half-built release — unless the publish
job says --allow-partial because a platform's build or smoke test failed: then the
manifest names only the platforms that passed (at least one), and canopy-web serves
nothing for the others at that sha (`runner_releases.artifact` answers None). The schema is the
contract of this module.

`next-step` says whether a release may replace the one that is out for the same sha.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

PLATFORMS = ("macos-arm64", "macos-x86_64", "windows-x86_64")


def file_entry(path: Path) -> dict:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"file": path.name, "sha256": h.hexdigest(), "size": path.stat().st_size}


def record(args) -> int:
    rec = {"platform": args.platform, "sha": args.sha,
           "installer": file_entry(Path(args.installer)), "update": file_entry(Path(args.update)),
           "signed": args.signed, "notarized": args.notarized}
    Path(args.out).write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rec))
    return 0


def assemble(args) -> int:
    artifacts = {}
    for path in sorted(Path(args.records).rglob("*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("platform") not in PLATFORMS:
            continue
        if rec.get("sha") != args.sha:
            raise SystemExit(f"{path}: record is for {rec.get('sha')}, not {args.sha}")
        if rec["platform"] in artifacts:
            raise SystemExit(f"{path}: a second record for {rec['platform']}")
        artifacts[rec["platform"]] = {
            "installer": rec["installer"], "update": rec["update"],
            "signed": bool(rec["signed"]), "notarized": bool(rec["notarized"]),
        }
    missing = [p for p in PLATFORMS if p not in artifacts]
    if missing and not (args.allow_partial and artifacts):
        raise SystemExit(f"no build record for {', '.join(missing)} — refusing a partial manifest")
    if missing:
        print(f"partial manifest: no {', '.join(missing)}", file=sys.stderr)
    manifest = {"sha": args.sha, "committed_at": int(args.committed_at), "built_at": args.built_at,
                "artifacts": {p: artifacts[p] for p in PLATFORMS if p in artifacts}}
    Path(args.out).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


def next_step(before: set[str], ready: set[str], force: bool = False) -> str:
    """What the publish job does with the platforms that are `ready`, when `before` is what is
    out for this sha (empty: nothing on record, which is not proof that nothing is out):

    - `publish`: upload, but never over a release that exists;
    - `replace`: upload over it, because every platform is ready, or one more than is out
      and none less; `force` does so without the one more;
    - `skip`: the release out there is as good or better;
    - `refuse`: `force`, but a platform that is out is not ready and would be taken away."""
    if force and before - ready:
        return "refuse"
    if (before or ready >= set(PLATFORMS)) and (ready > before or force):
        return "replace"
    return "skip" if before else "publish"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--platform", required=True, choices=PLATFORMS)
    r.add_argument("--sha", required=True)
    r.add_argument("--installer", required=True)
    r.add_argument("--update", required=True)
    r.add_argument("--signed", action="store_true")
    r.add_argument("--notarized", action="store_true")
    r.add_argument("--out", required=True)
    a = sub.add_parser("assemble")
    a.add_argument("--sha", required=True)
    a.add_argument("--committed-at", required=True)
    a.add_argument("--built-at", required=True)
    a.add_argument("--records", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--allow-partial", action="store_true",
                   help="publish the platforms that have a record (at least one) instead of refusing")
    n = sub.add_parser("next-step")
    n.add_argument("--sha", required=True)
    n.add_argument("--before", default="", help="platforms that are out for this sha, by the record")
    n.add_argument("--ready", required=True, help="platforms that passed on this attempt")
    n.add_argument("--force", action="store_true", help="replace the release even with nothing to add")
    args = ap.parse_args()
    if args.cmd == "next-step":
        before, ready = set(args.before.split()), set(args.ready.split())
        step = next_step(before, ready, args.force)
        if step == "refuse":
            print(f"::error::{args.sha} is out for {', '.join(sorted(before - ready))}, which did not pass here. "
                  "Not overwriting it: that would take it away. Re-run the failed jobs.", file=sys.stderr)
            return 1
        print(step)
        return 0
    return record(args) if args.cmd == "record" else assemble(args)


if __name__ == "__main__":
    sys.exit(main())
