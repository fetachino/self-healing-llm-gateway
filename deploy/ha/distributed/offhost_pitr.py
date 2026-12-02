#!/usr/bin/env python3
"""Encrypted off-host PostgreSQL backup and point-in-time restore drill.

The backup is a physical base backup plus the WAL needed to reach a chosen LSN.
It is encrypted with AES-256-GCM on the Windows host, outside the guest VMs.
The restore uses a separate PostgreSQL process on a clean directory and port;
it never overwrites the live cluster. The archive and key live outside the
repository. The Windows host is a separate failure domain from the guest disks,
but it is still one physical machine; this limitation is recorded in evidence.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[3]
DIST = Path(__file__).resolve().parent
sys.path.insert(0, str(DIST))
from deploy import DM, NODES, http_get  # noqa: E402

IMAGE = "shg-patroni:dist"
MAGIC = b"SHGBAK1\n"


def now() -> str:
    return datetime.now(UTC).isoformat()


def ssh_bytes(
    node: str, command: str, *, data: bytes | None = None, timeout: int = 900
):
    return subprocess.run(
        [str(DM), "ssh", node, command],
        cwd=ROOT,
        input=data,
        capture_output=True,
        timeout=timeout,
    )


def ssh_text(
    node: str, command: str, timeout: int = 300, data: bytes | None = None
) -> str:
    result = ssh_bytes(node, command, data=data, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(
            f"{node}: {command}\n{result.stderr.decode(errors='replace')[-2000:]}"
        )
    return result.stdout.decode("utf-8", "replace")


def primary() -> str:
    for node in NODES:
        if http_get(f"http://{NODES[node]}:8008/primary")[0] == 200:
            return node
    raise RuntimeError("no Patroni primary")


def psql(node: str, database: str, sql: str, port: int = 5432) -> str:
    command = (
        f"docker exec patroni-{node[-1]} psql -v ON_ERROR_STOP=1 -U postgres "
        f"-d {shlex.quote(database)} -p {port} -tAc {shlex.quote(sql)}"
    )
    return ssh_text(node, command).strip()


def key_path() -> Path:
    base = Path(os.environ.get("SHG_OFFHOST_DIR", str(Path.home() / ".shg-offhost")))
    base.mkdir(parents=True, exist_ok=True)
    return base / "backup.key"


def load_or_create_key() -> tuple[bytes, Path]:
    path = key_path()
    if path.exists():
        key = base64.b64decode(path.read_text().strip())
        if len(key) != 32:
            raise RuntimeError("off-host backup key is not 32 bytes")
        return key, path
    key = secrets.token_bytes(32)
    path.write_text(base64.b64encode(key).decode() + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key, path


def encrypt_file(plain: Path, out: Path, key: bytes) -> dict[str, Any]:
    nonce = secrets.token_bytes(12)
    data = plain.read_bytes()
    header = json.dumps(
        {
            "format": "shg-offhost-backup-v1",
            "cipher": "AES-256-GCM",
            "created_at": now(),
            "nonce": base64.b64encode(nonce).decode(),
            "plaintext_sha256": hashlib.sha256(data).hexdigest(),
        },
        sort_keys=True,
    ).encode()
    ciphertext = AESGCM(key).encrypt(nonce, data, header)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as handle:
        handle.write(MAGIC)
        handle.write(len(header).to_bytes(4, "big"))
        handle.write(header)
        handle.write(ciphertext)
    return {
        "path": str(out),
        "bytes": out.stat().st_size,
        "sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
        "header": json.loads(header),
    }


def decrypt_bytes(blob: bytes, key: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        raise ValueError("not an SHG off-host backup")
    offset = len(MAGIC)
    length = int.from_bytes(blob[offset : offset + 4], "big")
    offset += 4
    header = blob[offset : offset + length]
    ciphertext = blob[offset + length :]
    metadata = json.loads(header)
    nonce = base64.b64decode(metadata["nonce"])
    return AESGCM(key).decrypt(nonce, ciphertext, header)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/evidence")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    started = datetime.now(UTC)
    evidence: dict[str, Any] = {
        "started_at": started.isoformat(),
        "method": "physical base backup plus WAL; AES-256-GCM off-host; PITR into a clean PostgreSQL instance",
        "scope": "off-guest Windows host; still one physical machine",
        "checks": {},
    }
    node = primary()
    evidence["primary"] = node
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    work = f"/var/lib/boot2docker/shg/backups/pitr-{stamp}"
    local_tmp: Path | None = None
    clean_node = next(n for n in NODES if n != node)
    restore_dir = f"/var/lib/boot2docker/shg/backups/restore-{stamp}"
    try:
        evidence["checks"]["create_marker_table"] = psql(
            node,
            "gateway",
            "CREATE TABLE IF NOT EXISTS shg_pitr_markers (id text primary key, created_at timestamptz not null default now());",
        )
        print("phase: base backup", flush=True)
        # Physical base backup with the WAL stream needed by the base backup.
        ssh_text(node, "docker exec patroni-" + node[-1] + " rm -rf /tmp/shg-base")
        t0 = time.monotonic()
        ssh_text(
            node,
            "docker exec patroni-"
            + node[-1]
            + " pg_basebackup -D /tmp/shg-base -X stream -c fast -U postgres",
            timeout=900,
        )
        evidence["checks"]["base_backup"] = {"seconds": round(time.monotonic() - t0, 2)}
        ssh_text(node, f"sudo rm -rf {work} && sudo mkdir -p {work}")
        ssh_text(node, f"sudo docker cp patroni-{node[-1]}:/tmp/shg-base {work}/base")
        ssh_text(node, f"docker exec patroni-{node[-1]} rm -rf /tmp/shg-base")
        # Two committed markers: restore to the first marker LSN and prove the
        # second marker is not present, which is a real PITR boundary.
        marker1 = f"pitr-{stamp}-keep"
        marker2 = f"pitr-{stamp}-exclude"
        psql(
            node,
            "gateway",
            f"INSERT INTO shg_pitr_markers (id) VALUES ('{marker1}') ON CONFLICT DO NOTHING;",
        )
        marker1_time = psql(node, "gateway", "SELECT clock_timestamp();")
        lsn = psql(node, "gateway", "SELECT pg_current_wal_lsn();")
        evidence["target_lsn"] = lsn
        evidence["target_commit_at"] = marker1_time
        evidence["markers"] = {"keep": marker1, "exclude": marker2}
        psql(
            node,
            "gateway",
            f"INSERT INTO shg_pitr_markers (id) VALUES ('{marker2}') ON CONFLICT DO NOTHING;",
        )
        # Copy the current WAL directory; the base backup is recent and the
        # drill is short, so all segments needed for the target are present.
        ssh_text(node, f"sudo mkdir -p {work}/wal")
        ssh_text(
            node,
            f"sudo docker cp patroni-{node[-1]}:/var/lib/postgresql/data/pg_wal/. {work}/wal/",
            timeout=300,
        )
        metadata = {
            "created_at": now(),
            "primary": node,
            "target_lsn": lsn,
            "markers": evidence["markers"],
            "postgres_version": psql(node, "gateway", "SHOW server_version;"),
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(metadata, fh)
            metadata_local = Path(fh.name)
        metadata_bytes = metadata_local.read_bytes()
        metadata_local.unlink()
        upload_meta = ssh_bytes(
            node,
            f"sudo tee {work}/metadata.json >/dev/null",
            data=metadata_bytes,
        )
        if upload_meta.returncode != 0:
            raise RuntimeError(upload_meta.stderr.decode(errors="replace"))
        t0 = time.monotonic()
        ssh_text(
            node,
            f"sudo tar -C {work} -czf {work}/bundle.tar.gz base wal metadata.json",
            timeout=600,
        )
        bundle = ssh_bytes(node, f"cat {work}/bundle.tar.gz", timeout=900)
        if bundle.returncode != 0:
            raise RuntimeError(bundle.stderr.decode(errors="replace"))
        raw = bundle.stdout
        fd, local_name = tempfile.mkstemp(prefix="shg-pitr-", suffix=".tar.gz")
        os.close(fd)
        local_tmp = Path(local_name)
        local_tmp.write_bytes(raw)
        evidence["checks"]["bundle"] = {
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "seconds": round(time.monotonic() - t0, 2),
        }
        key, keypath = load_or_create_key()
        archive = keypath.parent / "backups" / f"gateway-pitr-{stamp}.shg"
        encrypted = encrypt_file(local_tmp, archive, key)
        evidence["archive"] = encrypted
        completed = datetime.fromisoformat(encrypted["header"]["created_at"])
        target = datetime.fromisoformat(marker1_time)
        evidence["rpo"] = {
            "target_commit_at": marker1_time,
            "archive_completed_at": encrypted["header"]["created_at"],
            "recovery_point_age_seconds": round(
                (completed - target).total_seconds(), 2
            ),
            "definition": (
                "age of the committed PITR target when the encrypted archive closed; "
                "the restore check proves data through this target is present and the "
                "later marker is absent. Continuous WAL archiving/hot-standby lag is not measured."
            ),
        }
        evidence["key"] = {
            "path": str(keypath),
            "sha256": hashlib.sha256(key).hexdigest(),
            "location": "Windows host, outside repository and guest VMs",
        }
        # Negative tests use the real archive bytes without touching the good copy.
        blob = archive.read_bytes()
        trunc = blob[: max(1, len(blob) // 2)]
        corrupt = bytearray(blob)
        corrupt[-1] ^= 0xFF
        negative: dict[str, Any] = {}
        for name, candidate in (("interrupted", trunc), ("corrupt", bytes(corrupt))):
            try:
                decrypt_bytes(candidate, key)
                negative[name] = {"rejected": False}
            except Exception as exc:  # noqa: BLE001
                negative[name] = {
                    "rejected": True,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
        evidence["checks"]["negative_archives"] = negative
        print("phase: restore", flush=True)
        # Decrypt locally and restore into a clean directory on another guest.
        plain = decrypt_bytes(blob, key)
        fd, plain_name = tempfile.mkstemp(
            prefix="shg-pitr-decrypted-", suffix=".tar.gz"
        )
        os.close(fd)
        plain_path = Path(plain_name)
        plain_path.write_bytes(plain)
        ssh_text(
            clean_node, f"sudo rm -rf {restore_dir} && sudo mkdir -p {restore_dir}"
        )
        upload = ssh_bytes(
            clean_node,
            f"sudo tee {restore_dir}/bundle.tar.gz >/dev/null",
            data=plain,
            timeout=900,
        )
        if upload.returncode != 0:
            raise RuntimeError(upload.stderr.decode(errors="replace"))
        ssh_text(
            clean_node, f"sudo tar -C {restore_dir} -xzf {restore_dir}/bundle.tar.gz"
        )
        ssh_text(
            clean_node,
            f"sudo rm -rf {restore_dir}/data && sudo mv {restore_dir}/base {restore_dir}/data",
        )
        ssh_text(
            clean_node, f"sudo chown -R 70:70 {restore_dir}/data {restore_dir}/wal"
        )
        ssh_text(clean_node, f"sudo rm -f {restore_dir}/data/postgresql.auto.conf")
        # Patroni writes empty recovery_target* entries into postgresql.conf.
        # PostgreSQL counts those empty entries as recovery targets and rejects
        # the explicit -c recovery_target_lsn below. Remove only those entries.
        ssh_text(
            clean_node,
            f"sudo sed -i '/^recovery_target/d' {restore_dir}/data/postgresql.conf",
        )
        ssh_text(clean_node, f"sudo touch {restore_dir}/data/recovery.signal")
        ssh_text(clean_node, "docker rm -f shg-pitr-restore >/dev/null 2>&1 || true")
        start_cmd = (
            "docker run -d --name shg-pitr-restore --network host "
            f"-v {restore_dir}/data:/data -v {restore_dir}/wal:/wal:ro "
            f"--user 70:70 --entrypoint postgres {IMAGE} -D /data -p 55432 "
            "-c listen_addresses= -c unix_socket_directories=/tmp -c ssl=off "
            "-c hba_file=/data/pg_hba.conf -c ident_file=/data/pg_ident.conf "
            "-c restore_command='cp /wal/%f %p' "
            f"-c recovery_target_lsn='{lsn}' "
            "-c recovery_target_action=promote -c recovery_target_inclusive=on"
        )
        ssh_text(clean_node, start_cmd)
        t0 = time.monotonic()
        ready = False
        while time.monotonic() - t0 < args.timeout:
            probe = ssh_bytes(
                clean_node,
                "docker exec shg-pitr-restore psql -h /tmp -p 55432 -U postgres -d gateway -tAc 'SELECT 1'",
                timeout=20,
            )
            if probe.returncode == 0:
                ready = True
                break
            time.sleep(2)
        evidence["checks"]["rto"] = {
            "ready": ready,
            "seconds": round(time.monotonic() - t0, 2),
        }
        if not ready:
            evidence["checks"]["restore_logs"] = ssh_text(
                clean_node, "docker logs --tail 120 shg-pitr-restore 2>&1", timeout=30
            )
            raise RuntimeError("clean PITR target did not become ready")
        keep = ssh_text(
            clean_node,
            "docker exec shg-pitr-restore psql -h /tmp -p 55432 -U postgres -d gateway -tAc "
            + shlex.quote(
                f"SELECT count(*) FROM shg_pitr_markers WHERE id = '{marker1}'"
            ),
        ).strip()
        exclude = ssh_text(
            clean_node,
            "docker exec shg-pitr-restore psql -h /tmp -p 55432 -U postgres -d gateway -tAc "
            + shlex.quote(
                f"SELECT count(*) FROM shg_pitr_markers WHERE id = '{marker2}'"
            ),
        ).strip()
        evidence["checks"]["pitr"] = {
            "keep_count": int(keep),
            "excluded_count": int(exclude),
        }
        # Clean target is disposable; remove it after recording the result.
        ssh_text(clean_node, "docker rm -f shg-pitr-restore >/dev/null 2>&1 || true")
        ssh_text(clean_node, f"sudo rm -rf {restore_dir}")
        ssh_text(node, f"sudo rm -rf {work}")
        evidence["passed"] = bool(
            ready
            and int(keep) == 1
            and int(exclude) == 0
            and negative["interrupted"]["rejected"]
            and negative["corrupt"]["rejected"]
        )
    except Exception as exc:  # noqa: BLE001 - preserve failed evidence
        evidence["error"] = f"{type(exc).__name__}: {exc}"[:1200]
        evidence["traceback"] = traceback.format_exc()[-4000:]
    finally:
        try:
            ssh_text(
                clean_node,
                "docker rm -f shg-pitr-restore >/dev/null 2>&1 || true",
                timeout=30,
            )
            ssh_text(clean_node, f"sudo rm -rf {restore_dir}", timeout=60)
        except Exception:  # noqa: BLE001
            pass
        try:
            ssh_text(node, f"sudo rm -rf {work}", timeout=60)
        except Exception:  # noqa: BLE001
            pass
        for path in (local_tmp, locals().get("plain_path")):
            if path and path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"offhost-pitr-{stamp}.json"
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    print(
        json.dumps(
            {"passed": evidence.get("passed", False), "evidence": str(path)}, indent=2
        )
    )
    return 0 if evidence.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
