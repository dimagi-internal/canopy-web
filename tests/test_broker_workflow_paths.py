"""A pull request that changes anything a root broker runs waits for that broker's run on a real systemd.

What each runs is read off the code: its script, every module of `runner/ec2` that script loads or
imports, and the files the broker installs beside itself (`BUNDLE`), all the way down.
"""
from __future__ import annotations

import ast
import re
from fnmatch import fnmatch

import pytest
import yaml

from scripts import ci_scope
from tests._source import ROOT

pytestmark = pytest.mark.guard

EC2 = ROOT / "runner/ec2"


def _names(tree: ast.Module) -> set[str]:
    """The modules a file imports or hands to its `load(...)`, and the files in its `BUNDLE`, without `.py`."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "load" and node.args
              and isinstance(node.args[0], ast.Constant)):
            found.add(node.args[0].value)
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "BUNDLE" for t in node.targets):
            found |= {name.removesuffix(".py") for name in ast.literal_eval(node.value)}
    return found


def _runs(script: str) -> set[str]:
    """`script` and every `runner/ec2` module it reaches, as paths from the root of the repo."""
    seen, todo = set(), [ROOT / script]
    while todo:
        path = todo.pop()
        rel = path.relative_to(ROOT).as_posix()
        if rel not in seen:
            seen.add(rel)
            todo += [EC2 / f"{n}.py" for n in _names(ast.parse(path.read_text())) if (EC2 / f"{n}.py").is_file()]
    return seen


@pytest.mark.parametrize("broker", ["turn", "job"])
def test_a_change_to_what_the_workflow_runs_waits_for_it(broker):
    workflow = f".github/workflows/{broker}-broker-systemd.yml"
    text = (ROOT / workflow).read_text()
    # YAML 1.1 reads the key `on` as true. Its own `pull_request` would be a second run nobody waits for.
    assert {"workflow_call", "schedule"} <= set(yaml.safe_load(text)[True]) and "pull_request:" not in text
    paths = ci_scope.BROKERS[f"{broker}_broker"]
    script = f"runner/ec2/tests/{broker}_broker_on_systemd.py"
    assert script in text.split("run: |")[-1]
    needed = _runs(script) | {workflow}
    assert {f"runner/ec2/{broker}_broker.py", "runner/ec2/broker_base.py", "runner/ec2/cloud_runner.py"} <= needed
    missing = sorted(f for f in needed if not any(fnmatch(f, p) for p in paths))
    assert not missing, f"add to `BROKERS` in scripts/ci_scope.py: {missing}"
    dead = [p for p in paths if not list(ROOT.glob(p))]
    assert not dead, f"`BROKERS` names what is not there: {dead}"


def test_what_the_brokers_run_ships_to_the_boxes():
    """The deploy's list of cloud runner code: a file missing there marks no box as behind."""
    deploy = (ROOT / ".github/workflows/deploy-labs.yml").read_text()
    shipped = set(re.search(r'\bPATHS="(runner/ec2/[^"]+)"', deploy).group(1).split())
    run = {f for b in ("turn", "job") for f in _runs(f"runner/ec2/tests/{b}_broker_on_systemd.py")}
    assert sorted(f for f in run - shipped if "/tests/" not in f) == []
