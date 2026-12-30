"""A request over the threshold is logged with its route and its database share."""
from __future__ import annotations

import logging
import threading
import time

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


@pytest.mark.parametrize("memo_outside", [False, True])
def test_names_the_code_that_ran_the_repeated_query(monkeypatch, caplog, memo_outside):
    """`@` names where the repeat came from: app file and line, innermost first. Another
    statement wrapper around the timing one (a memo scope opened first) is not the
    code that ran it."""
    from contextlib import nullcontext

    from django.contrib.auth import get_user_model

    from apps.workspaces import request_memo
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
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"), \
            (request_memo.scope() if memo_outside else nullcontext()):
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


# ---- the sampled profile (apps/common/request_profile.py) --------------------------------

def _slow_view(request):
    """A view with some Python work and a value in scope that must never be logged."""
    secret = "tok-secret-value"  # noqa: F841 — a local the profile must not carry
    end = time.monotonic() + 0.05  # long enough for the sampler to see it
    while time.monotonic() < end:
        sum(i * i for i in range(2_000))
    return HttpResponse(status=200)


def test_a_sampled_slow_request_logs_its_top_functions_by_name_only(monkeypatch, caplog):
    from apps.common import request_profile

    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    monkeypatch.setattr(request_profile, "EVERY", 1)
    times = iter([0.0, 2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    samplers, start = [], request_profile.start
    monkeypatch.setattr(request_profile, "start", lambda: samplers.append(start()) or samplers[0])

    def view(request):  # until the sampler has seen it: a busy machine may not let it look once in 50 ms
        end = time.monotonic() + 30
        while True:
            response = _slow_view(request)
            if time.monotonic() > end or any(name == "_slow_view" for _, _, name in list(samplers[0].seen)):
                return response

    mw = SlowRequestLogMiddleware(view)
    path = "/api/harness/runners/117ee3fb-979c-41d3-988f-58420bc422f3/vault-keeper"
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        mw(RequestFactory().get(path, {"t": "query-secret"}))
    lines = caplog.text.splitlines()
    slow = next(ln for ln in lines if "SLOW_REQUEST" in ln)
    prof = next(ln for ln in lines if "SLOW_PROFILE" in ln)
    assert slow.endswith(" profiled=1")
    # The route template, never the concrete path; the view by its file, line and name.
    assert "SLOW_PROFILE GET /api/harness/runners/<x>/vault-keeper ms=2500 cum=" in prof
    assert "117ee3fb" not in prof
    assert "test_slow_request_log.py:" in prof and "(_slow_view)=" in prof and " self=" in prof
    cum = prof.split(" cum=", 1)[1].split(" self=", 1)[0]
    assert 1 <= len(cum.split(";")) <= request_profile.SHOWN
    # Code identity only: no local, argument or query value reaches the line.
    assert "tok-secret-value" not in caplog.text and "query-secret" not in caplog.text
    assert "\n" not in prof.strip()


def test_sampling_is_off_by_default_and_skips_other_routes(monkeypatch, caplog):
    from apps.common import request_profile

    monkeypatch.setattr(request_profile, "EVERY", 0)
    assert not request_profile.chosen("/api/harness/runners/x/vault-keeper")
    monkeypatch.setattr(request_profile, "EVERY", 2)
    assert not request_profile.chosen("/api/me/")
    picks = [request_profile.chosen("/api/harness/runners/x/vault-keeper") for _ in range(6)]
    assert picks.count(True) == 3  # one in two

    monkeypatch.setattr(request_profile, "EVERY", 0)
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0, 2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        SlowRequestLogMiddleware(_slow_view)(RequestFactory().get("/api/harness/runners/x/vault-keeper"))
    assert "SLOW_PROFILE" not in caplog.text and "profiled=1" not in caplog.text


def test_where_names_a_function_by_its_place_only():
    from apps.common.request_profile import where

    assert where("/app/apps/agents/credentials/zk.py", 338, "prime") == "apps/agents/credentials/zk.py:338(prime)"
    assert where("/v/lib/python3.13/site-packages/django/db/models/query.py", 124, "__iter__") == \
        "django/db/models/query.py:124(__iter__)"
    assert where("/usr/lib/python3.13/json/decoder.py", 351, "raw_decode") == "decoder.py:351(raw_decode)"
    assert where("~", 0, "<built-in method builtins.isinstance>") == "{builtins.isinstance}"


def test_the_profile_is_of_the_requests_own_thread_only():
    """Another thread busy beside the request never shows in its profile (cProfile, since
    Python 3.12, recorded every thread: a fleet tick read as the poll's own work)."""
    from apps.common import request_profile

    stop = threading.Event()

    def _busy_elsewhere():
        while not stop.is_set():
            sum(i * i for i in range(2_000))

    other = threading.Thread(target=_busy_elsewhere)
    other.start()
    try:
        prof = request_profile.start()
        # Until the sampler has read this thread's stack enough times, not for a fixed time:
        # beside two CPU-bound threads it can wait out a whole short window for the GIL, and
        # an empty profile proves nothing about which thread it read.
        end = time.monotonic() + 10
        while time.monotonic() < end and sum(prof.seen.values()) < 200:
            sum(i * i for i in range(2_000))
        prof.disable()
    finally:
        stop.set()
        other.join()
    cum, own, _ = request_profile.summary(prof)
    assert "_busy_elsewhere" not in cum + own
    assert "test_the_profile_is_of_the_requests_own_thread_only" in cum
