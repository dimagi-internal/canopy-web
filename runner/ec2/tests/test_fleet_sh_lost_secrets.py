"""`fleet.sh down` and `up --remove-tree` say what only the leaving machines can open, and
stop before anything in AWS or canopy-web changes, until --accept-loss."""
from __future__ import annotations

import json
import pathlib
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "fleet.sh"
FLEET, TREE = "f1", "t1"
LOST = {"hidden": 1, "holdings": [
    {"agents": ["echo"], "vault": "", "name": "github-token", "lent": True, "lent_by": "jj@dimagi.com"}]}


def _run(tmp: pathlib.Path, *args: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_ = tmp / "bin"
    bin_.mkdir(exist_ok=True)
    calls = tmp / "calls"
    calls.write_text("")
    fleet = {"id": FLEET, "name": "acme", "workspace": "acme", "status": "active",
             "trees": [{"id": TREE, "workspace": "other"}]}
    (bin_ / "curl").write_text(f"""#!/usr/bin/env python3
import json, pathlib, sys
a = sys.argv[1:]
method, url = a[a.index("-X") + 1], next(x for x in a if x.startswith("http"))
path, _, query = url.split("canopy.dimagi.com", 1)[1].partition("?")
with open({str(calls)!r}, "a") as fh:
    fh.write(method + " " + path + "?" + query + chr(10))
lost, fleet = json.loads({json.dumps(LOST)!r}), json.loads({json.dumps(fleet)!r})
code, body = 200, {{}}
if path.endswith("/sole-holdings"):
    body = lost
elif path.endswith("/retire") and query != "accept_loss=true":
    code, body = 409, {{"error": "sole_holder", **lost}}
elif path == "/api/harness/runner-fleets/":
    body = [fleet]
elif path.endswith("/f1"):
    body = fleet
pathlib.Path(a[a.index("-o") + 1]).write_text(json.dumps(body))
print(code, end="")
""")
    # Nothing exists in AWS: `down` then finds no group and no stack; `up` stops at its first read.
    (bin_ / "aws").write_text(f"""#!/bin/sh
echo "aws $*" >> {calls}
case "$*" in *get-caller-identity*) echo 1 ;; *) exit 255 ;; esac
""")
    for f in bin_.iterdir():
        f.chmod(0o755)
    home = tmp / "home" / ".claude" / "canopy"
    home.mkdir(parents=True, exist_ok=True)
    (home / "workbench-token").write_text("t0ken")
    res = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=120,
                         cwd=str(SCRIPT.parent),
                         env={"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp / "home")})
    return res, calls.read_text().splitlines()


def _aws(calls):
    return [c for c in calls if c.startswith("aws") and "get-caller-identity" not in c]


def test_down_names_the_secrets_and_touches_nothing(tmp_path):
    res, calls = _run(tmp_path, "down", "--name", "acme")
    assert res.returncode != 0, res.stdout
    assert "echo: github-token (lent by jj@dimagi.com)" in res.stderr and "--accept-loss" in res.stderr
    assert not _aws(calls), calls


def test_down_goes_on_once_the_loss_is_accepted(tmp_path):
    res, calls = _run(tmp_path, "down", "--name", "acme", "--accept-loss")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "POST /api/harness/runner-fleets/f1/retire?accept_loss=true" in calls


def test_a_removed_tree_is_asked_about_before_any_stack_is_touched(tmp_path):
    up = ("up", "--name", "acme", "--remove-tree", "other")
    res, calls = _run(tmp_path, *up)
    assert res.returncode != 0 and "echo: github-token" in res.stderr, res.stdout + res.stderr
    assert not _aws(calls), calls
    _, calls = _run(tmp_path, *up, "--accept-loss")
    assert _aws(calls), "accepted: it goes on to the stacks"
