#!/usr/bin/env python3
"""Exercise the live distributed mTLS paths with positive and negative certs.

This complements validate.py (trusted/missing client certificate) with:
- a client certificate signed by an untrusted CA;
- an expired client certificate;
- a client that trusts the wrong CA for the server certificate;
- a rotated client certificate signed by the lab CA;
- server SAN checks through OpenSSL.

The probes are read-only (SELECT 1 / PING) and do not change the cluster.
Raw outputs and certificate fingerprints are written to docs/evidence; key
material and passwords are never written. Server trust-store removal is not
performed by this drill and is explicitly recorded as not performed.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import redis
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DIST = Path(__file__).resolve().parent
ROOT = DIST.parents[2]
sys.path.insert(0, str(DIST))
from deploy import NODES, load_secrets, ssh  # noqa: E402

CERTS = DIST / ".generated" / "certs"
CA = CERTS / "ca.crt"
CA_KEY = CERTS / "ca.key"
GATEWAY_CERT = CERTS / "gateway.crt"
GATEWAY_KEY = CERTS / "gateway.key"
EVIDENCE = ROOT / "docs" / "evidence"
SECRETS = load_secrets()
PRIMARY = NODES["shg-node-c"]
REDIS_MASTER = NODES["shg-node-c"]
GATEWAY = NODES["shg-node-a"]


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )


def _write_cert(path: Path, cert: x509.Certificate) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _client_cert(
    *,
    subject: str,
    issuer: x509.Certificate,
    issuer_key: rsa.RSAPrivateKey,
    key: rsa.RSAPrivateKey,
    not_before: dt.datetime,
    not_after: dt.datetime,
) -> x509.Certificate:
    return (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .sign(issuer_key, hashes.SHA256())
    )


def _rogue_ca(out: Path) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    key = _new_key()
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("SHG untrusted test CA"))
        .issuer_name(_name("SHG untrusted test CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    _write_key(out / "rogue-ca.key", key)
    _write_cert(out / "rogue-ca.crt", cert)
    return cert, key


def _load_ca() -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    cert = x509.load_pem_x509_certificate(CA.read_bytes())
    key = serialization.load_pem_private_key(CA_KEY.read_bytes(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TypeError("lab CA key is not RSA")
    return cert, key


def _fingerprint(path: Path) -> str:
    cert = x509.load_pem_x509_certificate(path.read_bytes())
    return cert.fingerprint(hashes.SHA256()).hex()


def _short_error(exc: BaseException, limit: int = 700) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[-limit:]


async def _pg_probe(ca: Path, cert: Path | None, key: Path | None) -> dict[str, Any]:
    started = time.monotonic()
    context = ssl.create_default_context(cafile=str(ca))
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    if cert is not None and key is not None:
        context.load_cert_chain(str(cert), str(key))
    conn = None
    try:
        conn = await asyncio.wait_for(
            asyncpg.connect(
                host=PRIMARY,
                port=5432,
                user="gateway",
                password=SECRETS["gateway_db"],
                database="gateway",
                ssl=context,
            ),
            timeout=10,
        )
        value = await conn.fetchval("SELECT 1")
        return {
            "connected": value == 1,
            "value": value,
            "seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - the error class is evidence
        return {
            "connected": False,
            "error": _short_error(exc),
            "seconds": round(time.monotonic() - started, 3),
        }
    finally:
        if conn is not None:
            await conn.close()


def _redis_probe(ca: Path, cert: Path | None, key: Path | None) -> dict[str, Any]:
    started = time.monotonic()
    kwargs: dict[str, Any] = {
        "host": REDIS_MASTER,
        "port": 6379,
        "password": SECRETS["redis"],
        "ssl": True,
        "ssl_ca_certs": str(ca),
        "ssl_cert_reqs": "required",
        "ssl_check_hostname": True,
        "socket_timeout": 8,
        "socket_connect_timeout": 8,
        "retry_on_timeout": False,
    }
    if cert is not None and key is not None:
        kwargs["ssl_certfile"] = str(cert)
        kwargs["ssl_keyfile"] = str(key)
    client = redis.Redis(**kwargs)
    try:
        return {
            "connected": bool(client.ping()),
            "seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - the error class is evidence
        return {
            "connected": False,
            "error": _short_error(exc),
            "seconds": round(time.monotonic() - started, 3),
        }
    finally:
        client.close()


def _gateway_probe(ca: Path, cert: Path | None, key: Path | None) -> dict[str, Any]:
    started = time.monotonic()
    cert_arg = (str(cert), str(key)) if cert is not None and key is not None else None
    try:
        with httpx.Client(
            verify=str(ca), cert=cert_arg, timeout=8, follow_redirects=False
        ) as client:
            response = client.get(f"https://{GATEWAY}:8000/readyz")
        return {
            "accepted": response.status_code == 200,
            "status": response.status_code,
            "seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - the error class is evidence
        return {
            "accepted": False,
            "error": _short_error(exc),
            "seconds": round(time.monotonic() - started, 3),
        }


def _openssl(args: list[str]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        result = subprocess.run(
            ["openssl", "s_client", *args],
            input="",
            text=True,
            capture_output=True,
            timeout=20,
        )
        output = (result.stdout + result.stderr)[-2500:]
        return {
            "exit_code": result.returncode,
            "seconds": round(time.monotonic() - started, 3),
            "output": output,
        }
    except Exception as exc:  # noqa: BLE001 - the error class is evidence
        return {
            "error": _short_error(exc),
            "seconds": round(time.monotonic() - started, 3),
        }


def _pg_server_tls_log() -> str:
    result = ssh(
        "shg-node-c",
        "docker logs --tail 1000 patroni-c 2>&1 | "
        "grep -i -E 'certificate|ssl|reject|expired|unknown ca' | tail -n 40",
        check=False,
        timeout=30,
    )
    return (result.stdout + result.stderr)[-5000:]


def _san_probes() -> dict[str, Any]:
    common = [
        "-CAfile",
        str(CA),
        "-cert",
        str(GATEWAY_CERT),
        "-key",
        str(GATEWAY_KEY),
        "-verify_return_error",
        "-brief",
    ]
    pg_ok = _openssl(
        [
            "-starttls",
            "postgres",
            "-connect",
            f"{PRIMARY}:5432",
            "-verify_ip",
            PRIMARY,
            *common,
        ]
    )
    pg_bad = _openssl(
        [
            "-starttls",
            "postgres",
            "-connect",
            f"{PRIMARY}:5432",
            "-verify_hostname",
            "wrong.example",
            *common,
        ]
    )
    redis_ok = _openssl(
        [
            "-connect",
            f"{REDIS_MASTER}:6379",
            "-verify_ip",
            REDIS_MASTER,
            *common,
        ]
    )
    redis_bad = _openssl(
        [
            "-connect",
            f"{REDIS_MASTER}:6379",
            "-verify_hostname",
            "wrong.example",
            *common,
        ]
    )
    gateway_ok = _openssl(
        ["-connect", f"{GATEWAY}:8000", "-verify_ip", GATEWAY, *common]
    )
    gateway_bad = _openssl(
        [
            "-connect",
            f"{GATEWAY}:8000",
            "-verify_hostname",
            "wrong.example",
            *common,
        ]
    )
    return {
        "postgres_san_ok": {
            "passed": "Verification: OK" in pg_ok.get("output", ""),
            **pg_ok,
        },
        "postgres_san_mismatch": {
            "rejected": "hostname mismatch" in pg_bad.get("output", "")
            or "IP address mismatch" in pg_bad.get("output", ""),
            **pg_bad,
        },
        "redis_san_ok": {
            "passed": "Verification: OK" in redis_ok.get("output", ""),
            **redis_ok,
        },
        "redis_san_mismatch": {
            "rejected": "hostname mismatch" in redis_bad.get("output", "")
            or "IP address mismatch" in redis_bad.get("output", ""),
            **redis_bad,
        },
        "gateway_san_ok": {
            "passed": "Verification: OK" in gateway_ok.get("output", ""),
            **gateway_ok,
        },
        "gateway_san_mismatch": {
            "rejected": "hostname mismatch" in gateway_bad.get("output", "")
            or "IP address mismatch" in gateway_bad.get("output", ""),
            **gateway_bad,
        },
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default=str(
            EVIDENCE / f"mtls-matrix-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}.json"
        ),
    )
    args = parser.parse_args()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    material = (
        DIST / ".generated" / f"mtls-matrix-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}"
    )
    material.mkdir(parents=True, exist_ok=True)

    ca_cert, ca_key = _load_ca()
    rogue_ca, rogue_key = _rogue_ca(material)

    rogue_key_client = _new_key()
    rogue_cert = _client_cert(
        subject="untrusted-client",
        issuer=rogue_ca,
        issuer_key=rogue_key,
        key=rogue_key_client,
        not_before=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5),
        not_after=dt.datetime.now(dt.UTC) + dt.timedelta(days=7),
    )
    _write_key(material / "untrusted-client.key", rogue_key_client)
    _write_cert(material / "untrusted-client.crt", rogue_cert)

    expired_key = _new_key()
    expired_cert = _client_cert(
        subject="expired-client",
        issuer=ca_cert,
        issuer_key=ca_key,
        key=expired_key,
        not_before=dt.datetime.now(dt.UTC) - dt.timedelta(days=3),
        not_after=dt.datetime.now(dt.UTC) - dt.timedelta(days=1),
    )
    _write_key(material / "expired-client.key", expired_key)
    _write_cert(material / "expired-client.crt", expired_cert)

    rotated_key = _new_key()
    rotated_cert = _client_cert(
        subject="rotated-gateway",
        issuer=ca_cert,
        issuer_key=ca_key,
        key=rotated_key,
        not_before=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5),
        not_after=dt.datetime.now(dt.UTC) + dt.timedelta(days=7),
    )
    _write_key(material / "rotated-client.key", rotated_key)
    _write_cert(material / "rotated-client.crt", rotated_cert)

    trusted = {"ca": CA, "cert": GATEWAY_CERT, "key": GATEWAY_KEY}
    missing = {"ca": CA, "cert": None, "key": None}
    untrusted = {
        "ca": CA,
        "cert": material / "untrusted-client.crt",
        "key": material / "untrusted-client.key",
    }
    expired = {
        "ca": CA,
        "cert": material / "expired-client.crt",
        "key": material / "expired-client.key",
    }
    wrong_ca = {
        "ca": material / "rogue-ca.crt",
        "cert": GATEWAY_CERT,
        "key": GATEWAY_KEY,
    }
    rotated = {
        "ca": CA,
        "cert": material / "rotated-client.crt",
        "key": material / "rotated-client.key",
    }

    evidence: dict[str, Any] = {
        "started_at": dt.datetime.now(dt.UTC).isoformat(),
        "method": "live distributed PostgreSQL 16 and Redis 7, direct node IPs; read-only probes",
        "primary": PRIMARY,
        "redis_master": REDIS_MASTER,
        "results": {},
        "certificate_fingerprints": {
            "ca": _fingerprint(CA),
            "server": _fingerprint(CERTS / "server.crt"),
            "trusted_gateway": _fingerprint(GATEWAY_CERT),
            "rotated_gateway": _fingerprint(material / "rotated-client.crt"),
            "expired_gateway": _fingerprint(material / "expired-client.crt"),
            "untrusted_ca": _fingerprint(material / "rogue-ca.crt"),
        },
        "trust_store_change": "not performed; live PG/Redis CA replacement was out of scope for this read-only drill",
        "secrets_written": False,
    }

    for name, spec in (
        ("trusted", trusted),
        ("missing", missing),
        ("untrusted_ca", untrusted),
        ("expired", expired),
        ("wrong_ca_client_trust", wrong_ca),
        ("rotated", rotated),
    ):
        evidence["results"][name] = {
            "postgres": await _pg_probe(spec["ca"], spec["cert"], spec["key"]),
            "redis": _redis_probe(spec["ca"], spec["cert"], spec["key"]),
            "gateway": _gateway_probe(spec["ca"], spec["cert"], spec["key"]),
        }

    evidence["results"]["san"] = _san_probes()
    evidence["postgres_server_tls_log"] = _pg_server_tls_log()
    evidence["finished_at"] = dt.datetime.now(dt.UTC).isoformat()

    r = evidence["results"]
    checks = {
        "trusted_pg": r["trusted"]["postgres"].get("connected") is True,
        "trusted_redis": r["trusted"]["redis"].get("connected") is True,
        "missing_pg_rejected": r["missing"]["postgres"].get("connected") is False,
        "missing_redis_rejected": r["missing"]["redis"].get("connected") is False,
        "untrusted_pg_rejected": r["untrusted_ca"]["postgres"].get("connected")
        is False,
        "untrusted_redis_rejected": r["untrusted_ca"]["redis"].get("connected")
        is False,
        "expired_pg_rejected": r["expired"]["postgres"].get("connected") is False,
        "expired_redis_rejected": r["expired"]["redis"].get("connected") is False,
        "wrong_ca_pg_rejected": r["wrong_ca_client_trust"]["postgres"].get("connected")
        is False,
        "wrong_ca_redis_rejected": r["wrong_ca_client_trust"]["redis"].get("connected")
        is False,
        "rotated_pg_accepted": r["rotated"]["postgres"].get("connected") is True,
        "rotated_redis_accepted": r["rotated"]["redis"].get("connected") is True,
        "trusted_gateway": r["trusted"]["gateway"].get("accepted") is True,
        "missing_gateway_rejected": r["missing"]["gateway"].get("accepted") is False,
        "untrusted_gateway_rejected": r["untrusted_ca"]["gateway"].get("accepted")
        is False,
        "expired_gateway_rejected": r["expired"]["gateway"].get("accepted") is False,
        "wrong_ca_gateway_rejected": r["wrong_ca_client_trust"]["gateway"].get(
            "accepted"
        )
        is False,
        "rotated_gateway_accepted": r["rotated"]["gateway"].get("accepted") is True,
        "pg_san_ok": r["san"]["postgres_san_ok"].get("passed") is True,
        "pg_san_mismatch_rejected": r["san"]["postgres_san_mismatch"].get("rejected")
        is True,
        "redis_san_ok": r["san"]["redis_san_ok"].get("passed") is True,
        "redis_san_mismatch_rejected": r["san"]["redis_san_mismatch"].get("rejected")
        is True,
        "gateway_san_ok": r["san"]["gateway_san_ok"].get("passed") is True,
        "gateway_san_mismatch_rejected": r["san"]["gateway_san_mismatch"].get(
            "rejected"
        )
        is True,
    }
    evidence["checks"] = checks
    evidence["passed"] = all(checks.values())

    serialized = json.dumps(evidence, indent=2, sort_keys=True) + "\n"
    for key_name in ("gateway_db", "redis", "api_key", "admin_key"):
        if SECRETS[key_name] in serialized:
            raise RuntimeError(f"secret material leaked into evidence: {key_name}")
    out.write_text(serialized, encoding="utf-8")
    print(
        json.dumps(
            {"evidence": str(out), "passed": evidence["passed"], "checks": checks},
            indent=2,
        )
    )
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
