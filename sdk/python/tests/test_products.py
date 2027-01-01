"""A product's line to canopy: the signed request (both halves) and the client."""
from __future__ import annotations

import json
import time

import pytest

from canopy_sdk import contacts, products
from canopy_sdk.host import HostConfig
from canopy_sdk.keys import generate_private_key

CANOPY = "https://canopy.example.org"
AUD = products.endpoint_url(CANOPY, products.AREA_USAGE)
BODY = b'{"product":"shop"}'


@pytest.fixture()
def key():
    return generate_private_key("EdDSA")


def _token(key, **kw):
    return products.request_token("shop-site", key, AUD, "shop", **{"body": BODY, **kw})


def _verify(token, key, **kw):
    return products.verify_request(token, [key.public_key()], **{"audiences": [AUD], "body": BODY, **kw})


def test_a_request_round_trips(key):
    spent = []
    claims = _verify(_token(key, workspace="acme"), key, spend_jti=spent.append)
    assert (claims["iss"], claims["product"], claims["canopy_workspace"]) == ("shop-site", "shop", "acme")
    assert spent == [claims]


@pytest.mark.parametrize(("kw", "code"), [
    ({"audiences": [products.endpoint_url(CANOPY, products.MANIFEST)]}, "wrong_audience"),
    ({"body": BODY + b" "}, "wrong_body"),
])
def test_a_request_is_good_for_its_own_url_and_body_only(key, kw, code):
    with pytest.raises(products.ProductError) as exc:
        _verify(_token(key), key, **kw)
    assert exc.value.code == code


def test_a_request_is_good_for_its_own_method_and_query_only(key):
    token = _token(key, method="get", query="weeks=2")
    _verify(token, key, method="GET", query="weeks=2", require_bound=True)
    for kw, code in (({"method": "POST", "query": "weeks=2"}, "wrong_method"),
                     ({"method": "GET", "query": "weeks=26"}, "wrong_query")):
        with pytest.raises(products.ProductError) as exc:
            _verify(token, key, **kw)
        assert exc.value.code == code
    _verify(_token(key), key, method="GET")          # one without them passes until they are required
    with pytest.raises(products.ProductError) as exc:
        _verify(_token(key), key, method="GET", require_bound=True)
    assert exc.value.code == "incomplete"


def test_another_key_an_old_request_and_another_kind_of_token_are_refused(key):
    other = generate_private_key("EdDSA")
    contact = contacts.update_token("shop-site", key, AUD, [{"sub": "a", "version": 1}])
    for token, code in ((_token(other), "bad_signature"), (_token(key, now=time.time() - 3600), "expired"),
                        (contact, "bad_typ")):
        with pytest.raises(products.ProductError) as exc:
            _verify(token, key)
        assert exc.value.code == code


def test_a_refused_body_does_not_spend_the_request(key):
    spent = []
    with pytest.raises(products.ProductError):
        _verify(_token(key), key, body=b"other", spend_jti=spent.append)
    assert spent == []


def test_the_client_signs_what_it_sends(key):
    sent = []

    def send(method, url, body, headers):
        sent.append((method, url, body, headers))
        return 200, b'{"stored": 2}'

    config = HostConfig(signing_key=key, canopy_base_url=CANOPY, app_name="shop-site", workspace="acme")
    client = products.ProductClient.from_host(config, "shop", send=send)
    assert client.report_week("2026-12-14", {"cart": {"requests": 3}}, unmapped_requests=1) == {"stored": 2}
    client.usage(weeks=2)
    method, url, body, headers = sent[0]
    assert (method, url) == ("POST", AUD)
    sent_body = json.loads(body)
    assert sent_body["areas"] == [{"key": "cart", "metrics": {"requests": 3}}] and sent_body["generated_at"]
    _verify(headers["Authorization"].removeprefix("Bearer "), key, body=body, method="POST", require_bound=True)
    method, url, body, headers = sent[1]
    assert (method, url, body) == ("GET", AUD + "?weeks=2", b"")
    _verify(headers["Authorization"].removeprefix("Bearer "), key, body=b"", method="GET", query="weeks=2",
            require_bound=True)


def test_a_report_says_who_used_it_and_what_it_counted():
    sent = []
    client = products.ProductClient("shop", canopy_url=CANOPY, key="cprk_x",
                                    send=lambda _m, _u, body, _h: sent.append(json.loads(body)) or (200, b"{}"))
    says = {"requests": {"version": 1, "means": "Web requests."}}
    client.report_week("2026-12-14", {"cart": {"requests": 3, "by_actor": {"person": {"requests": 1}}}},
                       definitions=says, areas_version=products.manifest_version("product: shop"), complete=False)
    [body] = sent
    assert body["areas"] == [{"key": "cart", "metrics": {"requests": 3}, "by_actor": {"person": {"requests": 1}}}]
    assert body["definitions"] == says and len(body["areas_version"]) == 64 and body["complete"] is False


def test_an_areas_items_are_sent_as_a_list_and_only_when_given():
    sent = []
    client = products.ProductClient("shop", canopy_url=CANOPY, key="cprk_x",
                                    send=lambda _m, _u, body, _h: sent.append(json.loads(body)) or (200, b"{}"))
    client.report_week("2026-12-14", {"templates": {"requests": 3, "items": {"wide-table": {"opened": 3, "blocked": 0}}},
                                      "cart": {"requests": 1}})
    assert sent[0]["areas"] == [
        {"key": "templates", "metrics": {"requests": 3}, "items": [{"key": "wide-table", "opened": 3, "blocked": 0}]},
        {"key": "cart", "metrics": {"requests": 1}}]


def test_mail_carries_html_only_when_given():
    sent = []
    client = products.ProductClient("shop", canopy_url=CANOPY, key="cprk_x",
                                    send=lambda _m, _u, body, _h: sent.append(json.loads(body)) or (200, b"{}"))
    client.send_mail("pat@home.example", "s", "t", idempotency_key="k-0000001")
    client.send_mail("pat@home.example", "s", "t", idempotency_key="k-0000002", html="<p>t</p>")
    assert set(sent[0]) == {"to", "subject", "text", "idempotency_key"}
    assert sent[1]["html"] == "<p>t</p>" and sent[1]["text"] == "t"


def test_the_client_sends_a_product_key_and_names_canopys_refusal():
    def send(method, url, body, headers):
        assert headers["Authorization"] == "Bearer cprk_x"
        return 401, b'{"detail": "not_linked: no"}'

    with pytest.raises(products.ProductError) as exc:
        products.ProductClient("shop", canopy_url=CANOPY, key="cprk_x", send=send).areas()
    assert (exc.value.code, exc.value.status) == ("not_linked", 401)


@pytest.mark.parametrize("kw", [{}, {"key": "cprk_x", "site_name": "s", "signing_key": "pem"}, {"signing_key": "pem"}])
def test_the_client_takes_exactly_one_credential(kw):
    with pytest.raises(products.ProductError) as exc:
        products.ProductClient("shop", canopy_url=CANOPY, **kw)
    assert exc.value.code == "not_configured"
