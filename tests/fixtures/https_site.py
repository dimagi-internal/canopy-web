"""A real HTTPS server standing in for a site, at a public address that is only made up.

`HOST` resolves to `PUBLIC` (or to whatever a test sets `dns` to), a connection to `PUBLIC` is carried to the server,
and its certificate is for `HOST` alone. So a test sees what canopy connects to, how often it looks the name up, and what it
sends. Import `cert` and `https_site` into the test's module.
"""
from __future__ import annotations

import datetime
import http.server
import socket
import ssl
import threading

import anyio
import httpcore2
import pytest
from canopy_sdk import fetch
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HOST = "site.example.org"
PUBLIC = "93.184.216.34"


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


class Site:
    """What the server answers per path, what it was asked, and what its name resolves to."""

    def __init__(self):
        self.answers: dict = {}
        self.asked: list[tuple[str, dict]] = []
        self.connected: list[str] = []
        self.ports: list[int] = []
        #: Public addresses nothing answers at.
        self.dead: set[str] = set()
        self.lookups: list[str] = []
        self.bodies: list[bytes] = []
        self.dns = lambda host: [PUBLIC]

    @property
    def paths(self) -> list[str]:
        return [path for path, _ in self.asked]


@pytest.fixture
def https_site(cert, monkeypatch):
    s = Site()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            s.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            self.do_GET()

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

    def note(host, port):
        s.connected.append(host)
        s.ports.append(port)
        if host in s.dead:
            raise ConnectionRefusedError(host)

    def connect(address, *args, **kwargs):
        note(*address)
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

    # The async client the MCP gateway uses: the same server, for the same address only.
    really_connect_tcp = anyio.connect_tcp

    async def connect_tcp(remote_host, remote_port, **kwargs):
        note(remote_host, remote_port)
        assert remote_host == PUBLIC, "an address, and the vetted one"
        return await really_connect_tcp(*s.serving, **kwargs)

    s.serving = server.server_address
    monkeypatch.setattr(anyio, "connect_tcp", connect_tcp)
    monkeypatch.setattr(httpcore2, "default_ssl_context", lambda **kw: really_trust(cafile=str(cert)))
    yield s
    server.shutdown()
    server.server_close()
