"""config/db_tls.py (the DB_SSLMODE switch and verify-full probe) and config/redis_url.py."""
from __future__ import annotations

import environ
import pytest
from cryptography import x509
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command

from config import db_pool
from config.db_tls import RDS_CA_BUNDLE, apply_tls, probe
from config.redis_url import with_auth

PG = "django.db.backends.postgresql"


def _dbs():
    return {"default": {"ENGINE": PG, "NAME": "canopy_web", "OPTIONS": {}}}


def test_unset_changes_nothing():
    assert apply_tls(_dbs(), "") == _dbs()


def test_verify_full_sets_mode_and_bundle():
    opts = apply_tls(_dbs(), "verify-full")["default"]["OPTIONS"]
    assert opts == {"sslmode": "verify-full", "sslrootcert": str(RDS_CA_BUNDLE)}


def test_tls_survives_the_pool(monkeypatch):
    # connectlabs.py applies TLS first, then db_pool.apply: the pool must keep the options.
    monkeypatch.setenv("DB_POOL", "1")
    db = db_pool.apply(apply_tls(_dbs(), "verify-full"), environ.Env())["default"]
    assert db["OPTIONS"]["sslmode"] == "verify-full" and "pool" in db["OPTIONS"]


def test_rollback_to_require_drops_the_rootcert():
    dbs = _dbs()
    dbs["default"]["OPTIONS"].update(sslmode="verify-full", sslrootcert="/x.pem")
    assert apply_tls(dbs, "require")["default"]["OPTIONS"] == {"sslmode": "require"}


def test_bundle_holds_the_labs_rds_ca():
    # labs-jj-postgres uses rds-ca-rsa2048-g1.
    certs = x509.load_pem_x509_certificates(RDS_CA_BUNDLE.read_bytes())
    assert any("Amazon RDS us-east-1 Root CA RSA2048 G1" in c.subject.rfc4514_string() for c in certs)


def test_verifying_without_bundle_or_unknown_mode_refuses(tmp_path):
    with pytest.raises(ImproperlyConfigured, match="missing"):
        apply_tls(_dbs(), "verify-full", tmp_path / "nope.pem")
    with pytest.raises(ImproperlyConfigured):
        apply_tls(_dbs(), "verify_full")


def _pg():
    from django.db import connection

    return connection.vendor == "postgresql"


pg = pytest.mark.skipif(not _pg(), reason="the probe opens a real PostgreSQL connection")


@pg
@pytest.mark.django_db
def test_probe_reports_and_never_raises():
    ok = probe("default", sslmode="prefer")
    assert ok.ok, ok.detail
    assert ok.line().startswith("DB_TLS_PROBE alias=default ok=true")
    # verify-full against a test server without an RDS-signed certificate: ok=false, no raise.
    bad = probe("default", sslmode="verify-full")
    if bad.ok:
        pytest.skip("this test database serves a certificate the RDS CA signs")
    assert "ok=false" in bad.line()


@pytest.mark.django_db
def test_command_probes_postgres_only_and_no_fail_never_exits(capsys):
    call_command("db_tls_check", "--no-fail")
    out = capsys.readouterr().out
    if _pg():
        assert "DB_TLS_PROBE alias=default" in out
    else:
        assert out == ""  # sqlite: nothing to verify, and no exit


@pytest.mark.parametrize(
    "url, token, expected",
    [
        ("redis://h:6379/1", "", "redis://h:6379/1"),
        ("rediss://h:6379/1", "t0k", "rediss://:t0k@h:6379/1"),
        ("rediss://h/1", "a/b+c", "rediss://:a%2Fb%2Bc@h/1"),
        ("rediss://:already@h:6379/1", "t0k", "rediss://:already@h:6379/1"),
        ("", "t0k", ""),
    ],
)
def test_redis_with_auth(url, token, expected):
    assert with_auth(url, token) == expected


def test_rediss_clients_verify_the_certificate():
    # No network: build the clients the settings would and read their connection class.
    import redis
    import redis.asyncio

    from config.channel_layers import channel_layers

    url = "rediss://:t0k@example.invalid:6379/1"
    pool = redis.ConnectionPool.from_url(url)
    assert pool.connection_class is redis.connection.SSLConnection
    apool = redis.asyncio.from_url(url).connection_pool
    assert apool.connection_class is redis.asyncio.connection.SSLConnection
    assert apool.connection_kwargs.get("ssl_cert_reqs", "required") == "required"
    host = channel_layers(url)["default"]["CONFIG"]["hosts"][0]
    assert host["address"] == url
