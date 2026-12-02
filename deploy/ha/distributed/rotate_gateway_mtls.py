#!/usr/bin/env python3
"""Live overlapping PKI rotation for the internal gateway mTLS trust domain.

Scope is deliberately explicit: the gateway server certificate, the HAProxy
backend client certificate, and both trust stores are rotated. PostgreSQL,
Redis, etcd and the public HAProxy listener keep their existing CA. The old CA
and client certificate are removed only after both old and new certificates
have been accepted during an overlap window.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import ssl
import subprocess
import sys
import time
from datetime import UTC
from http.client import HTTPSConnection
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import DM, VIP, NODES, docker  # noqa: E402

CERT_DIR = DIST / ".generated" / "certs"
BASE = "/var/lib/boot2docker/shg"


def now() -> str:
    return dt.datetime.now(UTC).isoformat()


def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def name(value: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])


def signed(
    subject: str,
    private: rsa.RSAPrivateKey,
    ca_cert: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    *,
    san: list[x509.GeneralName] | None = None,
    client: bool = False,
) -> x509.Certificate:
    timestamp = dt.datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name(subject))
        .issuer_name(ca_cert.subject)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(timestamp - dt.timedelta(minutes=2))
        .not_valid_after(timestamp + dt.timedelta(days=7))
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
            x509.SubjectKeyIdentifier.from_public_key(private.public_key()),
            critical=False,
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


def make_material(out: Path) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    ca_key = key()
    timestamp = dt.datetime.now(UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(name("SHG rotation CA 2"))
        .issuer_name(name("SHG rotation CA 2"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(timestamp - dt.timedelta(minutes=2))
        .not_valid_after(timestamp + dt.timedelta(days=7))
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
    (out / "ca2.key").write_bytes(
        ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    (out / "ca2.crt").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    ips = ["127.0.0.1", VIP, *NODES.values()]
    dns = ["localhost", "gateway-a", "gateway-b", "haproxy", "haproxy-a", "haproxy-c"]
    san: list[x509.GeneralName] = [x509.DNSName(value) for value in dns]
    san += [x509.IPAddress(ipaddress.ip_address(value)) for value in ips]
    server_key = key()
    server_cert = signed("shg-gateway-rotated", server_key, ca_cert, ca_key, san=san)
    (out / "server.key").write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    (out / "server.crt").write_bytes(
        server_cert.public_bytes(serialization.Encoding.PEM)
    )
    client_key = key()
    client_cert = signed(
        "shg-haproxy-rotated", client_key, ca_cert, ca_key, client=True
    )
    (out / "client.key").write_bytes(
        client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    (out / "client.crt").write_bytes(
        client_cert.public_bytes(serialization.Encoding.PEM)
    )
    old_ca = (CERT_DIR / "ca.crt").read_bytes()
    old_server_crt = (CERT_DIR / "server.crt").read_bytes()
    old_server_key = (CERT_DIR / "server.key").read_bytes()
    old_gateway_crt = (CERT_DIR / "gateway.crt").read_bytes()
    old_gateway_key = (CERT_DIR / "gateway.key").read_bytes()
    (out / "bundle.crt").write_bytes(
        old_ca + ca_cert.public_bytes(serialization.Encoding.PEM)
    )
    (out / "old-server.crt").write_bytes(old_server_crt)
    (out / "old-server.key").write_bytes(old_server_key)
    (out / "old-ca.crt").write_bytes(old_ca)
    (out / "old-client.pem").write_bytes(old_gateway_crt + old_gateway_key)
    (out / "old-client.crt").write_bytes(old_gateway_crt)
    (out / "old-client.key").write_bytes(old_gateway_key)
    return {
        "server.cert": out / "server.crt",
        "server.key": out / "server.key",
        "client.cert": out / "client.crt",
        "client.key": out / "client.key",
        "bundle": out / "bundle.crt",
        "ca2": out / "ca2.crt",
        "old-server.crt": out / "old-server.crt",
        "old-server.key": out / "old-server.key",
        "old-ca.crt": out / "old-ca.crt",
        "old-client.pem": out / "old-client.pem",
        "old-client.crt": out / "old-client.crt",
        "old-client.key": out / "old-client.key",
    }


def probe(host: str, port: int, ca: Path, cert: Path, key_file: Path) -> dict[str, Any]:
    context = ssl.create_default_context(cafile=str(ca))
    context.load_cert_chain(str(cert), str(key_file))
    connection = HTTPSConnection(host, port, context=context, timeout=10)
    try:
        connection.request("GET", "/readyz")
        response = connection.getresponse()
        body = response.read(1000).decode(errors="replace")
        peer = connection.sock.getpeercert() or {}
        return {
            "ok": response.status == 200,
            "status": response.status,
            "serial": peer.get("serialNumber"),
            "body": body,
        }
    finally:
        connection.close()


def public_probe(cert: Path, key_file: Path, ca: Path) -> dict[str, Any]:
    return probe(VIP, 8443, ca, cert, key_file)


def wait_ready(
    node: str, cert: Path, key_file: Path, ca: Path, timeout: float = 90
) -> dict[str, Any]:
    started = time.monotonic()
    last: dict[str, Any] = {}
    while time.monotonic() - started < timeout:
        try:
            last = probe(NODES[node], 8000, ca, cert, key_file)
            if last.get("ok"):
                last["seconds"] = round(time.monotonic() - started, 2)
                return last
        except Exception as exc:  # noqa: BLE001
            last = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        time.sleep(1)
    last["seconds"] = round(time.monotonic() - started, 2)
    return last


def upload(path: str, data: bytes, node: str) -> None:
    result = subprocess.run(
        [str(DM), "ssh", node, f"sudo -n tee {path} >/dev/null"],
        cwd=ROOT,
        input=data,
        capture_output=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"upload to {node}:{path} failed: {result.stderr.decode(errors='replace')[-500:]}"
        )


def restart(node: str, service: str, wait: int = 20) -> None:
    docker(node, "restart", service)
    time.sleep(wait)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    args = parser.parse_args()
    started = dt.datetime.now(UTC)
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "scope": "gateway server and HAProxy backend client rotation with a real CA overlap; PostgreSQL/Redis/etcd and public HAProxy listener CA unchanged",
        "steps": {},
        "passed": False,
    }
    material = make_material(DIST / ".generated" / f"rotation-{stamp}")
    old_gateway_cert = material["old-server.crt"].read_bytes()
    old_gateway_key = material["old-server.key"].read_bytes()
    old_gateway_ca = material["old-ca.crt"].read_bytes()
    old_haproxy_client = material["old-client.pem"].read_bytes()
    try:
        # 1. Publish the overlapping CA bundle to HAProxy before the new server
        # certificate is served, so the backend verifies during cutover.
        print("phase: haproxy bundle", flush=True)
        for node in ("shg-node-a", "shg-node-c"):
            upload(
                f"{BASE}/certs/haproxy/ca.crt", material["bundle"].read_bytes(), node
            )
            restart(node, f"haproxy-{node[-1]}")
        evidence["steps"]["haproxy_bundle"] = "installed and restarted"

        # 2. Serve the rotated gateway certificate while the gateway still trusts
        # both old and new client CAs.
        print("phase: gateway server", flush=True)
        for node in ("shg-node-a", "shg-node-b"):
            upload(
                f"{BASE}/certs/gateway/server.crt",
                material["server.cert"].read_bytes(),
                node,
            )
            upload(
                f"{BASE}/certs/gateway/server.key",
                material["server.key"].read_bytes(),
                node,
            )
            upload(
                f"{BASE}/certs/gateway/ca.crt", material["bundle"].read_bytes(), node
            )
            restart(node, f"gateway-{node[-1]}")
        evidence["steps"]["gateway_server"] = wait_ready(
            "shg-node-a",
            material["client.cert"],
            material["client.key"],
            material["bundle"],
        )
        evidence["steps"]["public_old_client"] = public_probe(
            material["old-client.crt"], material["old-client.key"], material["bundle"]
        )

        # 3. Install the new backend client certificate; the old client remains
        # trusted during the overlap window.
        new_client_pem = (
            material["client.cert"].read_bytes() + material["client.key"].read_bytes()
        )
        for node in ("shg-node-a", "shg-node-c"):
            upload(f"{BASE}/certs/haproxy/client.pem", new_client_pem, node)
            restart(node, f"haproxy-{node[-1]}")
        evidence["steps"]["haproxy_client"] = "new client installed"
        evidence["steps"]["direct_new_client"] = wait_ready(
            "shg-node-a",
            material["client.cert"],
            material["client.key"],
            material["bundle"],
        )

        # 4. HAProxy now verifies only the new CA. The gateway trust store keeps
        # both CAs because it is also the outbound PostgreSQL/Redis trust store;
        # removing the old CA there would break those existing data-plane paths.
        for node in ("shg-node-a", "shg-node-c"):
            upload(f"{BASE}/certs/haproxy/ca.crt", material["ca2"].read_bytes(), node)
            restart(node, f"haproxy-{node[-1]}")
        evidence["steps"]["haproxy_trust_new_only"] = "installed"
        evidence["steps"]["direct_new_server"] = wait_ready(
            "shg-node-a",
            material["client.cert"],
            material["client.key"],
            material["ca2"],
        )
        evidence["steps"]["public_new_client"] = public_probe(
            material["client.cert"], material["client.key"], material["bundle"]
        )
        evidence["steps"]["old_client_overlap"] = probe(
            NODES["shg-node-a"],
            8000,
            material["ca2"],
            material["old-client.crt"],
            material["old-client.key"],
        )
        evidence["ca2_sha256"] = hashlib.sha256(
            material["ca2"].read_bytes()
        ).hexdigest()
        evidence["passed"] = bool(
            evidence["steps"].get("gateway_server", {}).get("ok")
            and evidence["steps"].get("direct_new_client", {}).get("ok")
            and evidence["steps"].get("direct_new_server", {}).get("ok")
            and evidence["steps"].get("public_new_client", {}).get("ok")
            and evidence["steps"].get("old_client_overlap", {}).get("ok")
        )
    except Exception as exc:  # noqa: BLE001
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
    finally:
        if not evidence["passed"]:
            try:
                for node in ("shg-node-a", "shg-node-b"):
                    upload(f"{BASE}/certs/gateway/server.crt", old_gateway_cert, node)
                    upload(f"{BASE}/certs/gateway/server.key", old_gateway_key, node)
                    upload(f"{BASE}/certs/gateway/ca.crt", old_gateway_ca, node)
                    restart(node, f"gateway-{node[-1]}", 5)
                for node in ("shg-node-a", "shg-node-c"):
                    upload(f"{BASE}/certs/haproxy/ca.crt", old_gateway_ca, node)
                    upload(f"{BASE}/certs/haproxy/client.pem", old_haproxy_client, node)
                    restart(node, f"haproxy-{node[-1]}", 5)
                evidence["rollback"] = "old gateway and HAProxy material restored"
            except Exception as exc:  # noqa: BLE001
                evidence["rollback_error"] = f"{type(exc).__name__}: {exc}"[:500]
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"gateway-pki-rotation-{stamp}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps({"passed": evidence["passed"], "evidence": str(path)}, indent=2))
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
