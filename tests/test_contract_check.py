"""scripts/contract_check.py: which routes a pull request changed, and that their contract check really ran."""
from __future__ import annotations

import copy
import subprocess

import pytest
import yaml

from apps.api.api import api
from scripts import contract_check
from scripts.contract_check import Route, changed, reads_of, routes_of
from tests._source import ROOT

WAKE = "POST /api/canopy-sessions/wake-up"
DOC = {
    "paths": {
        "/api/canopy-sessions/wake-up": {"post": {
            "summary": "Wake me", "parameters": [],
            "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WakeUpIn"}}}},
            "responses": {200: {"description": "OK", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Out"}}}}}}},
        "/api/other": {"get": {"parameters": [], "responses": {
            200: {"description": "OK", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Out"}}}}}}},
    },
    "components": {"schemas": {
        "WakeUpIn": {"properties": {"minutes": {"$ref": "#/components/schemas/Minutes"}}, "type": "object"},
        "Minutes": {"type": "integer", "minimum": 5, "maximum": 1440},
        "Out": {"properties": {"description": {"type": "string"}, "parent": {"$ref": "#/components/schemas/Out"}}},
    }},
}


def _changed(edit):
    after = copy.deepcopy(DOC)
    edit(after)
    return changed(routes_of(DOC, {}), routes_of(after, {}))


def test_a_limit_in_a_schema_the_route_only_refers_to_is_a_change_of_that_route_alone():
    assert _changed(lambda d: d["components"]["schemas"]["Minutes"].update(minimum=0)) == [WAKE]


def test_a_new_route_is_a_changed_one_and_a_removed_one_is_not():
    without = copy.deepcopy(DOC)
    del without["paths"]["/api/canopy-sessions/wake-up"]
    assert changed(routes_of(without, {}), routes_of(DOC, {})) == [WAKE]
    assert changed(routes_of(DOC, {}), routes_of(without, {})) == []


def test_other_words_are_no_change_but_a_field_called_description_is():
    def reworded(doc):
        doc["paths"]["/api/canopy-sessions/wake-up"]["post"]["summary"] = "Other words"
        doc["components"]["schemas"]["Minutes"]["description"] = "How long"
    assert _changed(reworded) == []
    assert _changed(lambda d: d["components"]["schemas"]["Out"]["properties"]["description"].update(maxLength=5)) \
        == ["GET /api/other", WAKE]


def test_what_a_caller_sends_comes_before_the_code_and_the_code_before_the_answer():
    same = {"request": "r", "answer": "a", "code": "c"}
    before = {name: Route(**same) for name in ("GET /answer", "GET /code", "GET /same", "PUT /request")}
    after = {**before, "GET /answer": Route(**{**same, "answer": "b"}), "GET /code": Route(**{**same, "code": "d"}),
             "PUT /request": Route(**{**same, "request": "s"}), "POST /new": Route(**same)}
    assert changed(before, after) == ["POST /new", "PUT /request", "GET /code", "GET /answer"]


def test_a_view_is_read_by_its_code_not_its_docstring_or_place():
    one = reads_of('def view(request):\n    """Says a."""\n    return 1\n')
    assert one == reads_of('\n\ndef view(request):\n    """Says b."""\n    # why\n    return 1\n')
    assert one != reads_of('def view(request):\n    """Says a."""\n    return 2\n')


@pytest.mark.guard
def test_the_code_of_every_route_is_found():
    """Read through ninja's insides: a release that moves them would leave a changed view unseen."""
    routes = routes_of(api.get_openapi_schema(), contract_check.code_of(api))
    assert routes and [name for name, route in routes.items() if not route.code] == []


@pytest.mark.parametrize("files, may", [
    (["apps/harness/services.py"], True), (["config/urls.py"], True), (["sdk/python/src/canopy_sdk/jws.py"], True),
    (["uv.lock"], True),
    (["docs/x.md", "frontend/src/a.ts", "runner/ec2/a.py"], False),
    (["apps/harness/tests/test_a.py", "tests/test_b.py", "apps/harness/migrations/0001_a.py"], False),
])
def test_only_a_change_to_the_servers_code_is_worth_reading_the_routes_for(files, may):
    assert contract_check.may_change_a_route(files) is may


def test_a_change_that_cannot_reach_a_route_starts_nothing(monkeypatch, capsys):
    monkeypatch.setattr(contract_check, "changed_files", lambda base: ["docs/x.md"])
    monkeypatch.setattr(contract_check, "both_sides", lambda base: pytest.fail("read the routes"))
    assert contract_check.main(["abc"]) == 0


def test_more_routes_than_the_limit_are_named_and_the_first_ones_checked(monkeypatch, capsys):
    names = [f"GET /api/{i:02}" for i in range(contract_check.MOST_ROUTES + 2)]
    route = Route("r", "a", "c")
    monkeypatch.setattr(contract_check, "changed_files", lambda base: ["apps/a/api.py"])
    monkeypatch.setattr(contract_check, "both_sides", lambda base: ({}, dict.fromkeys(names, route)))
    ran = []
    monkeypatch.setattr(contract_check, "check", lambda routes: ran.extend(routes) or 0)
    assert contract_check.main(["abc"]) == 0
    assert ran == names[:contract_check.MOST_ROUTES]
    said = capsys.readouterr().out
    assert "::notice::" in said and all(name in said for name in names[-2:])


def test_a_main_that_cannot_be_read_here_is_said_and_holds_nothing_up(monkeypatch, capsys):
    def unreadable(tree):
        raise subprocess.CalledProcessError(1, "describe")
    monkeypatch.setattr(contract_check, "changed_files", lambda base: ["apps/a/api.py"])
    monkeypatch.setattr(contract_check, "both_sides", unreadable)
    assert contract_check.main(["abc"]) == 0
    assert "::warning::" in capsys.readouterr().out


@pytest.mark.parametrize("code, counted, answer", [(0, 2, 0), (1, 2, 1), (0, 1, 1), (5, 0, 1)])
def test_a_route_that_was_not_checked_is_a_failure(code, counted, answer, tmp_path):
    """The suite skips where there is no server, which must not pass for a check."""
    report = tmp_path / "report.xml"
    report.write_text(f'<testsuites><testsuite tests="2" skipped="{2 - counted}"/></testsuites>')
    assert contract_check.verdict(code, report, 2) == answer


def test_the_server_gets_none_of_this_machines_logins(monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_PROVISIONER_KEY", "x")
    monkeypatch.setenv("DATABASE_URL", "postgres://postgres:postgres@localhost:5432/canopy_web")
    monkeypatch.delenv("PG_TEST_SOCKET", raising=False)
    env = contract_check.server_env(str(tmp_path))
    assert "GOOGLE_PROVISIONER_KEY" not in env and env["HOME"] == str(tmp_path)
    assert env["DATABASE_URL"] == "postgres://postgres:postgres@localhost:5432/test_canopy_web"
    monkeypatch.setenv("PG_TEST_SOCKET", "/run/pg")
    assert contract_check.server_env(str(tmp_path))["DATABASE_URL"] == "postgres://postgres:postgres@//run/pg/test_canopy_web"


@pytest.mark.guard
def test_the_prs_fast_job_runs_it_once_its_database_is_there():
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["pr-fast-checks"]["steps"]
    names = [s.get("name") for s in steps]
    step = next(s for s in steps if "contract_check.py" in s.get("run", ""))
    database = steps[names.index("Build the test database")]
    assert steps.index(step) > steps.index(database) and step["if"] == database["if"]
