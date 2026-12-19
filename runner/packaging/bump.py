#!/usr/bin/env python3
"""Bump a runner pin everywhere it is written, or show the pins and what is latest.

    python3 runner/packaging/bump.py                      # show pins and the latest release of each
    python3 runner/packaging/bump.py acp_adapter 0.118.1  # the ACP adapter every runner installs
    python3 runner/packaging/bump.py claude_code 2.1.360  # the oldest Claude Code a turn accepts

`runner/packaging/versions.json` is the pin file; canopy_acp's client.py mirrors two of its values
(`ADAPTER_VERSION`, `CLAUDE_MIN_VERSION`), and tests fail when they disagree. Node and Python carry a
sha256 per platform: bump those by hand as versions.json's `_comment` says. Stdlib only.
See docs/runbooks/upgrading-the-runner-stack.md.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "runner" / "packaging" / "versions.json"
CLIENT = ROOT / "runner" / "canopy_acp" / "canopy_acp" / "client.py"
#: component -> (versions.json key path, client.py constant, npm package)
PINS = {
    "acp_adapter": (("acp_adapter", "version"), "ADAPTER_VERSION", "@agentclientprotocol/claude-agent-acp"),
    "claude_code": (("claude_code", "min_version"), "CLAUDE_MIN_VERSION", "@anthropic-ai/claude-code"),
}


def npm_latest(package: str) -> str:
    try:
        return subprocess.run(["npm", "view", package, "version"], capture_output=True, text=True,
                              timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def show() -> int:
    data = json.loads(VERSIONS.read_text())
    for name, ((a, b), _const, package) in PINS.items():
        print(f"{name:12} {data[a][b]:>10}  latest {npm_latest(package) or '?'}  ({package})")
    print(f"{'node':12} {data['node']['version']:>10}  (by hand: versions.json _comment)")
    print(f"{'python':12} {data['python']['version']:>10}  (by hand: versions.json _comment)")
    return 0


def bump(name: str, version: str) -> int:
    if name not in PINS:
        print(f"unknown pin {name!r}; one of {', '.join(PINS)}", file=sys.stderr)
        return 2
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        print(f"{version!r} is not X.Y.Z", file=sys.stderr)
        return 2
    (a, b), const, _package = PINS[name]
    text = VERSIONS.read_text()
    data = json.loads(text)
    old = data[a][b]
    # Rewrite the one value in place, so the file's layout and comments stay as they are.
    pattern = re.compile(r'("%s"\s*:\s*\{[^{}]*?"%s"\s*:\s*")%s(")' % (re.escape(a), re.escape(b), re.escape(old)))
    new_text, n = pattern.subn(lambda m: m.group(1) + version + m.group(2), text, count=1)
    client = CLIENT.read_text()
    new_client, m = re.subn(r'^%s = "[^"]+"' % const, f'{const} = "{version}"', client, count=1, flags=re.M)
    if n != 1 or m != 1:
        print(f"could not find {name} in versions.json ({n}) or {const} in client.py ({m}); nothing written",
              file=sys.stderr)
        return 1
    VERSIONS.write_text(new_text)
    CLIENT.write_text(new_client)
    print(f"{name}: {old} -> {version} (versions.json, canopy_acp {const})")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    sys.exit(show() if not args else bump(*args) if len(args) == 2 else (print(__doc__) or 2))
