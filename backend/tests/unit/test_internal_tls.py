"""Internal mTLS configuration and file-loading tests."""

from __future__ import annotations

import datetime as dt
import ssl
from types import SimpleNamespace

import pytest
from app import db
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def _certificate(directory, name: str, *, ca: bool) -> tuple:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    cert = builder.sign(key, hashes.SHA256())
    cert_path = directory / f"{name}.crt"
    key_path = directory / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def test_database_ssl_context_is_none_without_bundle(monkeypatch) -> None:
    monkeypatch.setattr(
        db,
        "get_settings",
        lambda: SimpleNamespace(
            database_ssl_ca_cert="",
            database_ssl_client_cert="",
            database_ssl_client_key="",
        ),
    )
    assert db._database_ssl_context() is None


def test_database_ssl_context_requires_existing_files(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        db,
        "get_settings",
        lambda: SimpleNamespace(
            database_ssl_ca_cert=str(tmp_path / "missing-ca.crt"),
            database_ssl_client_cert=str(tmp_path / "missing-client.crt"),
            database_ssl_client_key=str(tmp_path / "missing-client.key"),
        ),
    )
    with pytest.raises(RuntimeError, match="mTLS file not found"):
        db._database_ssl_context()


def test_database_ssl_context_enforces_verification(monkeypatch, tmp_path) -> None:
    ca_cert, _ = _certificate(tmp_path, "ca", ca=True)
    client_cert, client_key = _certificate(tmp_path, "client", ca=False)
    monkeypatch.setattr(
        db,
        "get_settings",
        lambda: SimpleNamespace(
            database_ssl_ca_cert=str(ca_cert),
            database_ssl_client_cert=str(client_cert),
            database_ssl_client_key=str(client_key),
        ),
    )
    context = db._database_ssl_context()
    assert context is not None
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
