#!/usr/bin/env python3
"""Logical PostgreSQL backup/restore and Redis RDB backup validation.

The PostgreSQL restore goes into a disposable database on the current primary;
it never overwrites the live gateway database. The Redis RDB is checksummed and
loaded into a second TLS-only Redis instance to verify that it is usable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

DIST = Path(__file__).resolve().parent
ROOT = DIST.parents[2]
sys.path.insert(0, str(DIST))
from deploy import DM, NODES, http_get, load_secrets  # noqa: E402


def now() -> str:
    return datetime.now(UTC).isoformat()


def ssh_bytes(
    node: str, command: str, *, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(DM), "ssh", node, command],
        cwd=ROOT,
        input=input_bytes,
        capture_output=True,
        timeout=600,
    )


def ssh_text(node: str, command: str) -> str:
    result = ssh_bytes(node, command)
    if result.returncode != 0:
        raise RuntimeError(
            f"{node}: {command}\n{result.stderr.decode(errors='replace')}"
        )
    return result.stdout.decode("utf-8", "replace")


def primary() -> str:
    for node in NODES:
        if http_get(f"http://{NODES[node]}:8008/primary")[0] == 200:
            return node
    raise RuntimeError("no Patroni primary")


def psql(node: str, database: str, sql: str) -> str:
    return ssh_text(
        node,
        "docker exec patroni-"
        + node[-1]
        + " psql -v ON_ERROR_STOP=1 -U postgres -d "
        + database
        + " -tAc "
        + shlex.quote(sql),
    ).strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    args = parser.parse_args()
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC)
    evidence: dict[str, object] = {
        "started_at": started.isoformat(),
        "method": "pg_dump -Fc, restore into a fresh database; BGSAVE and redis-check-rdb plus TLS reload",
        "results": {},
    }
    backup_dir = DIST / ".generated" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    node = primary()
    evidence["primary"] = node
    dump_path = backup_dir / f"gateway-{started.strftime('%Y%m%dT%H%M%SZ')}.dump"
    t0 = time.monotonic()
    dump = ssh_bytes(
        node, f"docker exec patroni-{node[-1]} pg_dump -Fc -U postgres -d gateway"
    )
    if dump.returncode != 0:
        raise RuntimeError(dump.stderr.decode(errors="replace"))
    dump_path.write_bytes(dump.stdout)
    backup_seconds = time.monotonic() - t0
    count_before = psql(node, "gateway", "SELECT count(*) FROM requests")
    evidence["results"]["postgres_backup"] = {
        "bytes": len(dump.stdout),
        "sha256": hashlib.sha256(dump.stdout).hexdigest(),
        "seconds": backup_seconds,
        "requests_before": count_before,
    }

    restore_db = "gateway_restore_" + started.strftime("%H%M%S")
    t0 = time.monotonic()
    psql(node, "postgres", f"DROP DATABASE IF EXISTS {restore_db}")
    psql(node, "postgres", f"CREATE DATABASE {restore_db}")
    restore = ssh_bytes(
        node,
        f"docker exec -i patroni-{node[-1]} pg_restore --no-owner --no-privileges -U postgres -d {restore_db}",
        input_bytes=dump.stdout,
    )
    if restore.returncode != 0:
        raise RuntimeError(restore.stderr.decode(errors="replace"))
    count_after = psql(node, restore_db, "SELECT count(*) FROM requests")
    evidence["results"]["postgres_restore"] = {
        "database": restore_db,
        "seconds": time.monotonic() - t0,
        "requests_after": count_after,
        "count_matches": count_before == count_after,
    }
    psql(node, "postgres", f"DROP DATABASE {restore_db}")

    password = load_secrets()["redis"]

    def redis_cli(candidate: str, *args: str, port: int = 6379) -> str:
        command = (
            f"docker exec -e REDISCLI_AUTH='{password}' redis-{candidate[-1]} "
            f"redis-cli --tls --cacert /certs/ca.crt --cert /certs/server.crt "
            f"--key /certs/server.key -h {NODES[candidate]} -p {port} " + " ".join(args)
        )
        result = ssh_bytes(candidate, command)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode(errors="replace"))
        return result.stdout.decode("utf-8", "replace")

    redis_master = None
    for candidate in NODES:
        if redis_cli(candidate, "role").splitlines()[0].strip() == "master":
            redis_master = candidate
            break
    if redis_master is None:
        raise RuntimeError("no Redis master")
    before_keys = int(redis_cli(redis_master, "DBSIZE").strip())
    redis_cli(redis_master, "BGSAVE")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        persistence = redis_cli(redis_master, "INFO", "persistence")
        if (
            "rdb_bgsave_in_progress:0" in persistence
            and "rdb_last_bgsave_status:ok" in persistence
        ):
            break
        time.sleep(1)
    else:
        raise RuntimeError("Redis BGSAVE did not finish")
    rdb = ssh_bytes(
        redis_master, f"docker exec redis-{redis_master[-1]} cat /data/dump.rdb"
    )
    if rdb.returncode != 0:
        raise RuntimeError(rdb.stderr.decode(errors="replace"))
    rdb_path = backup_dir / f"redis-{started.strftime('%Y%m%dT%H%M%SZ')}.rdb"
    rdb_path.write_bytes(rdb.stdout)
    check = ssh_bytes(
        redis_master,
        f"docker exec redis-{redis_master[-1]} redis-check-rdb /data/dump.rdb",
    )
    evidence["results"]["redis_backup"] = {
        "master": redis_master,
        "bytes": len(rdb.stdout),
        "sha256": hashlib.sha256(rdb.stdout).hexdigest(),
        "dbsize": before_keys,
        "redis_check_rdb_exit": check.returncode,
        "redis_check_rdb": check.stdout.decode(errors="replace")[-1000:],
    }

    restore_dir = f"/tmp/shg-redis-restore-{started.strftime('%H%M%S')}"
    try:
        ssh_text(redis_master, f"sudo rm -rf {restore_dir} && mkdir -p {restore_dir}")
        upload = ssh_bytes(
            redis_master, f"cat > {restore_dir}/dump.rdb", input_bytes=rdb.stdout
        )
        if upload.returncode != 0:
            raise RuntimeError(upload.stderr.decode(errors="replace"))
        ssh_text(redis_master, f"sudo chown -R 999:999 {restore_dir}")
        ssh_text(redis_master, "docker rm -f shg-restore-redis >/dev/null 2>&1 || true")
        ssh_text(
            redis_master,
            f"docker run -d --name shg-restore-redis --network host "
            f"-v {restore_dir}:/data -v /var/lib/boot2docker/shg/certs/redis:/certs:ro "
            f"redis:7-alpine redis-server --port 0 --tls-port 6381 "
            f"--tls-cert-file /certs/server.crt --tls-key-file /certs/server.key "
            f"--tls-ca-cert-file /certs/ca.crt --tls-auth-clients yes "
            f"--dir /data --dbfilename dump.rdb --requirepass '{password}'",
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                restored_keys = int(
                    redis_cli(redis_master, "DBSIZE", port=6381).strip()
                )
                break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("restored Redis did not become ready")
        evidence["results"]["redis_restore"] = {
            "dbsize": restored_keys,
            "count_matches": restored_keys == before_keys,
        }
    finally:
        ssh_bytes(
            redis_master, "docker rm -f shg-restore-redis >/dev/null 2>&1 || true"
        )
        ssh_bytes(redis_master, f"sudo rm -rf {restore_dir}")
    evidence["finished_at"] = now()
    evidence["passed"] = bool(
        evidence["results"]["postgres_restore"]["count_matches"]  # type: ignore[index]
        and evidence["results"]["redis_restore"]["count_matches"]  # type: ignore[index]
        and evidence["results"]["redis_backup"]["redis_check_rdb_exit"] == 0  # type: ignore[index]
    )
    path = out / f"backup-restore-distributed-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps({"passed": evidence["passed"], "evidence": str(path)}, indent=2))
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
