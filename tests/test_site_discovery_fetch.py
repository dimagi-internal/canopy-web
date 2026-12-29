"""What reading a site's published facts may make canopy fetch (`GET …/host-sites/discover`).

An admin types the address, and the document found there names a second one (its keys), so both requests are held to the
same rules. These run the real route against a real HTTPS server: only the name's DNS answer is made up, and the
connection to the public address it gives is carried to the test server.
"""
from __future__ import annotations

import json
import time

import pytest
from canopy_sdk import fetch
from canopy_sdk import site as site_doc
from canopy_sdk.keys import generate_private_key, public_jwk
from django.contrib.auth import get_user_model
from django.test import Client

from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.https_site import HOST, PUBLIC, cert, https_site  # noqa: F401 — fixtures
from tests._speed import limit

pytestmark = pytest.mark.django_db

DOC, KEYS = "/canopy/site.json", "/canopy/jwks.json"
SECRET = "do-not-repeat-this"


@pytest.fixture
def site(https_site):  # noqa: F811 — the imported fixture
    return https_site


@pytest.fixture
def key():
    return generate_private_key("EdDSA")


def _token(key, *, name="a-site", jwks_url=f"https://{HOST}{KEYS}") -> bytes:
    facts = {"origins": [f"https://{HOST}"], "jwks_url": jwks_url, "issuer": "", "mcp_resource": ""}
    return site_doc.sign_site_document(key, site_doc.site_document(name, site=facts)).encode()


def _publish(site, key, **over):
    site.answers[DOC] = (200, {}, _token(key, **over))
    site.answers[KEYS] = (200, {}, json.dumps({"keys": [{**public_jwk(key), "use": "sig"}]}).encode())


@pytest.fixture
def read():
    """Read an address as a workspace admin who is not its owner."""
    owner = get_user_model().objects.create_user("own", "own@example.com", "pw")
    admin = get_user_model().objects.create_user("adm", "adm@example.com", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(user=admin, workspace=ws, role=WorkspaceMembership.ADMIN)
    client = Client()
    client.force_login(admin)
    return lambda address=f"https://{HOST}{DOC}": client.get(
        "/api/workspaces/acme/host-sites/discover", {"address": address}, headers={"Authorization": ""})


def test_both_requests_go_to_the_vetted_address_and_carry_nothing_of_canopys(site, key, read, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text(f"machine {HOST} login canopy password {SECRET}\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    _publish(site, key)
    response = read()
    assert response.status_code == 200, response.content
    assert response.json()["name"] == "a-site"
    assert site.paths == [DOC, KEYS] and site.connected == [PUBLIC, PUBLIC]
    for _, headers in site.asked:
        assert set(headers) == {"host", "accept", "accept-encoding", "user-agent"}


@pytest.mark.parametrize("address", [
    f"http://{HOST}{DOC}", f"https://user:{SECRET}@{HOST}{DOC}", f"https://{HOST}:8443{DOC}", "https://[",
    "https://127.0.0.1/site.json", "https://169.254.169.254/site.json", "https://10.0.0.5/site.json",
    "https://[::1]/site.json", "https://[::ffff:169.254.169.254]/site.json", "https://\u00e9\u008f.example.org/site.json",
])
def test_an_address_that_is_not_plain_public_https_is_never_connected_to(site, read, address):
    response = read(address)
    assert response.status_code == 422 and SECRET not in response.json()["detail"]
    assert site.connected == []


def test_an_address_on_another_port_is_told_which_port_is_read(read):
    detail = read(f"https://{HOST}:8443{KEYS}").json()["detail"]
    assert "could not read a site.json: port 8443 is not read, only the standard https port (443). " in detail


@pytest.mark.parametrize("answers", [["10.1.2.3"], ["127.0.0.1"], ["169.254.169.254"], ["100.64.0.1"],
                                     ["fd00:ec2::254"], [PUBLIC, "192.168.1.1"]])
def test_a_name_that_resolves_to_a_private_address_is_never_connected_to(site, read, answers):
    site.dns = lambda host: answers
    response = read()
    assert response.status_code == 422 and site.connected == []
    assert not any(a in response.json()["detail"] for a in answers), "nor does it say what a name resolves to inside"


def test_a_name_that_changes_its_answer_after_the_check_is_not_asked_again(site, key, read):
    """One lookup per request: the address vetted is the one connected to, for the keys too."""
    _publish(site, key)
    seen = []

    def rebind(host):
        # Public for each request's check, private for anything that looks again.
        seen.append(host)
        return [PUBLIC] if len(seen) <= 2 else ["169.254.169.254"]

    site.dns = rebind
    assert read().status_code == 200
    assert len(site.lookups) == 2 and site.connected == [PUBLIC, PUBLIC]


@pytest.mark.parametrize("jwks_url", [
    f"http://{HOST}{KEYS}", "https://169.254.169.254/latest/meta-data", "https://127.0.0.1/keys",
    f"https://{HOST}:22/keys", f"https://user:{SECRET}@{HOST}/keys", "https://inside.example.org/keys",
])
def test_the_keys_a_document_names_are_held_to_the_same_rules(site, key, read, jwks_url):
    """The document is whatever the address served: naming a private address in it must not get it fetched."""
    site.dns = lambda host: ["10.0.0.9"] if host.startswith("inside") else [PUBLIC]
    _publish(site, key, jwks_url=jwks_url)
    response = read()
    assert response.status_code == 422
    assert site.paths == [DOC] and site.connected == [PUBLIC]
    detail = response.json()["detail"]
    assert SECRET not in detail and "10.0.0.9" not in detail


@pytest.mark.parametrize("path", [DOC, KEYS])
def test_a_redirect_is_not_followed(site, key, read, path):
    _publish(site, key)
    site.answers["/elsewhere"] = site.answers[path]
    site.answers[path] = (302, {"Location": f"https://{HOST}/elsewhere"}, b"")
    response = read()
    assert response.status_code == 422 and "302" in response.json()["detail"]
    assert "/elsewhere" not in site.paths


@pytest.mark.parametrize("path", [DOC, KEYS])
def test_an_oversized_answer_is_refused(site, key, read, path):
    _publish(site, key)
    site.answers[path] = (200, {}, b'{"keys": "' + b"x" * (fetch.MAX_DOCUMENT_BYTES + 1) + b'"}')
    response = read()
    assert response.status_code == 422 and "more than" in response.json()["detail"]


@pytest.mark.parametrize("path", [DOC, KEYS])
@pytest.mark.parametrize("where", ["headers", "body"])
def test_an_answer_that_drips_is_cut_off(site, key, read, monkeypatch, path, where):
    """Each byte arrives well inside the read timeout, so only a limit on the whole answer ends it."""
    monkeypatch.setattr(fetch.get_json, "__kwdefaults__", {**fetch.get_json.__kwdefaults__, "timeout": 0.3})
    monkeypatch.setattr(fetch.get_text, "__kwdefaults__", {**fetch.get_text.__kwdefaults__, "timeout": 0.3})
    monkeypatch.setattr("apps.embedding.jwks.TIMEOUT_SECONDS", 0.3)
    _publish(site, key)

    def drip(handler):
        if where == "body":
            handler.send_response(200)
            handler.end_headers()
        else:
            handler.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
        for _ in range(400):
            handler.wfile.write(b"a")
            handler.wfile.flush()
            time.sleep(0.1)

    site.answers[path] = drip
    began = time.monotonic()
    response = read()
    assert response.status_code == 422 and "TimeoutError" in response.json()["detail"]
    assert time.monotonic() - began < limit(4)


@pytest.mark.parametrize("body", [
    (403, {}, json.dumps({"detail": SECRET}).encode()),
    (500, {}, SECRET.encode()),
    (200, {}, SECRET.encode()),
    (200, {}, json.dumps({"password": SECRET}).encode()),
    (200, {}, SECRET.encode() + b"\xff"),
])
@pytest.mark.parametrize("path", [DOC, KEYS])
def test_a_refusal_never_repeats_what_the_address_answered(site, key, read, path, body):
    _publish(site, key)
    site.answers[path] = body
    response = read()
    assert response.status_code == 422
    assert SECRET not in response.content.decode()


def test_nor_what_an_unverified_document_says(site, key, read):
    """A well-formed token whose signature nothing has checked, with a value canopy cannot read."""
    import jwt

    claims = {"v": 1, "iss": SECRET, "iat": 1, "site": {"origins": [f"https://{HOST}/{SECRET}"]}}
    site.answers[DOC] = (200, {}, jwt.encode(claims, key, algorithm="EdDSA").encode())
    response = read()
    assert response.status_code == 422 and SECRET not in response.content.decode()
