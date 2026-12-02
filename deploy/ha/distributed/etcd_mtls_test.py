#!/usr/bin/env python3
"""Negative and positive TLS checks for the etcd client/peer listeners.

The etcd CA is separate from the PostgreSQL/Redis/gateway CA. These checks are
run against the live cluster: a valid client must authenticate, while a client
with no certificate, an untrusted certificate, or a certificate whose server
SAN does not cover the requested IP must fail. Peer port checks confirm that
the peer listener also requires a client certificate.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import DM, NODES, docker  # noqa: E402


def now() -> str:
    return datetime.now(UTC).isoformat()


def etcdctl(node: str, *args: str) -> dict[str, Any]:
    command = [
        "etcdctl",
        f"--endpoints=https://{NODES[node]}:2379",
        "--cacert=/certs/ca.crt",
    ]
    command.extend(args)
    result = docker(node, "exec", f"etcd-{node[-1]}", *command, check=False)
    return {
        "returncode": result.returncode,
        "stdout": result.stdout.strip()[:1000],
        "stderr": result.stderr.strip()[:1000],
    }


def ssh_result(node: str, command: str) -> dict[str, Any]:
    result = subprocess.run(
        [str(DM), "ssh", node, command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return {
        "returncode": result.returncode,
        "stdout": result.stdout.strip()[-3000:],
        "stderr": result.stderr.strip()[-1000:],
    }


def upload(node: str, path: str, data: bytes) -> None:
    result = subprocess.run(
        [str(DM), "ssh", node, f"cat > {path}"],
        input=data,
        cwd=ROOT,
        capture_output=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace"))


def rogue_client(out: Path) -> tuple[Path, Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rogue test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=5))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rogue etcd client")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=5))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    (out / "ca.crt").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    (out / "client.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (out / "client.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return out / "ca.crt", out / "client.crt", out / "client.key"


def openssl_check(
    host: str,
    port: int,
    ca: Path,
    *extra: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    command = [
        "openssl",
        "s_client",
        "-connect",
        f"{host}:{port}",
        "-CAfile",
        str(ca),
        "-verify_return_error",
        *extra,
    ]
    result = subprocess.run(command, input=b"", capture_output=True, timeout=timeout)
    return {
        "returncode": result.returncode,
        "stdout": result.stdout.decode(errors="replace")[-1200:],
        "stderr": result.stderr.decode(errors="replace")[-1200:],
    }


def peer_trust_probe(node: str, rogue_ca: Path) -> dict[str, Any]:
    peer = "shg-node-b" if node != "shg-node-b" else "shg-node-a"
    host_path = "/var/lib/boot2docker/shg/certs/etcd/ca.crt"
    backup = "/tmp/shg-etcd-ca-backup.crt"
    upload(peer, "/tmp/rogue-ca.crt", rogue_ca.read_bytes())
    commands = {
        "backup": f"sudo cp {host_path} {backup}",
        "replace": "sudo cp /tmp/rogue-ca.crt " + host_path,
        "restart": f"docker restart etcd-{peer[-1]}",
        "read_health": (
            "docker exec etcd-a etcdctl --endpoints=https://192.168.99.101:2379,"
            "https://192.168.99.102:2379,https://192.168.99.103:2379 "
            "--cacert=/certs/ca.crt --cert=/certs/client.crt --key=/certs/client.key "
            "endpoint health"
        ),
        "logs": f"docker logs --tail 80 etcd-{peer[-1]} 2>&1",
        "restore": f"sudo cp {backup} {host_path}",
        "restart_restore": f"docker restart etcd-{peer[-1]}",
    }
    result: dict[str, Any] = {"peer": peer, "commands": {}}
    try:
        result["commands"]["backup"] = ssh_result(peer, commands["backup"])
        result["commands"]["replace"] = ssh_result(peer, commands["replace"])
        result["commands"]["restart"] = ssh_result(peer, commands["restart"])
        time.sleep(4)
        result["during"] = ssh_result(node, commands["read_health"])
        result["peer_logs"] = ssh_result(peer, commands["logs"])
    finally:
        result["commands"]["restore"] = ssh_result(peer, commands["restore"])
        result["commands"]["restart_restore"] = ssh_result(
            peer, commands["restart_restore"]
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result["after"] = ssh_result(node, commands["read_health"])
            if "192.168.99.102:2379 is healthy" in result["after"].get("stdout", ""):
                break
            time.sleep(2)
        else:
            result["after"] = ssh_result(node, commands["read_health"])
    during = result["during"].get("stdout", "") + result["during"].get("stderr", "")
    after = result["after"].get("stdout", "")
    logs = result["peer_logs"].get("stdout", "")
    result["rejected"] = (
        "192.168.99.102:2379 is unhealthy" in during
        and "certificate signed by unknown authority" in logs
    )
    result["restored"] = (
        result["after"].get("returncode") == 0
        and "192.168.99.102:2379 is healthy" in after
        and "192.168.99.101:2379 is healthy" in after
        and "192.168.99.103:2379 is healthy" in after
    )
    return result


def finish(evidence: dict[str, Any], out_dir: str, started: datetime) -> int:
    evidence["finished_at"] = now()
    out = ROOT / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"etcd-mtls-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": evidence.get("passed", False), "evidence": str(path)}, indent=2
        )
    )
    return 0 if evidence.get("passed") else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    args = parser.parse_args()
    started = datetime.now(UTC)
    certs = DIST / ".generated" / "certs"
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "ca": "separate etcd test CA",
        "checks": {},
    }
    try:
        node = "shg-node-a"
        evidence["checks"]["valid_client"] = etcdctl(
            node,
            "--cert=/certs/client.crt",
            "--key=/certs/client.key",
            "endpoint",
            "health",
        )
        evidence["checks"]["no_client_certificate"] = etcdctl(
            node, "endpoint", "health"
        )

        temp = Path(tempfile.mkdtemp(prefix="shg-rogue-"))
        ca, cert, key = rogue_client(temp)
        upload(node, "/tmp/rogue-ca.crt", ca.read_bytes())
        upload(node, "/tmp/rogue-client.crt", cert.read_bytes())
        upload(node, "/tmp/rogue-client.key", key.read_bytes())
        for filename in ("rogue-ca.crt", "rogue-client.crt", "rogue-client.key"):
            copy = subprocess.run(
                [
                    str(DM),
                    "ssh",
                    node,
                    f"docker cp /tmp/{filename} etcd-{node[-1]}:/tmp/{filename}",
                ],
                cwd=ROOT,
                capture_output=True,
                timeout=60,
            )
            if copy.returncode != 0:
                raise RuntimeError(copy.stderr.decode(errors="replace"))
        evidence["checks"]["untrusted_client_ca"] = etcdctl(
            node,
            "--cert=/tmp/rogue-client.crt",
            "--key=/tmp/rogue-client.key",
            "endpoint",
            "health",
        )

        # Server SAN validation: a client that pins the real CA but asks for an
        # IP not in the server certificate must reject the handshake.
        evidence["checks"]["server_san_mismatch"] = openssl_check(
            NODES[node],
            2379,
            certs / "etcd-ca.crt",
            "-cert",
            str(certs / "etcd-client.crt"),
            "-key",
            str(certs / "etcd-client.key"),
            "-verify_ip",
            "192.168.99.104",
        )
        evidence["checks"]["server_san_match"] = openssl_check(
            NODES[node],
            2379,
            certs / "etcd-ca.crt",
            "-cert",
            str(certs / "etcd-client.crt"),
            "-key",
            str(certs / "etcd-client.key"),
            "-verify_ip",
            NODES[node],
        )

        # Peer listener: an untrusted client certificate is not enough to prove
        # peer authentication because TLS 1.3 may complete the handshake before
        # the client certificate is rejected. Instead, make one peer distrust its
        # peers and verify that the cluster loses only that peer, then restore it.
        evidence["checks"]["peer_trust_anchor"] = peer_trust_probe(node, ca)

        evidence["passed"] = bool(
            evidence["checks"]["valid_client"]["returncode"] == 0
            and evidence["checks"]["no_client_certificate"]["returncode"] != 0
            and evidence["checks"]["untrusted_client_ca"]["returncode"] != 0
            and evidence["checks"]["server_san_mismatch"]["returncode"] != 0
            and evidence["checks"]["server_san_match"]["returncode"] == 0
            and evidence["checks"]["peer_trust_anchor"].get("rejected")
            and evidence["checks"]["peer_trust_anchor"].get("restored")
        )
    except Exception as exc:  # noqa: BLE001 - preserve failed checks
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-5000:]
    return finish(evidence, args.out, started)


if __name__ == "__main__":
    raise SystemExit(main())
