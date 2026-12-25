"""Products and their areas (`apps/products`): the manifest and importing it, who may change
areas, the append-only change log, and the weekly usage a product reports (counts only, nothing identifying)."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.products import manifest as mf
from apps.products import services, usage
from apps.products import vocabulary as v
from apps.products.models import AreaChange, AreaReport, AreaWeek, Product, ProductArea
from apps.products.schemas import ProductUsageOut
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as client
from tests.fixtures.built_once import built_once

User = get_user_model()

MANIFEST = """
product: connect-labs
name: Connect Labs
areas:
  - key: data-workspace
    name: Data workspace
    description: Query and explore programme data.
    code: [connect_labs/data/**]
    routes: [/data/]
    mcp_tools: [data_*]
  - key: cea
    name: CEA
    code: [connect_labs/cea/**]
"""


@built_once
def world(db):
    owner = User.objects.create(username="owner", email="owner@x.org")
    admin_above = User.objects.create(username="above", email="above@x.org")
    viewer = User.objects.create(username="viewer", email="viewer@x.org")
    outsider = User.objects.create(username="out", email="out@x.org")
    root = Workspace.objects.create(slug="org", display_name="Org", created_by=owner)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner, parent=root)
    Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=outsider)
    WorkspaceMembership.objects.create(workspace=connect, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=root, user=admin_above, role=WorkspaceMembership.ADMIN)
    WorkspaceMembership.objects.create(workspace=connect, user=viewer, role=WorkspaceMembership.VIEWER)
    WorkspaceMembership.objects.create(workspace=Workspace.objects.get(slug="elsewhere"), user=outsider,
                                       role=WorkspaceMembership.OWNER)
    product = Product.objects.create(slug="connect-labs", name="Connect Labs", workspace=connect,
                                     repos=["connect-labs"])
    return {"owner": owner, "above": admin_above, "viewer": viewer, "outsider": outsider, "product": product}


def post(user, path, body) -> object:
    return client(user).post(f"/api/w/connect{path}", data=json.dumps(body), content_type="application/json")


# ---- the closed words --------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("name", "ok"), [
    ("PermissionDenied", True), ("Timeout", True), ("requests.Timeout", True), ("ValidationError", True),
    ("django.db.IntegrityError", True), ("Jonathan", False), ("someone@example.org", False),
    ("timeout talking to server", False), ("12345", False), ("", False), ("Error: bad", False),
])
def test_an_error_class_is_a_class_name_never_a_message(name, ok):
    assert v.is_error_class(name) is ok


def test_an_area_week_refuses_anything_but_counts(world):
    p = world["product"]
    monday = dt.date(2026, 12, 14)
    for bad in [dict(metric="user_id"), dict(metric="error_class", dim="a@b.org"), dict(value=-1),
                dict(area_key="Data Workspace"), dict(week_start=dt.date(2026, 12, 15)), dict(dim="x"),
                dict(metric="item_opened"), dict(metric="item_opened", dim="a@b.org"),
                dict(value="12")]:
        row = {"product": p, "area_key": "cea", "week_start": monday, "metric": "requests", "dim": "", "value": 3,
               "source": AreaWeek.PRODUCT, **bad}
        with pytest.raises(ValidationError):
            AreaWeek(**row).save()


# ---- the manifest ------------------------------------------------------------------------------------------------

def test_a_manifest_parses_and_a_broken_one_is_refused():
    m = mf.parse(MANIFEST)
    assert m.product == "connect-labs" and [a.key for a in m.areas] == ["data-workspace", "cea"]
    assert m.areas[0].matchers == {"code": ["connect_labs/data/**"], "routes": ["/data/"], "mcp_tools": ["data_*"]}
    # A product whose code is not canopy's to see names none.
    assert mf.parse(MANIFEST.replace("    code: [connect_labs/cea/**]\n", "")).areas[1].matchers == {}
    for broken in [MANIFEST.replace("key: cea", "key: Data Workspace"),
                   MANIFEST.replace("key: cea", "key: data-workspace"),
                   MANIFEST + "    owner_email: someone@example.org\n",
                   "not: [a manifest"]:
        with pytest.raises(mf.ManifestError):
            mf.parse(broken)
    assert mf.parse(json.dumps(mf.load(MANIFEST))).areas == m.areas


# ---- importing ---------------------------------------------------------------------------------------------------

def imported(world, manifest) -> dict:
    r = post(world["owner"], "/products/connect-labs/import", {"manifest": manifest})
    assert r.status_code == 200, r.content
    return r.json()


def log(key) -> list[tuple[str, str]]:
    return list(AreaChange.objects.filter(area_key=key).order_by("pk").values_list("action", "via"))


CEA = "  - key: cea\n    name: CEA\n    code: [connect_labs/cea/**]\n"


@pytest.mark.django_db
def test_an_import_takes_effect_at_once_and_is_logged(world):
    assert [a["key"] for a in imported(world, MANIFEST)["new"]] == ["data-workspace", "cea"]
    assert set(ProductArea.objects.values_list("status", flat=True)) == {"confirmed"}
    again = imported(world, MANIFEST)
    assert again["new"] == again["changed"] == [] and sorted(again["unchanged"]) == ["cea", "data-workspace"]

    got = imported(world, MANIFEST.replace("name: CEA", "name: Cost effectiveness\n    kind: foundation"))
    assert [a["key"] for a in got["changed"]] == ["cea"]
    cea = ProductArea.objects.get(key="cea")
    assert (cea.name, cea.kind) == ("Cost effectiveness", "foundation")

    assert [a["key"] for a in imported(world, MANIFEST.replace(CEA, ""))["gone"]] == ["cea"]
    assert ProductArea.objects.get(key="cea").status == "retired"
    assert [a["key"] for a in imported(world, MANIFEST)["back"]] == ["cea"]       # dropped by mistake, and named again
    cea.refresh_from_db()
    assert (cea.status, cea.name, cea.kind) == ("confirmed", "CEA", "feature")
    assert log("cea") == [("created", "import:new"), ("edited", "import:changed"), ("retired", "import:gone"),
                          ("restored", "import:back")]


@pytest.mark.django_db
def test_what_a_person_changed_added_or_retired_an_import_leaves_alone(world):
    imported(world, MANIFEST)
    c = client(world["owner"])
    r = c.patch("/api/w/connect/products/connect-labs/areas/cea", data=json.dumps({"name": "Cost per outcome"}),
                content_type="application/json")
    assert r.status_code == 200 and r.json()["changed_by"] == "owner@x.org"
    post(world["owner"], "/products/connect-labs/areas", {"key": "mine", "name": "Mine"})
    post(world["owner"], "/products/connect-labs/areas/data-workspace/retire", {})

    got = imported(world, MANIFEST.replace("name: CEA", "name: Renamed\n    description: What an outcome costs."))
    cea = ProductArea.objects.get(key="cea")
    assert (cea.name, cea.description) == ("Cost per outcome", "What an outcome costs.")    # only their word stands
    assert got["kept"] == ["cea"] and got["retired"] == ["data-workspace"] and got["gone"] == []
    assert ProductArea.objects.get(key="mine").status == "confirmed"
    # Agreeing with the manifest again hands the name back to it.
    c.patch("/api/w/connect/products/connect-labs/areas/cea", data=json.dumps({"name": "Renamed"}),
            content_type="application/json")
    imported(world, MANIFEST.replace("name: CEA", "name: Third"))
    cea.refresh_from_db()
    assert cea.name == "Third"


@pytest.mark.django_db
def test_a_manifest_says_what_the_areas_are_and_not_what_the_product_is_called(world):
    client(world["owner"]).patch("/api/w/connect/products/connect-labs", data=json.dumps({"name": "Labs"}),
                                 content_type="application/json")
    imported(world, MANIFEST)
    world["product"].refresh_from_db()
    assert (world["product"].name, world["product"].repos) == ("Labs", ["connect-labs"])


@pytest.mark.django_db
def test_an_edit_saves_only_what_it_was_given(world):
    """Two people edit at once: the second must not put back what the first changed."""
    held = Product.objects.get(pk=world["product"].pk)
    Product.objects.filter(pk=held.pk).update(description="Set meanwhile", manifest_sha="f" * 64)
    services.edit_product(held, name="Labs")
    now = Product.objects.get(pk=held.pk)
    assert (now.name, now.description, now.manifest_sha) == ("Labs", "Set meanwhile", "f" * 64)


@pytest.mark.parametrize(("pattern", "path", "claims"), [
    ("shop/pay/**", "shop/pay/cards/api.py", True), ("shop/pay/", "shop/pay/cards/api.py", True),
    ("shop/pay/", "shop/payroll/api.py", False), ("shop/pay.py", "shop/pay.py", True), ("shop/pay", "shop/pay/x.py", False),
])
def test_what_code_a_matcher_claims(pattern, path, claims):
    assert v.path_matches(pattern, path) is claims


@pytest.mark.parametrize("word", ["shop\n", "Shop", "shop--x", "", "a" * 65])
def test_a_key_is_one_word(word):
    assert not v.is_key(word) and v.is_key("shop-x")


@pytest.mark.django_db
def test_listing_many_products_costs_no_more_than_listing_one(world, django_assert_max_num_queries):
    c = client(world["owner"])
    with CaptureQueriesContext(connection) as one:
        assert c.get("/api/w/connect/products").status_code == 200
    for i in range(8):
        Product.objects.create(slug=f"p{i}", name=f"P{i}", workspace=world["product"].workspace)
    with django_assert_max_num_queries(len(one)):
        assert len(c.get("/api/w/connect/products").json()) == 9


def test_an_area_is_a_feature_or_a_foundation():
    assert [a.kind for a in mf.parse(MANIFEST).areas] == ["feature", "feature"]
    with pytest.raises(mf.ManifestError, match="feature or foundation"):
        mf.parse(MANIFEST.replace("name: CEA", "name: CEA\n    kind: important"))


@pytest.mark.django_db
def test_who_may_change_areas(world):
    body = {"key": "cea", "name": "CEA", "matchers": {"code": ["connect_labs/cea/**"]}}
    assert post(world["viewer"], "/products/connect-labs/areas", body).status_code == 403
    assert client(world["outsider"]).get("/api/products/connect-labs").status_code == 404
    r = post(world["owner"], "/products/connect-labs/areas", body)
    assert r.status_code == 201 and r.json()["status"] == "confirmed" and r.json()["entity"] == "area:connect-labs/cea"
    assert post(world["owner"], "/products/connect-labs/areas", body).status_code == 409
    got = client(world["viewer"]).get("/api/w/connect/products").json()
    assert [p["slug"] for p in got] == ["connect-labs"] and got[0]["may_manage"] is False
    r = client(world["above"]).patch("/api/w/connect/products/connect-labs/areas/cea",
                                     data=json.dumps({"description": "Cost per outcome."}),
                                     content_type="application/json")
    assert r.status_code == 200 and r.json()["description"] == "Cost per outcome."
    assert post(world["owner"], "/products/connect-labs/areas/cea/retire", {}).json()["status"] == "retired"
    assert post(world["owner"], "/products/connect-labs/areas", body).status_code == 409   # never reused
    log = client(world["viewer"]).get("/api/w/connect/products/connect-labs/changes").json()
    assert [c["action"] for c in log] == ["retired", "edited", "created"]
    with pytest.raises(ValidationError):
        AreaChange.objects.first().save()
    with pytest.raises(ValidationError):
        AreaChange.objects.first().delete()


# ---- usage reports -------------------------------------------------------------------------------------------------

REPORT = {"product": "connect-labs", "week_start": "2026-12-14", "generated_at": "2026-12-21T10:00:00Z",
          "source": ["audit_trail", "umami"],
          "areas": [{"key": "cea", "metrics": {"requests": 1234, "actions": 456, "people": 4, "sessions": 30,
                                               "errors": 12, "error_classes": {"PermissionDenied": 3, "Timeout": 9},
                                               "p95_ms": 840, "views": 300}},
                    {"key": "not-yet", "metrics": {"requests": 5}}],
          "unmapped": {"requests": 50, "top_prefixes": [{"prefix": "/foo/", "requests": 40}]}}


@pytest.mark.django_db
def test_a_usage_report_is_stored_as_counts_and_posting_it_again_replaces_it(world):
    ProductArea.objects.create(product=world["product"], key="cea", name="CEA", status="confirmed")
    r = post(world["owner"], "/products/connect-labs/area-usage", REPORT)
    assert r.status_code == 200, r.content
    assert r.json()["unknown"] == ["not-yet"]
    assert post(world["owner"], "/products/connect-labs/area-usage", REPORT).status_code == 200
    rows = set(AreaWeek.objects.values_list("area_key", "metric", "dim", "value"))
    assert ("cea", "requests", "", 1234) in rows and ("cea", "error_class", "Timeout", 9) in rows
    assert ("_unmapped", "requests", "", 50) in rows and len(rows) == AreaWeek.objects.count() == 10
    assert not any("/foo/" in str(r) for r in rows)
    usage = client(world["viewer"]).get("/api/w/connect/products/connect-labs/area-usage?weeks=1").json()
    assert usage["weeks"] == ["2026-12-14"] or usage["weeks"][-1] >= "2026-12-14"


@pytest.mark.django_db
@pytest.mark.parametrize("bad", [
    {"areas": [{"key": "cea", "metrics": {"requests": 1, "user_id": 7}}]},
    {"areas": [{"key": "cea", "metrics": {"requests": 1}, "emails": ["a@b.org"]}]},
    {"areas": [{"key": "cea", "metrics": {"requests": -1}}]},
    {"areas": [{"key": "cea", "metrics": {"requests": "many"}}]},
    {"areas": [{"key": "cea", "metrics": {"error_classes": {"timed out for someone@x.org": 1}}}]},
    {"week_start": "2026-12-15"},
    {"product": "ace-web"},
    {"people": ["someone"]},
])
def test_a_report_with_anything_identifying_or_unknown_is_refused_whole(world, bad):
    ProductArea.objects.create(product=world["product"], key="cea", name="CEA", status="confirmed")
    r = post(world["owner"], "/products/connect-labs/area-usage", {**REPORT, **bad})
    assert r.status_code == 422, r.content
    assert AreaWeek.objects.count() == 0


def _area(world, key="cea", **kw):
    return ProductArea.objects.create(product=world["product"], key=key, name=key, status=kw.get("status", "confirmed"))


def _send(world, *areas, **more):
    body = {"product": "connect-labs", "week_start": "2026-12-14", "generated_at": "2026-12-21T10:00:00Z",
            "areas": [{"key": k, "metrics": m, **(x[0] if x else {})} for k, m, *x in areas], **more}
    return post(world["owner"], "/products/connect-labs/area-usage", body)


def _held():
    return {(r.area_key, r.metric, r.actor): r.value for r in AreaWeek.objects.all()}


@pytest.mark.django_db
def test_sending_a_week_again_replaces_all_of_it_but_a_retired_areas_numbers(world):
    _area(world), _area(world, "maps"), _area(world, "gone")
    assert _send(world, ("cea", {"requests": 5, "errors": 1}), ("maps", {"requests": 7}),
                 ("gone", {"requests": 9})).status_code == 200
    ProductArea.objects.filter(key="gone").update(status="retired")
    r = _send(world, ("cea", {"requests": 6}))
    assert r.status_code == 200 and r.json()["complete"] is True
    assert _held() == {("cea", "requests", ""): 6, ("gone", "requests", ""): 9}
    # A report with nothing canopy knows would empty the week: it changes nothing.
    assert _send(world, ("nope", {"requests": 1}), unmapped={"requests": 3}).json()["stored"] == 0
    assert _held()[("cea", "requests", "")] == 6


@pytest.mark.django_db
def test_people_and_agents_are_kept_apart_and_the_total_stays_the_total(world):
    _area(world)
    split = {"by_actor": {"person": {"requests": 10, "people": 3}, "agent": {"requests": 90, "people": 2}}}
    assert _send(world, ("cea", {"requests": 100, "people": 4}, split)).status_code == 200
    assert _held() == {("cea", "requests", ""): 100, ("cea", "requests", "person"): 10,
                       ("cea", "requests", "agent"): 90, ("cea", "people", ""): 4, ("cea", "people", "person"): 3,
                       ("cea", "people", "agent"): 2}
    body = client(world["viewer"]).get("/api/w/connect/products/connect-labs/area-usage?weeks=26").json()
    [week] = [w for w in body["areas"][0]["weeks"] if w["metrics"]]
    assert week["metrics"] == {"requests": 100, "people": 4}
    assert week["by_actor"] == {"person": {"requests": 10, "people": 3}, "agent": {"requests": 90, "people": 2}}
    adds_up = {m["metric"]: m["adds_up"] for m in body["metrics"]}
    assert adds_up["requests"] and not (adds_up["people"] or adds_up["p95_ms"] or adds_up["sessions"])


ITEMS = [{"key": "wide-table", "opened": 14, "stayed": 9, "blocked": 0}, {"key": "plan-2026", "opened": 0}]


@pytest.mark.django_db
def test_an_areas_items_are_kept_by_key_and_a_count_left_out_is_not_zero(world):
    _area(world), _area(world, "maps")
    r = _send(world, ("cea", {"requests": 20}, {"items": ITEMS}), ("maps", {"requests": 2}))
    assert r.status_code == 200, r.content
    # What `get_area_usage`, the product's own read and a Brain run's all answer.
    got = usage.product_usage(world["product"], 1, now=dt.datetime(2026, 12, 16, tzinfo=dt.UTC))
    [cea, maps] = ProductUsageOut.model_validate(got).model_dump()["areas"]
    assert cea["weeks"][0]["items"] == {"wide-table": {"opened": 14, "stayed": 9, "blocked": 0},
                                        "plan-2026": {"opened": 0}}
    assert cea["weeks"][0]["metrics"] == {"requests": 20} and cea["weeks"][0]["error_classes"] == {}
    assert maps["weeks"][0]["items"] == {} and maps["weeks"][0]["metrics"] == {"requests": 2}
    # The next report of the week replaces them too, and one with none leaves none.
    assert _send(world, ("cea", {"requests": 20}, {"items": ITEMS[:1]}), ("maps", {"requests": 2})).status_code == 200
    assert set(AreaWeek.objects.exclude(dim="").values_list("dim", flat=True)) == {"wide-table"}
    assert _send(world, ("cea", {"requests": 20}), ("maps", {"requests": 2})).status_code == 200
    assert not AreaWeek.objects.exclude(dim="").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("items", [
    [{"key": "wide-table", "opened": 1, "user_id": 7}],
    [{"key": "wide-table", "opened": 1, "title": "Wide table"}],
    [{"key": "Wide table", "opened": 1}],
    [{"key": "a@b.org", "opened": 1}],
    [{"key": "f47ac10b-58cc-4372-a567-0e02b2c3d479", "opened": 1}],
    [{"key": "case-48213", "opened": 1}],
    [{"key": "wide-table", "opened": -1}],
    [{"key": "wide-table", "opened": 1.5}],
    [{"key": "wide-table"}],
    [{"opened": 1}],
    [{"key": "wide-table", "opened": 1}, {"key": "wide-table", "opened": 2}],
    [{"key": f"i{'abcdefghij'[i % 10]}{'abcdefghij'[i // 10 % 10]}{'abcdefghij'[i // 100]}", "opened": 1}
     for i in range(v.MOST_ITEMS + 1)],
])
def test_an_item_that_is_not_a_listed_name_with_whole_counts_refuses_the_report(world, items):
    _area(world)
    assert _send(world, ("cea", {"requests": 1}, {"items": items})).status_code == 422
    assert AreaWeek.objects.count() == 0


@pytest.mark.django_db
def test_a_whole_report_names_a_bounded_number_of_items(world, monkeypatch):
    _area(world), _area(world, "maps")
    monkeypatch.setattr(v, "MOST_REPORT_ITEMS", 3)
    both = [(k, {"requests": 1}, {"items": ITEMS}) for k in ("cea", "maps")]
    assert _send(world, *both).status_code == 422 and AreaWeek.objects.count() == 0
    assert _send(world, both[0]).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(("metrics", "split"), [
    ({"requests": 10}, {"person": {"requests": 6}, "agent": {"requests": 5}}),   # more than the total
    ({"people": 1}, {"person": {"people": 2}}),
    ({"actions": 10}, {"person": {"requests": 6}}),                              # no total to be part of
    ({"requests": 10}, {"robot": {"requests": 6}}),
    ({"p95_ms": 10}, {"person": {"p95_ms": 6}}),
])
def test_a_split_that_is_not_part_of_its_total_is_refused(world, metrics, split):
    _area(world)
    assert _send(world, ("cea", metrics, {"by_actor": split})).status_code == 422
    assert not AreaWeek.objects.exists() and not AreaReport.objects.exists()


@pytest.mark.django_db
def test_every_report_is_recorded_with_how_whole_the_week_was_and_what_it_counted(world):
    _area(world)
    says = {"requests": {"version": 1, "means": "Web requests."}}
    part = {"generated_at": "2026-12-17T00:00:00Z", "definitions": says}
    assert _send(world, ("cea", {"requests": 5}), **part).json()["complete"] is False
    assert _send(world, ("cea", {"requests": 9}), definitions=says, source=["audit_trail", "no one's words"],
                 areas_version="abc").json()["complete"] is True
    [report] = AreaReport.objects.all()                 # the half-finished count gave way to the whole one
    assert (report.counted_from, report.areas_version, report.version("requests")) == (["audit_trail"], "abc", 1)
    assert _send(world, ("cea", {"requests": 9}), definitions=says, source=["audit_trail"],
                 areas_version="abc").status_code == 200
    assert AreaReport.objects.count() == 1              # the same again is not another count
    says = {"requests": {"version": 2, "means": "Web requests and agent calls."}}
    assert _send(world, ("cea", {"requests": 90}), definitions=says).status_code == 200
    assert AreaReport.objects.count() == 2              # a finished week changed: both are kept
    body = client(world["viewer"]).get("/api/w/connect/products/connect-labs/area-usage?weeks=26").json()
    [row] = [r for r in body["reports"] if r["week_start"] == "2026-12-14"]
    assert row["state"] == "complete" and row["versions"] == {"requests": 2}
    assert {r["state"] for r in body["reports"] if r["week_start"] < "2026-12-14"} == {"none"}
    assert "Web requests and agent calls." in {m["means"] for m in body["metrics"]}
    assert _send(world, ("cea", {"requests": 9}), complete=False).json()["complete"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("bad", [
    {"generated_at": "2026-12-01T00:00:00Z"},                                      # before the week
    {"definitions": {"clicks": {"version": 1, "means": "Clicks."}}},
    {"definitions": {"requests": {"version": 0, "means": "Requests."}}},
    {"definitions": {"requests": {"version": 1, "means": "Requests by someone@x.org."}}},
    {"areas_version": "two words"},
])
def test_what_a_report_says_of_itself_is_checked(world, bad):
    _area(world)
    assert _send(world, ("cea", {"requests": 1}), **bad).status_code == 422


@pytest.mark.django_db
def test_an_older_count_does_not_replace_a_later_one(world):
    _area(world)
    assert _send(world, ("cea", {"requests": 9})).status_code == 200
    r = _send(world, ("cea", {"requests": 5}), generated_at="2026-12-17T00:00:00Z")
    assert r.status_code == 422 and "later count" in r.json()["detail"]
    assert _held() == {("cea", "requests", ""): 9}


@pytest.mark.django_db
def test_only_a_manager_posts_usage(world):
    assert post(world["viewer"], "/products/connect-labs/area-usage", REPORT).status_code == 403
