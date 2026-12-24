"""A line about a refused or slow request says which request, who sent it and why it was refused."""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import subprocess
import sys
import warnings

import pytest
from django.http import HttpResponse
from django.test import Client, RequestFactory

from apps.common import log_every, request_timing
from apps.common.log_format import JsonFormatter
from apps.common.log_redact import RedactRequestDetail
from apps.common.request_context import RequestIdFilter
from tests.fixtures.production_settings import production_env

ROOT = pathlib.Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.django_db


@pytest.fixture
def lines():
    """What production's console handler writes, parsed."""
    out: list[dict] = []

    class _Handler(logging.Handler):
        def emit(self, record):
            out.append(json.loads(self.format(record)))

    handler = _Handler()
    for f in (RequestIdFilter(), RedactRequestDetail()):
        handler.addFilter(f)
    handler.setFormatter(JsonFormatter())
    names = ("django.request", "canopy.slow_requests")
    for name in names:
        logging.getLogger(name).addHandler(handler)
    yield out
    for name in names:
        logging.getLogger(name).removeHandler(handler)


@pytest.fixture
def signed_in(django_user_model):
    user = django_user_model.objects.create_user("u", email="u@dimagi.com", password="x")
    c = Client()
    c.force_login(user)
    return user, c


def test_a_refused_field_is_named_without_what_was_sent(lines, signed_in):
    user, c = signed_in
    resp = c.post("/api/harness/runners/", data=json.dumps({"kind": ["Secret-Value-1"], "name": {"x": 1}}),
                  content_type="application/json", headers={"X-Request-Id": "req-1", "X-Canopy-Client": "canopy-cli"})
    assert resp.status_code == 422
    line = next(x for x in lines if x["logger"] == "django.request")
    assert (line["request_id"], line["user_id"], line["client"]) == ("req-1", user.pk, "canopy-cli")
    assert "name:string_type" in line["refusal"]
    assert "Secret-Value-1" not in json.dumps(line)


def test_a_slow_request_says_who_and_carries_its_numbers(lines, signed_in, monkeypatch):
    user, c = signed_in
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 0.0001)
    c.get("/api/me/", headers={"X-Request-Id": "req-2"})
    line = next(x for x in lines if x["logger"] == "canopy.slow_requests")
    assert (line["request_id"], line["user_id"], line["status_code"]) == ("req-2", user.pk, 200)
    assert line["db_queries"] > 0 and line["ms"] >= 0


def test_a_runners_key_is_named_by_its_runner_and_no_other_credential_by_its_label():
    from apps.common.request_context import caller_fields

    assert caller_fields({"credential": {"type": "runner_key", "id": 3, "label": "box-a"}}) == {
        "credential": "runner_key:box-a"}
    assert caller_fields({"credential": {"type": "pat", "id": 4, "label": "my laptop"}}) == {"credential": "pat:4"}


def test_a_long_traceback_stays_one_line_cloudwatch_keeps_whole():
    try:
        raise ValueError("the end " + "x" * 50_000 + " of it")
    except ValueError:
        record = logging.LogRecord("a", logging.ERROR, "f", 1, "m", None, sys.exc_info())
    text = JsonFormatter().format(record)
    out = json.loads(text)["exc_info"]
    assert len(text) < 16_000 and out.startswith("Traceback") and out.endswith("of it")


def test_a_repeating_line_is_due_once_a_period(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(log_every.time, "monotonic", lambda: now[0])
    log_every._last.clear()
    assert [log_every.due("k", 60), log_every.due("k", 60), log_every.due("other", 60)] == [True, False, True]
    now[0] += 61
    assert log_every.due("k", 60)


def test_a_static_file_is_streamed_without_collecting_it(tmp_path, settings):
    """Under ASGI Django reads a sync iterator whole and warns; ours is read a chunk at a time."""
    from django.core.handlers.asgi import ASGIRequest

    from config import static_middleware as sm

    body = b"0123456789" * 60_000   # three chunks
    (tmp_path / "app.js").write_bytes(body)
    mw = sm.CanopyWhiteNoiseMiddleware(lambda r: HttpResponse(status=404))
    mw.add_files(str(tmp_path), prefix="t/")

    async def fetch(method, **headers):
        request = ASGIRequest({"type": "http", "method": method, "path": "/t/app.js", "query_string": b"",
                               "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}, None)
        response = await asyncio.to_thread(mw, request)
        return response, [c async for c in response]

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        response, got = asyncio.run(fetch("GET"))
        assert b"".join(got) == body and len(got) == 3
        assert response["Content-Length"] == str(len(body))
        ranged, part = asyncio.run(fetch("GET", range="bytes=10-19"))
        assert (ranged.status_code, b"".join(part)) == (206, b"0123456789")
        assert asyncio.run(fetch("HEAD"))[1] == []
    sync = mw(RequestFactory().get("/t/app.js"))
    assert b"".join(sync.streaming_content) == body


def test_production_writes_every_line_as_json_and_not_a_line_per_library_call():
    code = """
import logging, warnings, django
django.setup()
warnings.warn("careful")
logging.getLogger("uvicorn.error").info("Application startup complete.")
logging.getLogger("uvicorn.error").info("connection open")
for name in ("httpx", "httpx2", "dulwich.server", "mcp.server.streamable_http_manager"):
    logging.getLogger(name).info("a call to http://x/api/secret-id")
import fastmcp
logging.getLogger("fastmcp.server.server").error("Error calling tool 'no'")
logging.getLogger("fastmcp.server.server").error("Error calling tool 'crash'", exc_info=ValueError("no"))
logging.getLogger("uvicorn.error").error("Exception in ASGI application\\n", exc_info=ValueError("no"))
"""
    out = subprocess.run([sys.executable, "-c", code], env=production_env(), capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    got = [json.loads(line) for line in out.stderr.splitlines() if line.strip()]
    ours = [(x["logger"], x["message"].strip()[:29]) for x in got if x["logger"].startswith(("uvicorn", "py.", "http", "dul", "mcp"))]
    assert ("uvicorn.error", "Application startup complete.") in ours
    assert ("uvicorn.error", "Exception in ASGI application") in ours
    assert [name for name, _ in ours if name == "py.warnings"]
    assert [(x["severity"], x["message"]) for x in got if x["logger"].startswith("fastmcp")] == [
        ("WARNING", "Error calling tool 'no'"), ("ERROR", "Error calling tool 'crash'")]
    assert not [x for x in ours if "connection" in x[1] or "secret-id" in x[1]]
