"""A product that is a host site reports with the key it already signs with (`product_auth`): real signed requests,
built by the SDK's own client, through the real routes. And the owners' side: add a product, link its site."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

import pytest
from canopy_sdk import products as wire
from canopy_sdk.keys import generate_private_key, public_pem
from django.contrib.auth import get_user_model
from django.test import Client

from apps.products.models import AreaWeek, Product, ProductArea, ProductKey
from apps.tokens.models import AppCredential
from apps.workspaces.models import Workspace, WorkspaceMembership

User = get_user_model()
BASE = "https://canopy.example.org"
MANIFEST = {"product": "shop", "name": "Shop", "areas": [{"key": "cart", "name": "Cart"}]}


def _workspace(slug):
    owner = User.objects.create(username=f"{slug}-owner", email=f"owner@{slug}.org")
    ws = Workspace.objects.create(slug=slug, display_name=slug, created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    key = generate_private_key("EdDSA")
    site = AppCredential.create_credential(name="shop-site", created_by=owner, workspace=ws)
    site.public_keys = [public_pem(key)]
    site.save(update_fields=["public_keys"])
    return {"owner": owner, "ws": ws, "site": site, "key": key}


@pytest.fixture
def acme(db, settings):
    settings.CANOPY_PUBLIC_BASE_URL = BASE
    w = _workspace("acme")
    w["product"] = Product.objects.create(slug="shop", name="Shop", workspace=w["ws"], site=w["site"])
    return w


def _send(method, url, body, headers):
    parts = urlsplit(url)
    c = Client(enforce_csrf_checks=True)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    kw = {"HTTP_AUTHORIZATION": headers["Authorization"]}
    r = c.get(path, **kw) if method == "GET" else c.post(path, data=body, content_type="application/json", **kw)
    return r.status_code, r.content


def client(w, product="shop", *, key=None, site="shop-site", send=_send):
    return wire.ProductClient(product, canopy_url=BASE, site_name=site, signing_key=key or w["key"],
                              workspace=w["ws"].slug, send=send)


def _code(call):
    with pytest.raises(wire.ProductError) as exc:
        call()
    return exc.value.code


def test_a_linked_site_sends_its_areas_reports_and_reads_back(acme):
    c = client(acme)
    assert [a["key"] for a in c.send_areas(MANIFEST)["new"]] == ["cart"]   # no source code named: none is needed
    assert ProductArea.objects.get().status == ProductArea.CONFIRMED
    assert c.report_week("2026-12-14", {"cart": {"requests": 12}})["stored"] == 1
    assert AreaWeek.objects.get().value == 12
    assert c.areas()["areas"][0]["key"] == "cart"
    assert c.usage(weeks=2)["product"] == "shop"
    p = Product.objects.get()
    assert p.last_report_at is not None and p.last_report_via == "site"


def test_a_site_speaks_only_for_a_product_linked_to_it(acme):
    Product.objects.create(slug="other", name="Other", workspace=acme["ws"])
    assert _code(client(acme, "other").areas) == "not_linked"
    assert _code(client(acme, "never-existed").areas) == "not_linked"
    Product.objects.filter(slug="shop").update(site=None)
    assert _code(client(acme).areas) == "not_linked"


def test_another_workspaces_site_of_the_same_name_is_refused(acme):
    rival = _workspace("rival")
    assert _code(client(rival).areas) == "not_linked"
    assert _code(client(acme, key=rival["key"]).areas) == "bad_signature"


def test_a_revoked_site_stops_at_once(acme):
    from django.utils import timezone
    AppCredential.objects.filter(pk=acme["site"].pk).update(revoked_at=timezone.now())
    assert _code(client(acme).areas) == "unknown_issuer"


def test_a_request_is_used_once_and_for_its_own_url_and_body(acme):
    seen = []

    def record(method, url, body, headers):
        seen.append((method, url, body, headers))
        return _send(method, url, body, headers)

    client(acme, send=record).send_areas(MANIFEST)
    method, url, body, headers = seen[0]
    status, raw = _send(method, url, body, headers)
    assert status == 401 and b"replayed" in raw

    signed = []
    client(acme, send=lambda *a: signed.append(a) or (200, b"{}")).send_areas(MANIFEST)
    method, url, body, headers = signed[0]
    status, raw = _send(method, url, body + b" ", headers)
    assert status == 401 and b"wrong_body" in raw
    status, raw = _send(method, url.replace("manifest", "area-usage"), body, headers)
    assert status == 401 and b"wrong_audience" in raw


def test_a_request_is_for_its_own_method_and_query(acme):
    signed = []
    client(acme, send=lambda *a: signed.append(a) or (200, b"{}")).usage(weeks=2)
    method, url, body, headers = signed[0]
    status, raw = _send(method, url.replace("weeks=2", "weeks=26"), body, headers)
    assert status == 401 and b"wrong_query" in raw
    status, raw = _send("POST", url, body, headers)
    assert status == 401 and b"wrong_method" in raw
    assert _send(method, url, body, headers)[0] == 200      # a refusal did not spend it
    unbound = wire.request_token("shop-site", acme["key"], url.split("?")[0], "shop", workspace="acme")
    status, raw = _send(method, url, body, {"Authorization": f"Bearer {unbound}"})
    assert status == 401 and b"incomplete" in raw


def test_a_signed_request_opens_nothing_else(acme):
    signed = []
    client(acme, send=lambda *a: signed.append(a) or (200, b"{}")).areas()
    auth = signed[0][3]["Authorization"]
    for path in ("/api/products", "/api/me/", "/api/products/shop/connection"):
        assert Client().get(path, HTTP_AUTHORIZATION=auth).status_code in (401, 403)


def test_no_credential_is_a_401(acme):
    assert Client().get("/api/product/v1/areas").status_code == 401
    assert Client().get("/api/product/v1/areas", HTTP_AUTHORIZATION="Bearer a.b.c").status_code in (400, 401)


def test_requests_are_limited(acme, settings):
    settings.PRODUCT_API_LIMIT = 1
    c = client(acme)
    c.areas()
    assert _code(c.areas) == "rate_limited"


def test_a_stranger_cannot_use_up_what_a_site_may_send(acme, settings):
    """Anyone can write a site's name in a token; only a signature that holds counts against the site."""
    settings.PRODUCT_API_LIMIT = 2
    calls = iter(range(100))

    def from_elsewhere(method, url, body, headers):
        parts = urlsplit(url)
        r = Client().get(parts.path, HTTP_AUTHORIZATION=headers["Authorization"], REMOTE_ADDR=f"203.0.113.{next(calls)}")
        return r.status_code, r.content

    forged = client(acme, key=generate_private_key("EdDSA"), send=from_elsewhere)
    assert {_code(forged.areas) for _ in range(6)} != {"rate_limited"}
    real = client(acme, send=from_elsewhere)
    real.areas()
    real.areas()
    assert _code(real.areas) == "rate_limited"                    # its own, from wherever it calls


def test_a_product_keys_requests_are_limited(acme, settings):
    settings.PRODUCT_API_LIMIT = 1
    _, raw = ProductKey.mint(acme["product"], by=acme["owner"])
    c = wire.ProductClient("shop", canopy_url=BASE, key=raw, send=_send)
    c.areas()
    assert _code(c.areas) == "rate_limited"


# ---- the owners' side -------------------------------------------------------------------------------------------

def _as(user):
    c = Client()
    c.force_login(user)
    return c


def _json(c, method, path, body):
    return getattr(c, method)(path, data=json.dumps(body), content_type="application/json")


def test_an_owner_adds_a_product_and_links_its_site(acme):
    c = _as(acme["owner"])
    r = _json(c, "post", "/api/products", {"workspace": "acme", "slug": "till", "name": "Till"})
    assert r.status_code == 201, r.content
    r = _json(c, "patch", "/api/products/till", {"site": "shop-site"})
    assert r.status_code == 200, r.content
    got = c.get("/api/products/till/connection").json()
    assert (got["site"], got["sites"], got["keys"], got["last_report_via"]) == ("shop-site", ["shop-site"], 0, "")
    assert client(acme, "till").areas()["product"] == "till"
    assert _json(c, "patch", "/api/products/till", {"site": ""}).status_code == 200
    assert _code(client(acme, "till").areas) == "not_linked"
    assert Product.objects.get(slug="till").name == "Till"


def test_only_a_site_of_the_products_own_workspace_can_be_linked(acme):
    rival = _workspace("rival")
    AppCredential.objects.filter(pk=rival["site"].pk).update(name="rival-site")
    r = _json(_as(acme["owner"]), "patch", "/api/products/shop", {"site": "rival-site"})
    assert r.status_code == 422
    assert Product.objects.get(slug="shop").site == acme["site"]


def test_a_taken_slug_and_a_bad_one_are_refused(acme):
    c = _as(acme["owner"])
    assert _json(c, "post", "/api/products", {"workspace": "acme", "slug": "shop", "name": "X"}).status_code == 409
    assert _json(c, "post", "/api/products", {"workspace": "acme", "slug": "No Good", "name": "X"}).status_code == 422


def test_only_the_workspaces_owners_and_admins_may(acme):
    viewer = User.objects.create(username="v", email="v@acme.org")
    WorkspaceMembership.objects.create(workspace=acme["ws"], user=viewer, role=WorkspaceMembership.VIEWER)
    rival = _workspace("rival")
    for user in (viewer, rival["owner"]):
        c = _as(user)
        assert _json(c, "post", "/api/products", {"workspace": "acme", "slug": "n", "name": "N"}).status_code == 403
        assert _json(c, "patch", "/api/products/shop", {"site": ""}).status_code in (403, 404)
        assert c.get("/api/products/shop/connection").status_code in (403, 404)
    # The address's workspace is never widened by the body.
    r = _json(_as(rival["owner"]), "post", "/api/w/rival/products", {"workspace": "acme", "slug": "n", "name": "N"})
    assert r.status_code == 403
