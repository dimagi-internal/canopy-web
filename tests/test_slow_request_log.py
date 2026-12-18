"""A request over the threshold is logged with its route and its database share."""
from __future__ import annotations

import logging

import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from apps.common import request_timing
from apps.common.log_redact import path_template
from apps.common.request_timing import SlowRequestLogMiddleware

pytestmark = pytest.mark.django_db


def test_an_unresolved_path_is_folded_to_words():
    assert path_template("/canopy/api/harness/runners/117ee3fb-979c-41d3-988f-58420bc422f3/claim") == \
        "/canopy/api/harness/runners/<x>/claim"
    assert path_template("/api/agents/eva/actions/42/applied") == "/api/agents/eva/actions/<x>/applied"


def test_logs_a_slow_request_and_not_a_fast_one(monkeypatch, caplog):
    rf = RequestFactory()
    mw = SlowRequestLogMiddleware(lambda r: HttpResponse(status=200))
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 10_000)
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(rf.get("/api/me/"))
    assert "SLOW_REQUEST" not in caplog.text
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0, 2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(rf.get("/api/me/"))
    assert "SLOW_REQUEST GET /api/me/ status=200 ms=2500" in caplog.text


def test_names_the_query_it_repeated(monkeypatch, caplog):
    from django.contrib.auth import get_user_model

    users = get_user_model().objects

    def view(request):
        for i in range(5):
            users.filter(pk=i).first()
        users.filter(email="secret@example.com").exists()
        return HttpResponse(status=200)

    mw = SlowRequestLogMiddleware(view)
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0] + [0.0, 0.001] * 6 + [2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(RequestFactory().get("/api/me/"))
    assert "db_queries=6" in caplog.text
    assert "repeats=5xSELECT auth_user[id]" in caplog.text
    assert "secret" not in caplog.text  # a value never reaches the line


def test_names_the_code_that_ran_the_repeated_query(monkeypatch, caplog):
    """`@` names where the repeat came from: app file and line, innermost first."""
    from django.contrib.auth import get_user_model

    from apps.workspaces import services as wsvc

    user = get_user_model().objects.create_user(username="u", email="u@example.com")

    def view(request):
        for _ in range(request_timing.SITE_AT):
            wsvc._direct_slugs(user)
        return HttpResponse(status=200)

    mw = SlowRequestLogMiddleware(view)
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0] + [0.0, 0.001] * request_timing.SITE_AT + [2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(RequestFactory().get("/api/me/"))
    assert "workspacemembership[role,user_id]@workspaces/services.py:" in caplog.text
    assert "u@example.com" not in caplog.text


def test_the_shape_is_identifiers_only():
    shape = request_timing.query_shape(
        'SELECT "a"."id", "a"."x" FROM "harness_runner" "a" WHERE ("a"."id" = %s AND "a"."kind" IN (%s, %s)) LIMIT 1')
    assert shape == "SELECT harness_runner[id,kind]"
    update = 'UPDATE "django_session" SET "expire_date" = %s WHERE "django_session"."session_key" = %s'
    assert request_timing.query_shape(update) == "UPDATE django_session[session_key]"


def test_names_the_one_slow_statement_and_where_it_ran(monkeypatch, caplog):
    """`slowest=` tells one 800ms query apart from many fast ones, with its call site
    read at once (it ran only once, far below SITE_AT)."""
    from django.contrib.auth import get_user_model

    users = get_user_model().objects

    def view(request):
        for i in range(4):
            users.filter(pk=i).first()
        users.filter(email="secret@example.com").exists()
        return HttpResponse(status=200)

    mw = SlowRequestLogMiddleware(view)
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0] + [0.0, 0.001] * 4 + [0.0, 0.8] + [2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    monkeypatch.setattr(request_timing, "call_site", lambda: "where/it.py:7")
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(RequestFactory().get("/api/me/"))
    slowest = caplog.text.split("slowest=", 1)[1].strip()
    assert slowest == "1xSELECT auth_user[email]:800ms@where/it.py:7;4xSELECT auth_user[id]:4ms"
    assert "secret" not in caplog.text


def test_names_the_cpu_its_own_thread_used(monkeypatch, caplog):
    """Wall time against the thread's CPU tells waiting (GIL, a lock) from work."""
    mw = SlowRequestLogMiddleware(lambda r: HttpResponse(status=200))
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    walls, cpus = iter([0.0, 0.9]), iter([5.0, 5.04])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(walls))
    monkeypatch.setattr(request_timing.time, "thread_time", lambda: next(cpus))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(RequestFactory().get("/api/me/"))
    assert "ms=900 " in caplog.text and " cpu_ms=40 repeats=" in caplog.text
