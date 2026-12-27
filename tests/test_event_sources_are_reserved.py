"""Every source canopy-web records its own events under is reserved from clients.

`POST /api/events/` refuses a source under `events.services.SERVER_SOURCES`, so a row there is
always the server's word. The sources are read off the code: each `"source": …` in a file
that writes the event log, as a literal or a module constant."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from apps.events.services import CLIENT_SOURCES, SERVER_SOURCES, server_owned

ROOT = Path(__file__).resolve().parents[1]
WRITES = re.compile(r"from apps\.events import .*\bservices\b|from apps\.events\.services import .*\brecord\b")


def _writers():
    for path in sorted((ROOT / "apps").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if "/tests/" in rel or "/migrations/" in rel or rel.startswith("apps/events/"):
            continue
        text = path.read_text()
        if WRITES.search(text):
            yield rel, ast.parse(text)


def _sources(tree: ast.Module) -> set[str]:
    constants = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                 and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
                 for t in n.targets if isinstance(t, ast.Name)}
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
        # An event, not some other dict with a "source": it has a kind, or the rest is spread in.
        if "kind" not in keys and None not in node.keys:
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and key.value == "source":
                if isinstance(value, ast.Constant):
                    found.add(value.value)
                elif isinstance(value, ast.Name) and value.id in constants:
                    found.add(constants[value.id])
    return found


@pytest.mark.guard
def test_every_source_the_server_records_under_is_reserved():
    found = {(rel, s) for rel, tree in _writers() for s in _sources(tree)}
    assert len(found) > 25, "the scan no longer finds the server's events"
    open_ = sorted(f"{rel}: {s}" for rel, s in found if not server_owned(s))
    assert not open_, "add the first part of each to events.services.SERVER_SOURCES:\n" + "\n".join(open_)
    unused = SERVER_SOURCES - {s.split(".")[0] for _, s in found}
    assert not unused, f"nothing records under {sorted(unused)}: drop it from SERVER_SOURCES"


@pytest.mark.guard
def test_no_client_source_is_one_the_server_uses():
    assert not CLIENT_SOURCES & {s for _, tree in _writers() for s in _sources(tree)}
