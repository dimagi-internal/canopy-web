"""What reading a site's published facts may make canopy fetch (`GET …/host-sites/discover`).

An admin types the address, and the document found there names a second one (its keys), so both requests are held to the
same rules. These run the real route against a real HTTPS server: only the name's DNS answer is made up, and the
connection to the public address it gives is carried to the test server.
"""
from __future__ import annotations

import datetime
import http.server
import json
import socket
import ssl
import threading
import time

import pytest
from canopy_sdk import fetch
from canopy_sdk import site as site_doc
from canopy_sdk.keys import generate_private_key, public_jwk
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.contrib.auth import get_user_model
from django.test import Client

from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

HOST = "site.example.org"
PUBLIC = "93.184.216.34"
DOC, KEYS = "/canopy/site.json", "/canopy/jwks.json"
SECRET = "do-not-repeat-this"


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    """A certificate for HOST and no other name, trusted by the client below."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.datetime.now(datetime.UTC)
    made = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    path = tmp_path_factory.mktemp("tls") / "site.pem"
    path.write_bytes(made.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return path


class _Site:
    """What the server answers per path, what it was asked, and what its name resolves to."""

    def __init__(self):
        self.answers: dict = {}
        self.asked: list[tuple[str, dict]] = []
        self.connected: list[str] = []
        self.lookups: list[str] = []
        self.dns = lambda host: [PUBLIC]

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.asked]


@pytest.fixture
def site(cert, monkeypatch):
    s = _Site()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            s.asked.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            answer = s.answers.get(self.path, (404, {}, b""))
            if callable(answer):
                return answer(self)
            status, headers, body = answer
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.handle_error = lambda *a: None   # a client that hangs up is what these tests are about
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    really_connect, really_trust, really_look_up = \
        socket.create_connection, ssl.create_default_context, socket.getaddrinfo

    def connect(address, *args, **kwargs):
        s.connected.append(address[0])
        return really_connect(server.server_address if address[0] == PUBLIC else address, *args, **kwargs)

    def look_up(host, *args, **kwargs):
        if host.split(".")[-2:] != ["example", "org"]:   # the database, an address already
            return really_look_up(host, *args, **kwargs)
        host.encode("idna")   # as the real one: a name it cannot encode is a UnicodeError
        s.lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in s.dns(host)]

    monkeypatch.setattr(fetch.socket, "create_connection", connect)
    monkeypatch.setattr(fetch.socket, "getaddrinfo", look_up)
    monkeypatch.setattr(fetch.ssl, "create_default_context", lambda: really_trust(cafile=str(cert)))
    yield s
    server.shutdown()
    server.server_close()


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
        assert set(headers) == {"host", "accept", "accept-encoding"}


@pytest.mark.parametrize("address", [
    f"http://{HOST}{DOC}", f"https://user:{SECRET}@{HOST}{DOC}", f"https://{HOST}:8443{DOC}", "https://[",
    "https://127.0.0.1/site.json", "https://169.254.169.254/site.json", "https://10.0.0.5/site.json",
    "https://[::1]/site.json", "https://[::ffff:169.254.169.254]/site.json", "https://\u00e9\u008f.example.org/site.json",
])
def test_an_address_that_is_not_plain_public_https_is_never_connected_to(site, read, address):
    response = read(address)
    assert response.status_code == 422 and SECRET not in response.json()["detail"]
    assert site.connected == []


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
        for _ in range(80):
            handler.wfile.write(b"a")
            handler.wfile.flush()
            time.sleep(0.1)

    site.answers[path] = drip
    began = time.monotonic()
    response = read()
    assert response.status_code == 422 and "TimeoutError" in response.json()["detail"]
    assert time.monotonic() - began < 4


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
