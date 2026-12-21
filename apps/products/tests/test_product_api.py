"""The product's own API (`/api/product/v1/`) and its keys: a key speaks for ONE product and no person, reaches that
prefix only, reports usage and proposes the manifest, reads its own areas and numbers back, and can confirm nothing."""
from __future__ import annotations

import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.products.models import AreaChange, AreaWeek, Product, ProductArea, ProductKey
from apps.workspaces.models import Workspace, WorkspaceMembership

User = get_user_model()

MANIFEST = """
product: connect-labs
name: Connect Labs
areas:
  - key: cea
    name: CEA
    code: [connect_labs/cea/**]
"""

REPORT = {"product": "connect-labs", "week_start": "2026-12-14", "source": ["audit_trail"],
          "areas": [{"key": "cea", "metrics": {"requests": 12, "people": 1}}],
          "unmapped": {"requests": 3, "top_prefixes": [{"prefix": "/foo/{id}/*", "requests": 3}]}}


@pytest.fixture
def world(db):
    owner = User.objects.create(username="owner", email="owner@x.org")
    viewer = User.objects.create(username="viewer", email="viewer@x.org")
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner)
    WorkspaceMembership.objects.create(workspace=connect, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=connect, user=viewer, role=WorkspaceMembership.VIEWER)
    labs = Product.objects.create(slug="connect-labs", name="Connect Labs", workspace=connect)
    other = Product.objects.create(slug="ace-web", name="ACE web", workspace=connect)
    _, raw = ProductKey.mint(labs, by=owner, label="labs secrets")
    return {"owner": owner, "viewer": viewer, "labs": labs, "other": other, "raw": raw}


def call(raw, method, path, body=None):
    c = Client()
    kw = {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
    if body is not None:
        return getattr(c, method)(path, data=json.dumps(body), content_type="application/json", **kw)
    return getattr(c, method)(path, **kw)


def test_the_key_proposes_the_manifest_and_reports_usage(world):
    r = call(world["raw"], "post", "/api/product/v1/manifest", {"manifest": MANIFEST})
    assert r.status_code == 200, r.content
    assert [a["key"] for a in r.json()["new"]] == ["cea"]
    area = ProductArea.objects.get(product=world["labs"], key="cea")
    assert area.status == ProductArea.PROPOSED  # a key proposes; only an owner confirms
    assert AreaChange.objects.filter(product=world["labs"], via="product:new", by=None).exists()

    r = call(world["raw"], "post", "/api/product/v1/area-usage", REPORT)
    assert r.status_code == 200, r.content
    assert r.json()["stored"] >= 2
    assert AreaWeek.objects.filter(product=world["labs"], area_key="cea", metric="requests").get().value == 12
    assert ProductKey.objects.get(product=world["labs"]).last_used_at is not None


def test_the_key_reads_its_own_product_back(world):
    call(world["raw"], "post", "/api/product/v1/manifest", {"manifest": MANIFEST})
    r = call(world["raw"], "get", "/api/product/v1/areas")
    assert r.status_code == 200
    body = r.json()
    assert body["product"] == "connect-labs"
    assert body["areas"][0]["key"] == "cea" and body["areas"][0]["pending"] is True
    assert call(world["raw"], "get", "/api/product/v1/area-usage?weeks=2").status_code == 200


def test_the_key_cannot_report_for_another_product(world):
    r = call(world["raw"], "post", "/api/product/v1/area-usage", {**REPORT, "product": "ace-web"})
    assert r.status_code == 422
    assert not AreaWeek.objects.exists()
    other = MANIFEST.replace("product: connect-labs", "product: ace-web")
    assert call(world["raw"], "post", "/api/product/v1/manifest", {"manifest": other}).status_code == 422


def test_an_identifying_field_is_refused_whole(world):
    bad = {**REPORT, "areas": [{"key": "cea", "metrics": {"requests": 1}, "user_id": 7}]}
    assert call(world["raw"], "post", "/api/product/v1/area-usage", bad).status_code == 422


@pytest.mark.parametrize(("method", "path"), [
    ("get", "/api/products"), ("get", "/api/me"), ("post", "/api/products/connect-labs/areas/cea/decide"),
    ("get", "/api/products/connect-labs/keys"),
])
def test_the_key_opens_nothing_outside_the_product_api(world, method, path):
    assert call(world["raw"], method, path, {} if method == "post" else None).status_code == 403


def test_a_revoked_or_made_up_key_is_refused(world):
    ProductKey.objects.update(revoked_at="2026-12-21T00:00:00Z")
    assert call(world["raw"], "get", "/api/product/v1/areas").status_code == 401
    assert call(ProductKey.PREFIX + "x" * 43, "get", "/api/product/v1/areas").status_code == 401


def test_a_person_cannot_use_the_product_api(world):
    c = Client()
    c.force_login(world["owner"])
    assert c.get("/api/product/v1/areas").status_code == 401


def test_owners_mint_and_revoke_keys_and_members_cannot(world):
    owner = Client()
    owner.force_login(world["owner"])
    r = owner.post("/api/w/connect/products/ace-web/keys", data=json.dumps({"label": "ace secrets"}),
                   content_type="application/json")
    assert r.status_code == 201, r.content
    raw = r.json()["key"]
    assert raw.startswith(ProductKey.PREFIX)
    key = ProductKey.objects.get(pk=r.json()["id"])
    assert key.token_hash != raw and raw not in json.dumps(owner.get("/api/w/connect/products/ace-web/keys").json())

    viewer = Client()
    viewer.force_login(world["viewer"])
    assert viewer.post("/api/w/connect/products/ace-web/keys", data="{}",
                       content_type="application/json").status_code == 403
    assert viewer.get("/api/w/connect/products/ace-web/keys").status_code == 403

    assert owner.post(f"/api/w/connect/products/ace-web/keys/{key.pk}/revoke").status_code == 200
    assert call(raw, "get", "/api/product/v1/areas").status_code == 401
