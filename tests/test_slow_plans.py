"""A slow statement's plan is logged as structure only: node, table/index, row estimate."""
from __future__ import annotations

import logging

import pytest

from apps.common import slow_plans

PLAN = {
    "Node Type": "Limit", "Plan Rows": 1, "Total Cost": 9000.5,
    "Plans": [{
        "Node Type": "Nested Loop", "Plan Rows": 40,
        "Plans": [
            {"Node Type": "Seq Scan", "Relation Name": "canopy_sessions_message", "Plan Rows": 1050000,
             "Filter": "(plaintext ~~ '%secret%'::text)"},
            {"Node Type": "Index Scan", "Relation Name": "canopy_sessions_session",
             "Index Name": "canopy_sessions_session_pkey", "Plan Rows": 1,
             "Index Cond": "(id = 'a7780966-516c-4b01-95a4-4d5e0cc71f0b'::uuid)", "Subplan Name": "SubPlan 1"},
        ],
    }],
}


def test_the_summary_is_structure_and_never_a_value():
    s = slow_plans.summarize(PLAN)
    assert s == ("0:Limit~1;1:Nested Loop~40;2:Seq Scan canopy_sessions_message~1050000;"
                 "2:Index Scan canopy_sessions_session/canopy_sessions_session_pkey [SubPlan 1]~1")
    assert "secret" not in s and "a7780966" not in s


def test_only_slow_reads_are_explained_and_each_once(monkeypatch, caplog):
    monkeypatch.setattr(slow_plans, "PLAN_MS", 300)
    monkeypatch.setattr(slow_plans, "_seen", {})
    monkeypatch.setattr(slow_plans, "_spent", [])
    monkeypatch.setattr(slow_plans.connection, "vendor", "postgresql")
    calls = []
    monkeypatch.setattr(slow_plans, "_explain", lambda sql, params: calls.append(sql) or [{"Plan": PLAN}])
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        slow_plans.maybe_log("SELECT 1", None, 10, "/x")                        # fast
        slow_plans.maybe_log('UPDATE "t" SET a = 1', None, 900, "/x")           # not a read
        slow_plans.maybe_log("SELECT 2", None, 900, "/x SELECT t[]@a.py:1")     # logged
        slow_plans.maybe_log("SELECT 2", None, 900, "/x SELECT t[]@a.py:1")     # seen this hour
    assert calls == ["SELECT 2"]
    assert caplog.text.count("SLOW_PLAN ms=900 cost=9000 /x SELECT t[]@a.py:1 plan=0:Limit~1;") == 1


def test_a_failing_explain_is_logged_and_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(slow_plans, "PLAN_MS", 300)
    monkeypatch.setattr(slow_plans, "_seen", {})
    monkeypatch.setattr(slow_plans, "_spent", [])
    monkeypatch.setattr(slow_plans.connection, "vendor", "postgresql")

    def boom(sql, params):
        raise RuntimeError("no")

    monkeypatch.setattr(slow_plans, "_explain", boom)
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        slow_plans.maybe_log("SELECT 3", None, 900, "/x")
    assert "SLOW_PLAN /x unavailable: RuntimeError" in caplog.text
    assert not slow_plans.explaining()


@pytest.mark.django_db
def test_the_request_log_still_counts_only_the_requests_queries(monkeypatch, caplog):
    from django.contrib.auth import get_user_model
    from django.http import HttpResponse
    from django.test import RequestFactory

    from apps.common import request_timing

    def view(request):
        get_user_model().objects.filter(pk=1).first()
        return HttpResponse(status=200)

    seen = []
    monkeypatch.setattr(slow_plans, "maybe_log", lambda *a: seen.append(a))
    monkeypatch.setattr(slow_plans, "PLAN_MS", 1)
    monkeypatch.setattr(request_timing, "THRESHOLD_MS", 1)
    times = iter([0.0, 0.0, 0.5, 2.5])
    monkeypatch.setattr(request_timing.time, "perf_counter", lambda: next(times))
    with caplog.at_level(logging.WARNING, logger="canopy.slow_requests"):
        request_timing.SlowRequestLogMiddleware(view)(RequestFactory().get("/api/me/"))
    assert "db_queries=1 " in caplog.text
    assert len(seen) == 1 and seen[0][2] == 500 and seen[0][3].startswith("/api/me/ SELECT auth_user[id]@")


@pytest.mark.django_db
@pytest.mark.skipif("config.settings.pgtest" not in __import__("os").environ.get("DJANGO_SETTINGS_MODULE", ""),
                    reason="EXPLAIN is Postgres's")
def test_a_real_plan_inside_a_transaction_leaves_it_usable():
    from django.contrib.auth import get_user_model
    from django.db import transaction

    users = get_user_model().objects
    sql, params = users.filter(email="private@example.com").query.sql_with_params()
    with transaction.atomic():
        plan = slow_plans._explain(sql, params)
        assert "private@example.com" not in slow_plans.summarize(plan[0]["Plan"])
        assert users.count() >= 0  # the transaction still works
