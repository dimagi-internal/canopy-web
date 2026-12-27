"""Canopy's own product areas: its manifest stays grounded in code that exists and pages that are served, its weekly
numbers are counted from the fact log, and the browser's page views carry a route pattern, never a URL."""
from __future__ import annotations

import datetime as dt
import glob
import json
import re
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client

from apps.canopy_sessions.models import Session
from apps.events import activity
from apps.events.models import Activity
from apps.mcp import api_tools
from apps.products import canopy_usage, page_routes, scheduler, services
from apps.products import manifest as mf
from apps.products.models import AreaReport, AreaWeek, Product, ProductArea
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

User = get_user_model()
ROOT = Path(settings.BASE_DIR)
OWN = ROOT / ".canopy" / "product-areas.yaml"


# ---- the manifest cannot rot ------------------------------------------------------------------------------------

@pytest.mark.guard
def test_canopys_manifest_parses_and_every_canopy_web_glob_matches_a_file():
    m = mf.parse(OWN.read_text())
    assert m.product == "canopy" and 5 <= len(m.areas) <= 30
    missing = [(a.key, g) for a in m.areas for g in a.matchers["code"] + a.matchers.get("docs", [])
               if not g.startswith("canopy:") and not glob.glob(str(ROOT / g), recursive=True)]
    assert missing == []


@pytest.mark.guard
def test_the_area_the_runners_report_their_errors_in_is_in_the_manifest():
    src = (ROOT / "runner" / "canopy_runner" / "canopy_runner" / "error_report.py").read_text()
    [area] = re.findall(r'^AREA = "(.+)"$', src, re.M)
    assert area in {a.key for a in mf.parse(OWN.read_text()).areas}


@pytest.mark.guard
def test_every_page_route_in_canopys_manifest_is_a_page():
    m = mf.parse(OWN.read_text())
    unserved = [(a.key, r) for a in m.areas for r in a.matchers.get("routes", [])
                if not any(p == r or p.startswith(r.rstrip("/") + "/") for p in page_routes.PAGES)]
    assert unserved == []


@pytest.mark.guard
def test_the_page_list_is_the_spas_page_registry():
    src = (ROOT / "frontend" / "src" / "guide" / "surfaces.ts").read_text()
    assert set(re.findall(r"^\s*path: '([^']*)'", src, re.M)) == page_routes.PAGES


# ---- counting canopy's weeks ------------------------------------------------------------------------------------

@built_once
def canopy(db):
    owner = User.objects.create(username="owner", email="owner@x.org")
    people = [User.objects.create(username=f"p{i}", email=f"p{i}@x.org") for i in range(3)]
    ws = Workspace.objects.create(slug="strategy", display_name="Strategy", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    for p in people:
        WorkspaceMembership.objects.create(workspace=ws, user=p, role=WorkspaceMembership.EDITOR)
    product = Product.objects.create(slug="canopy", name="Canopy", workspace=ws, built_in=True)
    return {"owner": owner, "people": people, "ws": ws, "product": product}


@pytest.mark.django_db
def test_canopys_own_manifest_is_imported_once(canopy):
    assert scheduler.own_manifest() == "imported"
    assert scheduler.own_manifest() == "same"
    assert set(ProductArea.objects.values_list("status", flat=True)) == {"confirmed"}
    assert ProductArea.objects.get(key="vaults").kind == "foundation"
    assert ProductArea.objects.filter(key="brain").exists()


@pytest.mark.django_db
def test_canopys_week_is_counted_from_the_fact_log(canopy):
    services.create(canopy["product"], services.SystemActor(user=canopy["owner"]), key="brain", name="Brain",
                    matchers={"code": ["apps/brain/**"], "mcp_tools": ["brain_*", "knowledge_*"],
                              "routes": ["/w/:workspace/brain"], "events": ["brain.*"], "agents": ["ada"]})
    at = dt.datetime(2026, 12, 15, 10, tzinfo=dt.UTC)
    p0, p1, p2 = canopy["people"]
    for i in range(8):
        activity.emit(activity.MCP_CALL, workspace="strategy", actor=p0, at=at,
                      meta={"tool": "brain_emit" if i < 2 else "knowledge_about", "ok": i != 0})
    activity.emit(activity.MCP_CALL, workspace="strategy", actor=p1, at=at, meta={"tool": "list_tasks", "ok": True})
    activity.emit(activity.PAGE_VIEW, workspace="strategy", actor=p1, at=at,
                  meta={"route": "/w/:workspace/brain", "n": 3})
    activity.emit(activity.BRAIN_FINDING_RAISED, workspace="strategy", at=at, meta={})
    s = Session.objects.create(workspace=canopy["ws"], agent=None,
                               activity={"mcp_tools": {"mcp__plugin_canopy_canopy-web__brain_read": 2,
                                                       "mcp__other__brain_read": 1}})
    Session.objects.filter(pk=s.pk).update(created_at=at)
    Session.objects.create(workspace=canopy["ws"], agent=None,
                           activity={"mcp_tools": {"mcp__other_server__brain_read": 4}})
    stored = canopy_usage.refresh(now=dt.datetime(2026, 12, 17, tzinfo=dt.UTC), weeks=1)
    rows = AreaWeek.objects.filter(week_start=dt.date(2026, 12, 14), area_key="brain")
    got = {m: n for m, n in rows.filter(actor="").values_list("metric", "value")}
    assert stored == rows.count()
    assert got == {"requests": 8, "actions": 3, "errors": 1, "views": 3, "people": 2, "sessions": 1,
                   "top_share_pct": round(100 * 8 / 11)}
    # MCP calls are agents' use, whoever they work for; opening the page is the person's own.
    split = {(a, m): n for a, m, n in rows.exclude(actor="").values_list("actor", "metric", "value")}
    assert split == {("agent", "requests"): 8, ("person", "requests"): 0, ("agent", "actions"): 3,
                     ("person", "actions"): 0, ("agent", "errors"): 1, ("person", "errors"): 0,
                     ("agent", "views"): 0, ("person", "views"): 3, ("agent", "people"): 1, ("person", "people"): 1}
    canopy_usage.refresh(now=dt.datetime(2026, 12, 17, tzinfo=dt.UTC), weeks=1)
    assert AreaWeek.objects.filter(area_key="brain").count() == stored        # idempotent
    [report] = AreaReport.objects.all()
    assert report.complete is False and report.version("requests") == 1       # the week is still running
    canopy_usage.refresh(now=dt.datetime(2026, 12, 22, tzinfo=dt.UTC))        # and is whole once it is over
    assert AreaReport.objects.get(week_start=dt.date(2026, 12, 14)).complete is True


# ---- page views --------------------------------------------------------------------------------------------------

@pytest.mark.django_db
def test_page_views_keep_the_pattern_only_and_only_the_browsers(canopy):
    c = Client()
    c.force_login(canopy["owner"])
    body = {"views": [{"route": "/w/:workspace/brain", "workspace": "strategy", "n": 2},
                      {"route": "/w/strategy/agents/ada/overview", "workspace": "strategy"},
                      {"route": "/w/:workspace/pulse", "workspace": "not-mine"}]}
    r = c.post("/api/me/page-views", data=json.dumps(body), content_type="application/json")
    assert r.status_code == 200 and r.json() == {"recorded": 1}
    [fact] = Activity.objects.filter(kind=activity.PAGE_VIEW)
    assert fact.meta == {"route": "/w/:workspace/brain", "n": 2} and fact.actor == canopy["owner"]
    bad = c.post("/api/me/page-views", data=json.dumps({"views": [{"route": "/home", "workspace": "strategy",
                                                                     "url": "/home?x=1"}]}),
                 content_type="application/json")
    assert bad.status_code == 422


def test_a_call_changes_something_by_how_its_tool_is_served_not_by_its_name():
    reads = {"brain_read", "knowledge_about", "list_tasks", "agent_readiness", "engagement_summary", "who_is_asking",
             "kb_objects_have", "get_something_served_no_more"}
    changes = {"brain_emit", "create_task", "patch_task", "delete_agent", "renamed_and_gone"}
    assert {t for t in reads | changes if api_tools.changes_something(t)} == changes


def test_every_tool_listed_as_only_reading_is_one_that_the_method_gets_wrong():
    served = api_tools._tool_methods()
    assert [t for t in api_tools._READS if served.get(t) == "GET"] == []


@pytest.mark.django_db
def test_weeks_are_counted_again_when_what_is_counted_changes(canopy, monkeypatch):
    now = dt.datetime(2026, 12, 17, tzinfo=dt.UTC)
    services.create(canopy["product"], services.SystemActor(user=canopy["owner"]), key="brain", name="Brain",
                    matchers={"mcp_tools": ["brain_*"]})
    counted = []
    monkeypatch.setattr(canopy_usage, "count_week", lambda areas, start, end, real=canopy_usage.count_week: (
        counted.append(start), real(areas, start, end))[1])

    def refresh():
        counted.clear()
        canopy_usage.refresh(now=now)
        return len(counted)

    assert (refresh(), refresh()) == (canopy_usage.FIRST_WEEKS, 2)
    monkeypatch.setattr(canopy_usage, "DEFINITIONS",
                        {**canopy_usage.DEFINITIONS, "views": {"version": 9, "means": "Counted another way."}})
    assert (refresh(), refresh()) == (canopy_usage.FIRST_WEEKS, 2)
    newest = {r.week_start: r.version("views") for r in AreaReport.objects.order_by("pk")}
    assert set(newest.values()) == {9} and len(newest) == canopy_usage.FIRST_WEEKS
