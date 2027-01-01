"""No test module imports another test module; shared fixtures live in tests/fixtures/.

Importing fixtures from a test module re-registers them in the importer (and
pyflakes flags every one as unused or redefined, so each import carried a
`# noqa`). A fixture several suites share belongs in `tests/fixtures/<area>.py`,
registered in the root conftest's `pytest_plugins`; plain helpers there are
imported by name.

A plugin fixture applies to every test that names it, so none of them may be
autouse — that would switch it on for the whole suite.
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib

import pytest

import conftest

pytestmark = pytest.mark.advisory

ROOT = pathlib.Path(__file__).resolve().parents[1]
#: (the importer, the test module it imports) that are there already. Take a line out when its helpers move to
#: tests/fixtures/; none may be added.
EXISTING = frozenset({
    ("test_a_moved_chat_keeps_its_limits.py", "test_act_as_you_on_canopy"),
    ("test_a_repeated_turn_keeps_its_limits.py", "test_act_as_you_on_canopy"),
    ("test_a_scheduled_check_records_its_result.py", "test_an_agent_sent_to_fix_a_record"),
    ("test_a_scheduled_check_records_its_result.py", "test_brain_person_only"),
    ("test_an_approved_act_as_request_carries_on.py", "test_act_as_you_on_canopy"),
    ("test_blocked_until_answered.py", "test_managed_child_signals"),
    ("test_blocked_until_answered.py", "test_managed_reports_back"),
    ("test_brain_opened.py", "test_brain_question_keeps_up"),
    ("test_brain_where_a_fix_belongs.py", "test_brain_shared_findings"),
    ("test_claim_refuses_blind_mail.py", "test_claim_refuses_unservable_agents"),
    ("test_closed_work.py", "test_blocked_until_answered"),
    ("test_closed_work.py", "test_managed_child_signals"),
    ("test_fleet_admins.py", "test_fleet_replacements"),
    ("test_held_child_reports.py", "test_managed_child_signals"),
    ("test_held_child_reports.py", "test_managed_reports_back"),
    ("test_login_minting.py", "test_turn_agent_token"),
    ("test_never_act_as.py", "test_act_as_bound_actions"),
    ("test_pull_request_watches_race_pg.py", "test_pull_request_watches"),
    ("test_report_after_the_sender_closed.py", "test_managed_child_signals"),
    ("test_report_after_the_sender_closed.py", "test_managed_reports_back"),
    ("test_schedule_results.py", "test_own_chat_notes"),
})


def _test_modules():
    for path in sorted((ROOT / "tests").rglob("*.py")):
        yield path, ast.parse(path.read_text())
    for path in sorted((ROOT / "apps").rglob("*.py")):
        if "tests" in path.parts or path.name.startswith("test_") or path.name == "tests.py":
            yield path, ast.parse(path.read_text())


def test_no_module_imports_a_test_module():
    offenders, seen = [], set()
    for path, tree in _test_modules():
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            for mod in mods:
                if any(part.startswith("test_") for part in mod.split(".")):
                    seen.add(pair := (path.name, mod.rpartition(".")[2]))
                    if pair in EXISTING:
                        continue
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {mod}")
    assert not offenders, "move what is shared into tests/fixtures/<area>.py:\n" + "\n".join(offenders)
    assert seen >= EXISTING, f"gone, so take it out of EXISTING: {sorted(EXISTING - seen)}"


def test_plugin_fixtures_are_never_autouse():
    autouse = []
    for mod in conftest.pytest_plugins:
        path = pathlib.Path(importlib.util.find_spec(mod).origin)  # one is the SDK's, outside tests/
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and any(
                            k.arg == "autouse" and getattr(k.value, "value", False) for k in dec.keywords):
                        autouse.append(f"{mod}::{node.name}")
    assert not autouse, f"plugin fixtures must not be autouse (ask for them with usefixtures): {autouse}"
