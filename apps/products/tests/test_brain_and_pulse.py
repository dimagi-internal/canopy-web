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
from apps.products.models import AreaReport, AreaWeek, ErrorFeed, Product, ProductArea, ProductProblem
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


def _weeks(p, values: dict[str, list[int]], first: dt.date, *, definitions=lambda _i: {}, now=None):
    n = len(next(iter(values.values())))
    for i in range(n):
        monday = first + dt.timedelta(weeks=i)
        rows = [usage.Row("cea", m, vals[i]) for m, vals in values.items()]
        usage.store(p, monday, AreaWeek.PRODUCT, rows, counted=usage.Counted(definitions=definitions(i)), now=now)


def _heard(p, first: dt.date, by_week: list[int], *, until=dt.datetime(2026, 12, 20, tzinfo=dt.UTC), quiet=()):
    """A product that has told canopy of its errors since before `first`: so many each week, two kinds on its Tuesday."""
    ErrorFeed.objects.update_or_create(product=p, defaults={
        "first_report_at": dt.datetime.combine(first, dt.time.min, tzinfo=dt.UTC), "last_report_at": until,
        "quiet_days": [d.isoformat() for d in quiet]})
    ProductProblem.objects.filter(product=p).delete()
    days = {(first + dt.timedelta(weeks=i, days=1)).isoformat(): n for i, n in enumerate(by_week)}
    for i, kind in enumerate(("lib.KeyRefusedError", "ValueError")):
        ProductProblem.objects.create(
            product=p, fingerprint=str(i), type=kind, area_key="cea", first_seen_at=until, last_seen_at=until,
            days={d: n - n // 4 if i == 0 else n // 4 for d, n in days.items() if n})


@pytest.mark.django_db
def test_a_finding_may_be_about_a_live_area(world):
    kproject.check_stated({"facts": [{"predicate": "about", "object": "area:connect-labs/cea"}]}, workspaces={"connect"})
    for bad in ("area:connect-labs/old", "area:connect-labs/nope", "area:cea"):
        with pytest.raises(ValueError):
            kproject.check_stated({"facts": [{"predicate": "about", "object": bad}]}, workspaces={"connect"})


@pytest.mark.django_db
def test_an_area_metric_is_an_outcome_signal_read_in_its_better_direction(world, monkeypatch):
    assert outcomes.check_signal("area_metric:connect-labs/cea:errors") == "area_metric:connect-labs/cea:errors"
    for bad in ("area_metric:connect-labs/old:errors", "area_metric:connect-labs/cea:user_id",
                "area_metric:connect-labs/cea:top_share_pct"):
        with pytest.raises(ValueError):
            outcomes.check_signal(bad)
    # Five Monday weeks; a fix on the third Monday compares the two weeks before it with the one after.
    _heard(world["product"], dt.date(2026, 11, 2), [40, 40, 0, 5, 5])
    _weeks(world["product"], {"actions": [10, 10, 10, 60, 60]}, dt.date(2026, 11, 2))
    at = dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC)
    now = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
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


def _requests_v(n):
    return {"requests": {"version": n, "means": "Requests."}}


def _verdict(p, metric, at, now):
    sig = f"area_metric:connect-labs/cea:{metric}"
    got = outcomes.tally({"connect"}, {sig}, dt.date(2026, 11, 2), dt.date(2026, 12, 1))
    return outcomes.check(sig, at, got[sig], now=now)


@pytest.mark.django_db
def test_a_new_way_of_counting_is_not_read_as_a_change_in_use(world):
    first, at, now = dt.date(2026, 11, 2), dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC), dt.datetime(
        2026, 12, 20, tzinfo=dt.UTC)
    use = {"requests": [40, 40, 0, 400, 400]}
    _weeks(world["product"], use, first, definitions=lambda i: _requests_v(1))
    assert _verdict(world["product"], "requests", at, now)["verdict"] == outcomes.IMPROVED
    _weeks(world["product"], use, first, definitions=lambda i: _requests_v(1 if i < 3 else 2))
    assert _verdict(world["product"], "requests", at, now)["verdict"] == outcomes.TOO_FEW


@pytest.mark.django_db
def test_a_week_not_counted_whole_is_left_out_of_an_outcome(world):
    first, at, now = dt.date(2026, 11, 2), dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC), dt.datetime(
        2026, 12, 20, tzinfo=dt.UTC)
    _weeks(world["product"], {"requests": [400, 400, 0, 20, 20]}, first)
    assert _verdict(world["product"], "requests", at, now)["verdict"] == outcomes.WORSE
    AreaReport.objects.filter(week_start__gte=dt.date(2026, 11, 23)).update(complete=False)
    assert _verdict(world["product"], "requests", at, now)["verdict"] == outcomes.TOO_FEW


@pytest.mark.django_db
def test_a_response_time_is_judged_by_its_ratio_not_as_a_count(world):
    first, at, now = dt.date(2026, 11, 2), dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC), dt.datetime(
        2026, 12, 20, tzinfo=dt.UTC)
    for after, word in ((900, outcomes.NO_CHANGE), (400, outcomes.IMPROVED), (2000, outcomes.WORSE)):
        _weeks(world["product"], {"p95_ms": [840, 840, 840, after, after]}, first)
        assert _verdict(world["product"], "p95_ms", at, now)["verdict"] == word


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
    assert busy[0]["href"] == "/w/connect/pulse?view=products"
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


@pytest.mark.django_db
def test_a_first_report_or_a_new_way_of_counting_is_not_a_spike(world):
    shown = weeks.recent(4, now=NOW)
    use = {"requests": [25, 25, 25, 25, 25, 25, 142], "people": [2] * 7}
    # Nothing was reported before this week: there is no baseline, only silence.
    _weeks(world["product"], {k: vals[-1:] for k, vals in use.items()}, dt.date(2026, 12, 7))
    assert pulse_products.busy(["connect"], shown) == []
    _weeks(world["product"], use, dt.date(2026, 10, 26), definitions=lambda i: _requests_v(1))
    assert len(pulse_products.busy(["connect"], shown)) == 1
    _weeks(world["product"], use, dt.date(2026, 10, 26), definitions=lambda i: _requests_v(1 if i < 6 else 2))
    assert pulse_products.busy(["connect"], shown) == []


@pytest.mark.django_db
def test_each_side_of_an_areas_use_is_seen_whichever_number_it_shows_in(world):
    # Every request is an agent's and every view a person's, as canopy counts itself.
    parts = [("requests", 0, 30), ("actions", 90, 20), ("views", 60, 0)]
    rows = [usage.Row("cea", m, p + a) for m, p, a in parts]
    rows += [usage.Row("cea", m, n, actor=who) for m, p, a in parts for who, n in (("person", p), ("agent", a))]
    usage.store(world["product"], dt.date(2026, 12, 7), AreaWeek.PRODUCT, rows)
    numbers, _how = pulse_products.judged([world["product"]], weeks.recent(2, now=NOW))
    cea = numbers[("connect-labs", "cea")]
    assert (cea["by_people"][0], cea["by_agents"][0]) == (90, 30) and cea["by_people"][1] is None


@pytest.mark.django_db
def test_a_fix_is_checked_by_the_products_problems_not_its_failed_requests(world, monkeypatch):
    p, first, at, now = world["product"], dt.date(2026, 11, 2), dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC), \
        dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    # Its usage report says failed requests went up; nothing it reported as a problem did.
    _weeks(p, {"errors": [0, 0, 0, 90, 90], "requests": [100] * 5}, first)
    assert _verdict(p, "errors", at, now)["verdict"] == outcomes.TOO_FEW
    _heard(p, first, [300, 300, 0, 4, 4])       # more errors than requests: a job makes them too
    got = _verdict(p, "errors", at, now)
    assert got["verdict"] == outcomes.IMPROVED and got["before"]["bad"] == 600
    # Twice the errors from twice the use is no change.
    _weeks(p, {"requests": [100, 100, 100, 200, 200]}, first)
    _heard(p, first, [40, 40, 0, 80, 80])
    assert _verdict(p, "errors", at, now)["verdict"] == outcomes.NO_CHANGE


@pytest.mark.django_db
def test_a_week_the_product_was_quiet_in_is_not_a_week_without_errors(world, monkeypatch):
    p, first, at, now = world["product"], dt.date(2026, 11, 2), dt.datetime(2026, 11, 16, 12, tzinfo=dt.UTC), \
        dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    _heard(p, first, [40, 40, 0, 0, 0])
    assert _verdict(p, "errors", at, now)["verdict"] == outcomes.IMPROVED
    _heard(p, first, [40, 40, 0, 0, 0], quiet=[dt.date(2026, 11, 25)])
    assert _verdict(p, "errors", at, now)["verdict"] == outcomes.TOO_FEW
    _heard(p, first, [40, 40, 0, 0, 0], until=dt.datetime(2026, 11, 20, tzinfo=dt.UTC))
    assert _verdict(p, "errors", at, now)["verdict"] == outcomes.TOO_FEW


@pytest.mark.django_db
def test_pulse_shows_the_problems_and_no_number_for_a_week_it_did_not_hear(world):
    p = world["product"]
    _weeks(p, {"requests": [25] * 8, "errors": [9] * 8}, dt.date(2026, 10, 26))
    shown = weeks.recent(4, now=NOW)
    cea = pulse_products.judged([p], shown, now=NOW)[0][("connect-labs", "cea")]
    assert cea["errors"] == [None] * 4 and cea["error_classes"] == {}
    _heard(p, dt.date(2026, 11, 30), [8, 0, 4], until=NOW)
    numbers, how = pulse_products.judged([p], shown, now=NOW)
    cea = numbers[("connect-labs", "cea")]
    assert cea["errors"] == [None, 8, 0, 4] and cea["error_classes"] == {"KeyRefusedError": 3, "ValueError": 1}
    [said] = [m for m in how["connect-labs"]["metrics"] if m["metric"] == "errors"]
    assert "problems" in said["means"]
