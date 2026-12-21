"""Areas in Brain and Pulse: an area is a knowledge-graph entity a finding may be about, an outcome signal a fix may
name (direction-aware), and a Pulse view and busy area."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.brain import outcomes
from apps.brain.knowledge import project as kproject
from apps.products import usage
from apps.products.models import AreaWeek, Product, ProductArea
from apps.pulse import weeks
from apps.pulse import products as pulse_products
from apps.workspaces.models import Workspace, WorkspaceMembership

User = get_user_model()


@pytest.fixture
def world(db):
    owner = User.objects.create(username="owner", email="owner@x.org")
    viewer = User.objects.create(username="viewer", email="viewer@x.org")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=viewer, role=WorkspaceMembership.VIEWER)
    p = Product.objects.create(slug="connect-labs", name="Connect Labs", workspace=ws)
    ProductArea.objects.create(product=p, key="cea", name="CEA", status="confirmed")
    ProductArea.objects.create(product=p, key="old", name="Old", status="retired")
    return {"owner": owner, "viewer": viewer, "ws": ws, "product": p}


def _weeks(p, values: dict[str, list[int]], first: dt.date):
    n = len(next(iter(values.values())))
    for i in range(n):
        monday = first + dt.timedelta(weeks=i)
        rows = [("cea", m, "", vals[i]) for m, vals in values.items()]
        usage.store(p, monday, AreaWeek.PRODUCT, rows, areas={"cea"})


@pytest.mark.django_db
def test_a_finding_may_be_about_a_live_area(world):
    kproject.check_stated({"facts": [{"predicate": "about", "object": "area:connect-labs/cea"}]}, workspaces={"connect"})
    for bad in ("area:connect-labs/old", "area:connect-labs/nope", "area:cea"):
        with pytest.raises(ValueError):
            kproject.check_stated({"facts": [{"predicate": "about", "object": bad}]}, workspaces={"connect"})


@pytest.mark.django_db
def test_an_area_metric_is_an_outcome_signal_read_in_its_better_direction(world):
    assert outcomes.check_signal("area_metric:connect-labs/cea:errors") == "area_metric:connect-labs/cea:errors"
    for bad in ("area_metric:connect-labs/old:errors", "area_metric:connect-labs/cea:user_id",
                "area_metric:connect-labs/cea:top_share_pct"):
        with pytest.raises(ValueError):
            outcomes.check_signal(bad)
    # Weeks of Mondays 2026-11-02 .. 2026-11-30; a fix on Monday 2026-11-16 compares 11-02 and 11-09 with 11-23.
    _weeks(world["product"], {"errors": [40, 40, 0, 5, 5], "actions": [10, 10, 10, 60, 60]}, dt.date(2026, 11, 2))
    at = dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC)
    now = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
    signals = {"area_metric:connect-labs/cea:errors", "area_metric:connect-labs/cea:actions"}
    got = outcomes.tally({"connect"}, signals, dt.date(2026, 11, 2), dt.date(2026, 12, 1))
    errors = outcomes.check("area_metric:connect-labs/cea:errors", at, got["area_metric:connect-labs/cea:errors"],
                            now=now)
    assert errors["verdict"] == outcomes.IMPROVED and errors["before"]["bad"] == 80
    actions = outcomes.check("area_metric:connect-labs/cea:actions", at, got["area_metric:connect-labs/cea:actions"],
                             now=now)
    assert actions["verdict"] == outcomes.IMPROVED                       # use going up is better
    early = outcomes.check("area_metric:connect-labs/cea:actions", at, got["area_metric:connect-labs/cea:actions"],
                           now=dt.datetime(2026, 11, 20, tzinfo=dt.UTC))
    assert early["verdict"] == outcomes.WAITING


NOW = dt.datetime(2026, 12, 17, 15, tzinfo=dt.UTC)


@pytest.mark.django_db
def test_pulse_shows_the_products_areas_numbers_and_flags_a_spike(world):
    # Six ordinary weeks, a spike, then the week NOW is in; the HTTP reads below count from today, so they ask less.
    _weeks(world["product"], {"requests": [25, 25, 25, 25, 25, 25, 142, 11], "people": [2] * 6 + [4, 1],
                              "errors": [0] * 8, "top_share_pct": [50] * 8}, dt.date(2026, 10, 26))
    shown = weeks.recent(4, now=NOW)
    busy = pulse_products.busy(["connect"], shown)
    assert [(a["kind"], a["key"]) for a in busy] == [("area", "connect-labs/cea")]
    assert busy[0]["work"] == [25, 25, 142, 11] and busy[0]["flags"][-1]["kind"] == "spike"
    c = Client()
    c.force_login(world["viewer"])
    body = c.get("/api/w/connect/workspaces/connect/pulse/products?weeks=4").json()
    [p] = body["products"]
    assert p["may_manage"] is False and [a["key"] for a in p["areas"]] == ["cea"]
    cea = p["areas"][0]["usage"]
    assert cea["unit"] == "requests" and 142 in cea["work"] and 50 in cea["top_share_pct"]   # weeks from today
    c.force_login(world["owner"])
    areas = c.get("/api/w/connect/workspaces/connect/pulse?weeks=26").json()["areas"]["areas"]
    assert ("area", "connect-labs/cea") in {(a["kind"], a["key"]) for a in areas}
