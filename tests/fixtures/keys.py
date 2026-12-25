"""Key pairs for tests."""
from __future__ import annotations

import functools

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from apps.connections import server_key


def _public_pem(priv) -> str:
    return priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def ed25519_pem_pair() -> tuple[str, str]:
    """A fresh Ed25519 key as `(private PEM, public PEM)`."""
    priv = ed25519.Ed25519PrivateKey.generate()
    pem = priv.private_bytes(encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
                             encryption_algorithm=serialization.NoEncryption()).decode()
    return pem, _public_pem(priv)


def ed25519_public_pem() -> str:
    return _public_pem(ed25519.Ed25519PrivateKey.generate())


def p256_from_hex(scalar: str) -> ec.EllipticCurvePrivateKey:
    """The P-256 private key a test vector writes as its scalar in hex."""
    return ec.derive_private_key(int(scalar, 16), ec.SECP256R1())


@functools.cache
def _the_server_key():
    return ec.generate_private_key(ec.SECP256R1())


def software_server_key():
    """Fixture body: canopy-web's connection key is a software key while the test runs. One key for the
    process: a world a file's tests share (`@built_once`) holds what was sealed to it."""
    key = _the_server_key()
    server_key.use_software_key_for_tests(key)
    yield key
    server_key.use_software_key_for_tests(None)
