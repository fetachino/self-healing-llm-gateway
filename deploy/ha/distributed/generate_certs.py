#!/usr/bin/env python3
"""Generate short-lived test mTLS material for the distributed HA lab.

The CA and keys are written under the caller's ignored output directory. They
are test credentials, not a secret-manager replacement: production deployments
must inject certificates from their own PKI/secret store.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _key() -> rsa.RSAPrivateKey:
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
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _signed(
    *,
    subject: str,
    key: rsa.RSAPrivateKey,
    ca_cert: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    san: list[x509.GeneralName] | None = None,
    client: bool = False,
) -> x509.Certificate:
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.CLIENT_AUTH]
                if client
                else [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]
            ),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
    )
    if san:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(san), critical=False
        )
    return builder.sign(ca_key, hashes.SHA256())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="deploy/ha/distributed/.generated/certs")
    parser.add_argument(
        "--ip",
        action="append",
        default=[],
        help="Additional IP SAN; repeat for every node address",
    )
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    ca_key = _key()
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(_name("SHG distributed test CA"))
        .issuer_name(_name("SHG distributed test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5))
        .not_valid_after(dt.datetime.now(dt.UTC) + dt.timedelta(days=30))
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
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_key(out / "ca.key", ca_key)
    (out / "ca.crt").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    ips = ["127.0.0.1", *args.ip]
    dns = [
        "localhost",
        "haproxy",
        "patroni-a",
        "patroni-b",
        "redis-master",
        "redis-replica",
        "sentinel-1",
        "sentinel-2",
        "sentinel-3",
    ]
    san: list[x509.GeneralName] = [x509.DNSName(name) for name in dns]
    for value in ips:
        san.append(x509.IPAddress(ipaddress.ip_address(value)))

    server_key = _key()
    server_cert = _signed(
        subject="shg-server", key=server_key, ca_cert=ca_cert, ca_key=ca_key, san=san
    )
    _write_key(out / "server.key", server_key)
    (out / "server.crt").write_bytes(
        server_cert.public_bytes(serialization.Encoding.PEM)
    )

    for subject in ("gateway", "replicator"):
        key = _key()
        cert = _signed(
            subject=subject, key=key, ca_cert=ca_cert, ca_key=ca_key, client=True
        )
        _write_key(out / f"{subject}.key", key)
        (out / f"{subject}.crt").write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
        )

    # etcd gets a separate CA and identity so coordination-plane compromise or
    # rotation does not also require replacing PostgreSQL/Redis/gateway trust.
    etcd_ca_key = _key()
    etcd_ca_cert = (
        x509.CertificateBuilder()
        .subject_name(_name("SHG etcd test CA"))
        .issuer_name(_name("SHG etcd test CA"))
        .public_key(etcd_ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5))
        .not_valid_after(dt.datetime.now(dt.UTC) + dt.timedelta(days=30))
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
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(etcd_ca_key.public_key()),
            critical=False,
        )
        .sign(etcd_ca_key, hashes.SHA256())
    )
    _write_key(out / "etcd-ca.key", etcd_ca_key)
    (out / "etcd-ca.crt").write_bytes(
        etcd_ca_cert.public_bytes(serialization.Encoding.PEM)
    )

    etcd_dns = ["etcd", "etcd-a", "etcd-b", "etcd-c", "localhost"]
    etcd_san: list[x509.GeneralName] = [x509.DNSName(name) for name in etcd_dns]
    for value in ips:
        etcd_san.append(x509.IPAddress(ipaddress.ip_address(value)))
    etcd_server_key = _key()
    etcd_server_cert = _signed(
        subject="shg-etcd-server",
        key=etcd_server_key,
        ca_cert=etcd_ca_cert,
        ca_key=etcd_ca_key,
        san=etcd_san,
    )
    _write_key(out / "etcd-server.key", etcd_server_key)
    (out / "etcd-server.crt").write_bytes(
        etcd_server_cert.public_bytes(serialization.Encoding.PEM)
    )

    etcd_client_key = _key()
    etcd_client_cert = _signed(
        subject="etcd-client",
        key=etcd_client_key,
        ca_cert=etcd_ca_cert,
        ca_key=etcd_ca_key,
        client=True,
    )
    _write_key(out / "etcd-client.key", etcd_client_key)
    (out / "etcd-client.crt").write_bytes(
        etcd_client_cert.public_bytes(serialization.Encoding.PEM)
    )

    manifest = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "not_after": server_cert.not_valid_after_utc.isoformat(),
        "san_dns": dns,
        "san_ip": ips,
        "server_serial": format(server_cert.serial_number, "x"),
        "ca_sha256": ca_cert.fingerprint(hashes.SHA256()).hex(),
        "etcd_ca_sha256": etcd_ca_cert.fingerprint(hashes.SHA256()).hex(),
        "etcd_server_serial": format(etcd_server_cert.serial_number, "x"),
        "etcd_san_dns": etcd_dns,
        "etcd_san_ip": ips,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
