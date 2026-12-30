"""Regressions for what the contract fuzz (tests/contract/) found.

That suite only runs weekly against a live server, so each server error it
finds gets a plain test here that runs on every PR. One test per finding: a
malformed request is the caller's mistake and answers 4xx, never 500.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import typing
import uuid

import jsonschema
import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from ninja.errors import HttpError
from pydantic import Field, ValidationError

from apps.agent_runs.api import _run_id_or_404
from apps.agents.models import Agent
from apps.agent_runs.documents import MAX_ITERATIONS, RunDocStateIn, _state_iteration
from apps.api.api import api
from apps.api.errors import UNSTORABLE_TITLE
from apps.api.nul_guard import holds_nul
from apps.api.openapi_doc import NO_NUL_PATTERN
from apps.api.renderers import JsonRenderer
from apps.canopy_sessions.schemas import WakeUpIn
from apps.common.pg_datetime import OffsetSafeDatetimeDumper
from apps.common.schemas import TRIMMED_PATTERN, StrictModel
from apps.embedding.jwks import JwksError, _refuse_private
from apps.harness.models import Runner
from apps.harness.schemas.runners import RunnerIn
from apps.tokens.schemas import MAX_TTL_DAYS
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

User = get_user_model()

BIGGER_THAN_INT64 = 2**63


@built_once
def client(db):
    user = User.objects.create_user(username="fuzz", email="fuzz@dimagi.com", password="pw")
    c = Client()
    c.force_login(user)
    return c


def test_issue_with_an_overlong_confidence_is_a_422_not_a_500(client):
    # `confidence` is a 20-character column; the schema now says so.
    body = {"repo": "o/r", "number": 1, "title": "t", "confidence": "a" * 500}
    r = client.post("/api/issues/", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422


def test_issue_number_past_its_integer_column_is_a_422_not_a_500(client):
    body = {"repo": "o/r", "number": BIGGER_THAN_INT64, "title": "t"}
    r = client.post("/api/issues/", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422


def test_an_id_too_big_for_the_database_is_a_400_not_a_500(client):
    # Ninja's `int` is unbounded; the database is not. One handler covers every route.
    r = client.get(f"/api/events/?limit={BIGGER_THAN_INT64}")
    assert r.status_code in (200, 400), r.content
    r = client.delete(f"/api/workspaces/x/members/{BIGGER_THAN_INT64}/")
    assert r.status_code < 500, r.content


def test_noise_audit_with_a_non_uuid_session_is_a_422_not_a_500(client):
    r = client.get("/api/canopy-sessions/noise?session_id=null")
    assert r.status_code == 422


def test_issue_list_offset_past_int64_is_an_empty_page_not_a_500(client):
    r = client.get(f"/api/issues/?offset={BIGGER_THAN_INT64}&limit=100")
    assert r.status_code == 200
    assert r.json()["items"] == []


def test_token_ttl_past_the_ceiling_is_a_422_not_a_500(client):
    r = client.post("/api/tokens/", data=json.dumps({"label": "x", "ttl_days": BIGGER_THAN_INT64}),
                    content_type="application/json")
    assert r.status_code == 422


def test_token_ttl_at_the_ceiling_still_mints(client):
    r =client.post("/api/tokens/", data=json.dumps({"label": "x", "ttl_days": MAX_TTL_DAYS}),
                    content_type="application/json")
    assert r.status_code == 201


def test_multipart_without_a_boundary_is_a_400_not_a_500(db):
    # The public upload route parses the body before anything else can refuse it.
    r = Client().post("/api/public-apps/ws/key/files", data=b"--x\r\n",
                      content_type="multipart/form-data")
    assert r.status_code == 400
    assert r["Content-Type"] == "application/problem+json"


@pytest.mark.guard
@override_settings(REQUIRE_AUTH=True)
def test_unauthenticated_resolve_matches_its_declared_401_schema(db):
    """The login middleware's 401 must fit what the resolve route declares for 401."""
    r = Client().get("/api/agents/x/credentials/resolve")
    assert r.status_code == 401

    spec = api.get_openapi_schema()
    op = spec["paths"]["/api/agents/{slug}/credentials/resolve"]["get"]
    declared = op["responses"][401]["content"]["application/problem+json"]["schema"]
    # Round-trip through JSON so the schema is what /api/openapi.json serves.
    components = json.loads(json.dumps(spec["components"]))
    jsonschema.validate(r.json(), {**declared, "components": components})


def test_a_task_raised_by_a_turn_that_does_not_exist_is_a_422_not_a_500(client):
    # A person filing (no agent) named an unknown turn: the FK insert used to 500.
    user = User.objects.get(username="fuzz")
    ws = Workspace.objects.create(slug="fuzz", display_name="Fuzz", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    body = {"title": "t", "workspace": "fuzz", "raised_by": str(uuid.uuid4())}
    r = client.post("/api/tasks/", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422, r.content


def test_a_primary_screen_off_the_workspace_is_a_422_not_a_500(client):
    owner = User.objects.get(username="fuzz")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner)
    body = {"name": "0", "links": [{"kind": "primary", "label": "0", "url": "0"}]}
    for url in ("/api/w/acme/workspace-projects/", "/api/agents/eva/projects/"):
        r = client.post(url, data=json.dumps(body), content_type="application/json")
        assert r.status_code == 422 and "primary screen" in r.json()["detail"], url


@pytest.mark.django_db(transaction=True)  # the foreign key is checked at commit
def test_searching_a_workspace_that_does_not_exist_finds_nothing_not_a_500():
    user = User.objects.create_user(username="fuzz", email="fuzz@dimagi.com", password="pw")
    c = Client()
    c.force_login(user)
    r = c.post("/api/hcp/v2/entries/query?workspace=nowhere", data=json.dumps({"query": "0", "purpose": "0"}),
               content_type="application/json")
    assert r.status_code == 200 and r.json()["entries"] == []


@pytest.mark.parametrize("query", ["priority=%C2%B3", "priority=1,%C2%B3", "milestone=%C2%B2"])
def test_a_superscript_digit_in_a_task_filter_is_not_a_500(client, query):
    # "³".isdigit() is True but int("³") raises: the count badge used to 500.
    user = User.objects.get(username="fuzz")
    ws = Workspace.objects.create(slug="fuzz", display_name="Fuzz", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    for path in ("/api/tasks/count/", "/api/tasks/"):
        r = client.get(f"{path}?{query}")
        assert r.status_code == 200, (path, r.content)


@override_settings(VAPID_PUBLIC_KEY="", VAPID_PRIVATE_KEY="")
def test_push_without_keys_says_so_with_a_503(client):
    # Unconfigured push is the deployment's state, not a fault: 503, as designed.
    # The nightly configures throwaway keys so it reaches the real path instead.
    assert client.get("/api/push/vapid-public-key").status_code == 503


@override_settings(VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv")
def test_push_with_keys_serves_the_public_key(client):
    r = client.get("/api/push/vapid-public-key")
    assert r.status_code == 200 and r.json()["public_key"] == "pub"


# --- round 4: schema-valid requests the server failed --------------------


def _member_of_fuzz():
    user = User.objects.get(username="fuzz")
    ws = Workspace.objects.create(slug="fuzz", display_name="Fuzz", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    return user


def test_a_utc_offset_postgres_cannot_parse_is_written_as_utc():
    # ISO 8601 and Python allow ±23:59; PostgreSQL reads ±15:59. Same instant, in UTC.
    when = dt.datetime(2026, 1, 1, 7, 21, tzinfo=dt.timezone(dt.timedelta(hours=17, minutes=10)))
    dumped = bytes(OffsetSafeDatetimeDumper(dt.datetime).dump(when)).decode()
    assert dumped == "2025-12-31 14:11:00+00:00"
    usual = when.replace(tzinfo=dt.timezone(dt.timedelta(hours=5)))
    assert bytes(OffsetSafeDatetimeDumper(dt.datetime).dump(usual)).decode().endswith("+05:00")


def test_an_integer_past_64_bits_in_stored_json_renders_instead_of_500():
    body = JsonRenderer().render(None, {"payload": {"n": 2**70}}, response_status=200)
    assert json.loads(body) == {"payload": {"n": 2**70}}


def test_the_renderer_writes_nesting_its_fast_writer_refuses():
    deep = []
    for _ in range(300):
        deep = [deep]
    body = JsonRenderer().render(None, deep, response_status=200)
    assert json.loads(body) == deep


def test_the_renderer_keeps_the_wire_format():
    data = {"at": dt.datetime(2026, 1, 2, 3, 4, 5, 678, tzinfo=dt.UTC), "nan": float("nan"), 1: "é"}
    body = JsonRenderer().render(None, data, response_status=200)
    assert body == '{"at":"2026-01-02T03:04:05.000678Z","nan":null,"1":"é"}'.encode()


def test_a_century_of_since_minutes_is_every_row_not_an_overflow(client):
    for path in ("/api/events/", "/api/events/setting-changes", "/api/events/mcp-calls"):
        r = client.get(f"{path}?since_minutes={BIGGER_THAN_INT64}")
        assert r.status_code == 200, (path, r.content)


def test_a_task_filter_number_no_column_holds_matches_nothing(client):
    _member_of_fuzz()
    r = client.get(f"/api/tasks/?priority={BIGGER_THAN_INT64}&milestone={BIGGER_THAN_INT64}")
    assert r.status_code == 200 and r.json() == [], r.content


def test_an_upload_line_that_is_json_but_not_a_record_is_skipped(client):
    _member_of_fuzz()
    f = SimpleUploadedFile("t.jsonl", b'1\n"x"\n{"type": "user", "message": {"content": "hi"}}\n')
    r = client.post("/api/w/fuzz/sessions/upload", {"file": f})
    assert r.status_code == 201, r.content


def test_a_host_idna_cannot_encode_is_refused_not_a_500():
    with pytest.raises(JwksError):
        _refuse_private("\u00e9\u008f.example")



# --- round 4: what the schema says, and refusals it declares -----------


def test_an_upload_record_of_the_wrong_shape_is_a_422_not_a_500(client):
    _member_of_fuzz()
    f = SimpleUploadedFile("t.jsonl", b'{"type": "assistant", "message": 5}\n')
    r = client.post("/api/w/fuzz/sessions/upload", {"file": f})
    assert r.status_code == 422, r.content


@override_settings(VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv")
@pytest.mark.parametrize("endpoint", ["https://[unbalanced/x", "https://\u00e9\u008f.example/x"])
def test_a_push_endpoint_no_url_parser_or_resolver_reads_is_a_422_not_a_500(client, endpoint):
    body = {"endpoint": endpoint, "p256dh": "k", "auth": "a"}
    r = client.post("/api/push/subscribe", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422, r.content


def test_the_runner_kinds_in_the_schema_are_the_models():
    kinds = set(typing.get_args(RunnerIn.model_fields["kind"].annotation))
    assert kinds == {k for k, _ in Runner.KIND_CHOICES}


@pytest.mark.guard
def test_request_text_is_documented_nul_free_and_refusals_as_problem_json():
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    components = schema["components"]["schemas"]
    # A free-text request string says it holds no NUL; one with its own rule keeps it.
    assert components["EventIn"]["properties"]["source"]["pattern"] == NO_NUL_PATTERN
    # A trimmed (StrictModel) required string says it is not blank or padded.
    assert components["OriginIssueIn"]["properties"]["title"]["pattern"] == TRIMMED_PATTERN
    # A declared refusal is documented in the media type it is sent as.
    walkthrough = schema["paths"]["/api/walkthroughs/"]["post"]["responses"]
    assert list(walkthrough["422"]["content"]) == ["application/problem+json"]
    # Free-form JSON's NUL is refused when the body is read (nul_guard), not declared per route.
    assert "400" not in schema["paths"]["/api/events/"]["post"]["responses"]
    # ...while a route's own declared 400 stays.
    assert "400" in schema["paths"]["/api/embed/ws-ticket"]["post"]["responses"]


# --- round 5: routes the fuzz reached once it could create an agent --------


def test_a_run_state_iteration_past_the_ceiling_is_a_422_not_an_endless_loop():
    # One step row is mirrored per iteration: 2**63 was a request that never ended.
    with pytest.raises(ValidationError):
        RunDocStateIn(state={}, iteration=MAX_ITERATIONS + 1)
    assert _state_iteration({"iteration": 2**63}) == 0
    assert _state_iteration({"iteration": "7"}) == 0
    assert _state_iteration({"iteration": 7}) == 7


@pytest.mark.parametrize("run_id", [">x", "", "1e3", "\u0663", str(2**63)])
def test_a_run_id_that_is_not_a_row_id_is_a_404_not_a_500(run_id):
    with pytest.raises(HttpError) as refused:
        _run_id_or_404("agent", run_id)
    assert refused.value.status_code == 404
    _run_id_or_404("agent", "12")  # a real one passes


@pytest.mark.guard
def test_the_device_proof_401_is_documented_as_problem_json():
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    resolve = schema["paths"]["/api/agents/{slug}/credentials/resolve"]["get"]["responses"]
    assert list(resolve["401"]["content"]) == ["application/problem+json"]


# --- round 6 -----------------------------------------------------------------


def test_a_feedback_version_past_its_integer_column_is_a_422_not_a_400(client):
    body = {"items": [{"target_ref": "x", "target_version": -(2**33), "body": "b"}]}
    r = client.post("/api/feedback/", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422, r.content


def test_a_run_given_one_step_key_twice_is_a_422_not_a_500(client):
    user = _member_of_fuzz()
    Agent.objects.create(slug="fuzz-agent", name="F", workspace_id="fuzz", owner=user)
    body = {"label": "r", "steps": [{"key": "a"}, {"key": "a"}]}
    r = client.post("/api/w/fuzz/agents/fuzz-agent/runs/", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 422, r.content


# --- NUL anywhere in a JSON body is refused when the body is read (apps/api/nul_guard.py) ---


@pytest.mark.parametrize("payload", [
    {"items": [{"source": "s", "payload": {"deep": [{"x": "a\u0000b"}]}}]},  # a value, deep
    {"items": [{"source": "s", "payload": {"k\u0000": 1}}]},                # a key
    {"items": [{"source": "s\u0000"}]},                                     # a top-level string
])
def test_a_nul_anywhere_in_a_json_body_is_the_unstorable_400(client, payload):
    r = client.post("/api/events/", data=json.dumps(payload), content_type="application/json")
    assert r.status_code == 400, r.content
    assert r["Content-Type"].startswith("application/problem+json")
    body = r.json()
    assert body["title"] == UNSTORABLE_TITLE and body["status"] == 400
    assert body["instance"] == "/api/events/"


def test_an_escaped_backslash_before_u0000_is_not_a_nul(client):
    # The JSON text `\\u0000` is a backslash then "u0000": no NUL, so the request goes on.
    body = '{"items": [{"source": "s", "summary": "\\\\u0000"}]}'
    r = client.post("/api/events/", data=body, content_type="application/json")
    assert r.status_code != 400 or r.json().get("title") != UNSTORABLE_TITLE, r.content


def test_a_multipart_upload_with_nul_bytes_is_not_read_by_the_guard(client):
    _member_of_fuzz()
    raw = b'{"type": "user", "message": {"content": "hi"}}\n' + b"\x00\x01binary\x00"
    r = client.post("/api/w/fuzz/sessions/upload", {"file": SimpleUploadedFile("t.jsonl", raw)})
    assert not (r.status_code == 400 and r.json().get("title") == UNSTORABLE_TITLE), r.content


def test_holds_nul_walks_values_and_keys_at_any_depth():
    assert holds_nul({"a": [1, {"b": ["\x00"]}]})
    assert holds_nul([{"\x00": None}])
    assert not holds_nul({"a": [1, 2.5, True, None, {"b": "ok"}]})


@pytest.mark.parametrize("value", ["a\x1f", "\x1fa", "﻿a", "b\x9b'Y\x1f"])
def test_the_trimmed_pattern_admits_what_pydantic_keeps(value):
    # pydantic strips Unicode White_Space (Rust), not Python's wider str.strip set:
    # U+001C-U+001F and U+FEFF survive, so a stored value may begin or end with one
    # and the response schema (the same model) must still admit it.
    class Kept(StrictModel):
        s: str = Field(min_length=1)

    stored = Kept(s=value).s
    assert re.match(TRIMMED_PATTERN, stored), repr(stored)


@pytest.mark.parametrize("value", [" a", "a\x85", "\xa0a", "a　"])
def test_the_trimmed_pattern_refuses_what_pydantic_strips(value):
    assert not re.match(TRIMMED_PATTERN, value)


@pytest.mark.guard
def test_an_app_member_put_with_no_role_is_a_refusal_the_route_declares(client):
    """Both role fields are optional in the schema and one of them is needed, which JSON Schema is not told."""
    owner = User.objects.get(username="fuzz")
    ws = Workspace.objects.create(slug="fuzz", display_name="Fuzz", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    body = {"app_role": "", "app_roles": []}
    r = client.put(f"/api/workspaces/fuzz/members/{owner.pk}/apps/0", data=json.dumps(body),
                   content_type="application/json")
    assert r.status_code == 422, r.content
    declared = api.get_openapi_schema()["paths"]["/api/workspaces/{slug}/members/{user_id}/apps/{app_key}"]["put"]
    assert 422 in declared["responses"]


@pytest.mark.parametrize("path", ["/api/me/act-as-requests/null,null/collect", "/api/no/such/route"])
def test_an_api_address_no_route_matches_answers_the_documented_problem(client, path):
    """A malformed uuid matches no route, so the route's own declared 404 never ran and Django sent HTML."""
    r = client.post(path)
    assert (r.status_code, r["content-type"]) == (404, "application/problem+json")
    assert (r.json()["title"], r.json()["instance"]) == ("Not found", path)


def test_a_missing_file_outside_the_api_still_answers_a_page(client):
    r = client.get("/assets/gone.js")
    assert r.status_code == 404
    assert r["content-type"].startswith("text/html")


@pytest.mark.guard
def test_a_wake_up_the_schema_admits_is_one_the_route_takes():
    """1 to 4 minutes fitted the declared range and was then refused by the route."""
    schema = api.get_openapi_schema()["components"]["schemas"]["WakeUpIn"]
    fits = {m for m in range(-1, 1442) if jsonschema.Draft202012Validator(schema).is_valid({"minutes": m})}
    assert fits == {0, *range(5, 1441)}
    assert WakeUpIn(minutes=5.0).minutes == 5                 # an integer, to JSON Schema
    with pytest.raises(ValidationError):
        WakeUpIn(minutes=False)                               # not the 0 that takes a wait back
