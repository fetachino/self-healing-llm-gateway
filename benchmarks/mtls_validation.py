#!/usr/bin/env python3
"""Exercise the gateway's PostgreSQL and Redis mTLS path against real servers.

This is a single-host Docker validation of the client wiring, certificates and
server-side client-certificate enforcement. It is not the independent-host A13
drill; that drill uses the same code with the distributed deployment under
deploy/ha/distributed/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
PG_PORT = 55433
REDIS_PORT = 56380
PG_NAME = "shg-mtls-pg"
REDIS_NAME = "shg-mtls-redis"


def run(args: list[str], *, check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=ROOT,
        check=check,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def docker(*args: str, check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return run(["docker", *args], check=check, timeout=timeout)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def wait_port(port: int, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"port {port} did not become reachable")


def wait_pg() -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = docker("exec", PG_NAME, "pg_isready", "-U", "gateway", check=False)
        if result.returncode == 0:
            return
        time.sleep(1)
    logs = docker("logs", "--tail", "80", PG_NAME, check=False)
    raise RuntimeError(f"PostgreSQL did not become ready: {logs.stdout}{logs.stderr}")


def prepare_context(base: Path, certs: Path) -> None:
    pg = base / "pg"
    pg.mkdir()
    shutil.copy2(certs / "server.crt", pg / "server.crt")
    shutil.copy2(certs / "server.key", pg / "server.key")
    shutil.copy2(certs / "ca.crt", pg / "ca.crt")
    (pg / "Dockerfile").write_text(
        "FROM postgres:16-alpine\n"
        "COPY server.crt /certs/server.crt\n"
        "COPY server.key /certs/server.key\n"
        "COPY ca.crt /certs/ca.crt\n"
        "COPY pg_hba.conf /certs/pg_hba.conf\n"
        "RUN chown -R postgres:postgres /certs && chmod 700 /certs && "
        "chmod 600 /certs/server.key && chmod 644 /certs/server.crt /certs/ca.crt\n"
    )
    (pg / "pg_hba.conf").write_text(
        "local all all trust\n"
        "hostssl all all 0.0.0.0/0 scram-sha-256 clientcert=verify-ca\n"
        "hostnossl all all 0.0.0.0/0 reject\n"
    )

    redis = base / "redis"
    redis.mkdir()
    shutil.copy2(certs / "server.crt", redis / "server.crt")
    shutil.copy2(certs / "server.key", redis / "server.key")
    shutil.copy2(certs / "ca.crt", redis / "ca.crt")
    (redis / "Dockerfile").write_text(
        "FROM redis:7-alpine\n"
        "COPY server.crt /certs/server.crt\n"
        "COPY server.key /certs/server.key\n"
        "COPY ca.crt /certs/ca.crt\n"
        "COPY redis.conf /etc/redis/redis.conf\n"
        "RUN chown -R redis:redis /certs && chmod 700 /certs && "
        "chmod 600 /certs/server.key && chmod 644 /certs/server.crt /certs/ca.crt\n"
    )
    (redis / "redis.conf").write_text(
        "port 0\n"
        "tls-port 6380\n"
        "tls-cert-file /certs/server.crt\n"
        "tls-key-file /certs/server.key\n"
        "tls-ca-cert-file /certs/ca.crt\n"
        "tls-auth-clients yes\n"
        "requirepass mtls-test-password\n"
        "appendonly no\n"
        "save \"\"\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.UTC)
    evidence: dict[str, object] = {
        "started_at": started.isoformat(),
        "method": "real PostgreSQL 16 and Redis 7 containers with TLS-only listeners and client certificates",
        "host": os.environ.get("COMPUTERNAME", "unknown"),
        "ports": {"postgres": PG_PORT, "redis": REDIS_PORT},
        "results": {},
        "logs": {},
    }
    temp = Path(tempfile.mkdtemp(prefix="shg-mtls-"))
    try:
        docker("rm", "-f", PG_NAME, REDIS_NAME, check=False)
        generated = temp / "certs"
        gen = run(
            [
                str(PYTHON),
                str(ROOT / "deploy" / "ha" / "distributed" / "generate_certs.py"),
                "--out",
                str(generated),
                "--ip",
                "127.0.0.1",
            ]
        )
        evidence["certificate_generation"] = json.loads(gen.stdout)
        prepare_context(temp, generated)

        docker("build", "-t", "shg-mtls-pg:local", str(temp / "pg"))
        docker("build", "-t", "shg-mtls-redis:local", str(temp / "redis"))
        docker(
            "run",
            "-d",
            "--name",
            PG_NAME,
            "-p",
            f"127.0.0.1:{PG_PORT}:5432",
            "-e",
            "POSTGRES_USER=gateway",
            "-e",
            "POSTGRES_PASSWORD=mtls-test-password",
            "-e",
            "POSTGRES_DB=gateway",
            "shg-mtls-pg:local",
            "-c",
            "ssl=on",
            "-c",
            "ssl_cert_file=/certs/server.crt",
            "-c",
            "ssl_key_file=/certs/server.key",
            "-c",
            "ssl_ca_file=/certs/ca.crt",
            "-c",
            "hba_file=/certs/pg_hba.conf",
        )
        docker(
            "run",
            "-d",
            "--name",
            REDIS_NAME,
            "-p",
            f"127.0.0.1:{REDIS_PORT}:6380",
            "shg-mtls-redis:local",
            "redis-server",
            "/etc/redis/redis.conf",
        )
        wait_pg()
        wait_port(REDIS_PORT)

        base_env = {
            **os.environ,
            "SHG_ENVIRONMENT": "test",
            "SHG_DATABASE_URL": (
                "postgresql+asyncpg://gateway:mtls-test-password@127.0.0.1:"
                f"{PG_PORT}/gateway"
            ),
            "SHG_REDIS_URL": (
                f"rediss://:mtls-test-password@127.0.0.1:{REDIS_PORT}/0"
            ),
            "SHG_DATABASE_SSL_CA_CERT": str(generated / "ca.crt"),
            "SHG_DATABASE_SSL_CLIENT_CERT": str(generated / "gateway.crt"),
            "SHG_DATABASE_SSL_CLIENT_KEY": str(generated / "gateway.key"),
            "SHG_REDIS_SSL_CA_CERT": str(generated / "ca.crt"),
            "SHG_REDIS_SSL_CLIENT_CERT": str(generated / "gateway.crt"),
            "SHG_REDIS_SSL_CLIENT_KEY": str(generated / "gateway.key"),
        }
        probe = (
            "import asyncio,json\n"
            "from sqlalchemy import text\n"
            "from app.db import get_engine\n"
            "from app.redis_state import get_store\n"
            "async def main():\n"
            "    async with get_engine().connect() as conn:\n"
            "        assert (await conn.execute(text('select 1'))).scalar() == 1\n"
            "    store = get_store()\n"
            "    assert await store.ping()\n"
            "    print(json.dumps({'database': 'mtls-ok', 'redis': 'mtls-ok'}))\n"
            "asyncio.run(main())\n"
        )
        tls_run = subprocess.run(
            [str(PYTHON), "-c", probe],
            cwd=BACKEND,
            env=base_env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        evidence["results"]["mtls_connection"] = {
            "passed": tls_run.returncode == 0,
            "exit_code": tls_run.returncode,
            "stdout": tls_run.stdout,
            "stderr": tls_run.stderr[-4000:],
        }
        plain_env = {
            **os.environ,
            "SHG_ENVIRONMENT": "test",
            "SHG_DATABASE_URL": (
                "postgresql+asyncpg://gateway:mtls-test-password@127.0.0.1:"
                f"{PG_PORT}/gateway"
            ),
            "SHG_REDIS_URL": f"redis://:mtls-test-password@127.0.0.1:{REDIS_PORT}/0",
        }
        plain_run = subprocess.run(
            [str(PYTHON), "-c", probe],
            cwd=BACKEND,
            env=plain_env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        evidence["results"]["plaintext_rejected"] = {
            "passed": plain_run.returncode != 0,
            "exit_code": plain_run.returncode,
            "stderr": plain_run.stderr[-4000:],
        }
        evidence["results"]["certificate_fingerprints"] = {
            name: sha256(generated / name)
            for name in ("ca.crt", "server.crt", "gateway.crt", "replicator.crt")
        }
        evidence["logs"]["postgres"] = docker(
            "logs", "--tail", "40", PG_NAME, check=False
        ).stdout[-8000:]
        evidence["logs"]["redis"] = docker(
            "logs", "--tail", "40", REDIS_NAME, check=False
        ).stdout[-8000:]
        passed = bool(
            evidence["results"]["mtls_connection"]["passed"]  # type: ignore[index]
            and evidence["results"]["plaintext_rejected"]["passed"]  # type: ignore[index]
        )
        evidence["passed"] = passed
        evidence["finished_at"] = dt.datetime.now(dt.UTC).isoformat()
        path = out_dir / f"mtls-validation-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
        path.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps({"passed": passed, "evidence": str(path)}, indent=2))
        return 0 if passed else 1
    finally:
        if not args.keep:
            docker("rm", "-f", PG_NAME, REDIS_NAME, check=False)
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
