"""Products and their areas (`apps/products`): the manifest, importing it as proposals owners decide, who may change
areas, the append-only change log, and the weekly usage a product reports (counts only, nothing identifying)."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client

from apps.products import manifest as mf
from apps.products import vocabulary as v
from apps.products.models import AreaChange, AreaWeek, Product, ProductArea
from apps.workspaces.models import Workspace, WorkspaceMembership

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


@pytest.fixture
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


def client(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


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


# ---- importing as proposals, deciding them ----------------------------------------------------------------------

@pytest.mark.django_db
def test_an_import_proposes_and_an_owner_confirms(world):
    r = post(world["owner"], "/products/connect-labs/import", {"manifest": MANIFEST})
    assert r.status_code == 200, r.content
    assert [a["key"] for a in r.json()["new"]] == ["data-workspace", "cea"]
    assert set(ProductArea.objects.values_list("status", flat=True)) == {"proposed"}
    again = post(world["owner"], "/products/connect-labs/import", {"manifest": MANIFEST}).json()
    assert again["new"] == [] and sorted(again["unchanged"]) == ["cea", "data-workspace"]

    r = post(world["owner"], "/products/connect-labs/areas/cea/decide", {"decision": "confirm"})
    assert r.json()["area"]["status"] == "confirmed"
    r = post(world["above"], "/products/connect-labs/areas/data-workspace/decide", {"decision": "reject"})
    assert r.status_code == 200 and r.json()["area"] is None
    assert not ProductArea.objects.filter(key="data-workspace").exists()

    changed = MANIFEST.replace("name: CEA", "name: Cost effectiveness").replace("  - key: data-workspace", "  - key: x",
                                                                              1)
    got = post(world["owner"], "/products/connect-labs/import", {"manifest": changed}).json()
    assert [a["key"] for a in got["changed"]] == ["cea"]
    cea = ProductArea.objects.get(key="cea")
    assert cea.name == "CEA" and cea.pending["name"] == "Cost effectiveness"     # confirmed: waits for a decision
    post(world["owner"], "/products/connect-labs/areas/cea/decide", {"decision": "confirm"})
    cea.refresh_from_db()
    assert cea.name == "Cost effectiveness" and cea.pending is None

    gone = MANIFEST.replace("  - key: cea\n    name: CEA\n    code: [connect_labs/cea/**]\n", "")
    assert [a["key"] for a in post(world["owner"], "/products/connect-labs/import",
                                   {"manifest": gone}).json()["gone"]] == ["cea", "x"]
    post(world["owner"], "/products/connect-labs/areas/cea/decide", {"decision": "confirm"})
    assert ProductArea.objects.get(key="cea").status == "retired"
    assert post(world["owner"], "/products/connect-labs/import", {"manifest": MANIFEST}).json()["retired"] == ["cea"]
    actions = list(AreaChange.objects.filter(area_key="cea").order_by("pk").values_list("action", flat=True))
    assert actions == ["proposed", "confirmed", "proposed", "confirmed", "proposed", "confirmed"]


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


@pytest.mark.django_db
def test_only_a_manager_posts_usage(world):
    assert post(world["viewer"], "/products/connect-labs/area-usage", REPORT).status_code == 403
