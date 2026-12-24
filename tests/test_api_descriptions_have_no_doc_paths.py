"""Route docstrings and schema descriptions are public: they become the OpenAPI
schema, the frontend's generated types and every MCP tool description an outside
agent reads. A repo doc path there means nothing to that caller and costs its
context, so doc pointers go in module docstrings, which never reach the schema.
"""
from __future__ import annotations

import json
import re

import pytest

from apps.api.api import api

pytestmark = pytest.mark.advisory

# `docs/…`, or any `something.md` path. `SKILL.md` is a skill's file name, a term
# callers use, not a pointer into this repo.
_DOC_PATH = re.compile(r"docs/|(?<![\w.])(?!SKILL\.md\b)[\w./-]+\.md\b")
_FIELDS = ("description", "summary")


def _texts(node, where=""):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _FIELDS and isinstance(value, str):
                yield f"{where}/{key}", value
            else:
                yield from _texts(value, f"{where}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _texts(value, f"{where}[{i}]")


def test_no_description_or_summary_names_a_repo_doc_path():
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    offenders = [f"{where}: …{m.group(0)}…"
                 for where, text in _texts(schema) for m in [_DOC_PATH.search(text)] if m]
    assert not offenders, (
        "route docstrings are public API and MCP tool descriptions: put the doc pointer in the module "
        "docstring\n" + "\n".join(offenders))


def test_the_rule_catches_doc_paths_and_spares_skill_files():
    assert _DOC_PATH.search("see docs/architecture/access.md")
    assert _DOC_PATH.search("(agent-core/turn.md § Turn mode)")
    assert _DOC_PATH.search("CLAUDE.md")
    assert not _DOC_PATH.search("one skill's SKILL.md, as a unified diff")
