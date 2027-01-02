"""What a `uv sync` line would install into an empty environment, asked of uv itself. No network: uv.lock says it."""
from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

from tests._source import ROOT


def _name(requirement: str) -> str:
    return re.sub(r"[-_.]+", "-", re.match(r"[\w.-]+", requirement).group()).lower()


def dev_tools() -> set[str]:
    """What pyproject.toml's `dev` extra names."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return {_name(need) for need in project["optional-dependencies"]["dev"]}


def would_install(empty: Path, *flags: str) -> set[str]:
    # The caller's own uv settings (UV_NO_DEV, a shared environment, …) must not answer for the repo's files.
    frozen = [] if "--frozen" in flags else ["--frozen"]
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV" and (not k.startswith("UV_") or k == "UV_CACHE_DIR")}
    done = subprocess.run([os.environ.get("UV", "uv"), "sync", *flags, *frozen, "--dry-run", "--offline"],
                          cwd=ROOT, env={**env, "UV_PROJECT_ENVIRONMENT": str(empty)},
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return {_name(line) for line in re.findall(r"^ \+ (\S+)", done.stdout + done.stderr, re.M)}
