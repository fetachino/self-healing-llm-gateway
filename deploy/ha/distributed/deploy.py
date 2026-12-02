#!/usr/bin/env python3
"""Deploy the three-VM distributed HA lab and verify its initial health.

The three VirtualBox guests are separate failure domains but share one physical
Windows host. This script automates the lab; it is not a claim of independent
physical hardware or a production secret-management system.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DIST = ROOT / "deploy" / "ha" / "distributed"
GEN = DIST / ".generated"
NODES = {
    "shg-node-a": "192.168.99.101",
    "shg-node-b": "192.168.99.102",
    "shg-node-c": "192.168.99.103",
}
VIP = "192.168.99.100"
LB_NODES = ("shg-node-a", "shg-node-c")
SERVICES = [
    "keepalived-a",
    "keepalived-c",
    "haproxy-a",
    "haproxy-c",
    "haproxy",
    "gateway-a",
    "gateway-b",
    "sentinel-a",
    "sentinel-b",
    "sentinel-c",
    "redis-a",
    "redis-b",
    "redis-c",
    "patroni-a",
    "patroni-b",
    "patroni-c",
    "etcd-a",
    "etcd-b",
    "etcd-c",
]
DM = Path(
    os.environ.get(
        "DOCKER_MACHINE", r"C:\Users\abald\AppData\Local\Temp\docker-machine.exe"
    )
)
BASE = "/var/lib/boot2docker/shg"


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def log(message: str) -> None:
    print(f"[{dt.datetime.now(dt.UTC).strftime('%H:%M:%S')}] {message}", flush=True)


def run(
    args: list[str],
    *,
    check: bool = True,
    timeout: int = 300,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=True,
        timeout=timeout,
        input=input_text,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"command failed ({result.returncode}): {' '.join(args)}\n"
            f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}"
        )
    return result


def ssh(
    node: str,
    command: str,
    *,
    check: bool = True,
    timeout: int = 300,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return run(
        [str(DM), "ssh", node, command],
        check=check,
        timeout=timeout,
        input_text=input_text,
    )


def write_remote(node: str, path: str, data: bytes, mode: str = "0644") -> None:
    # Binary stdin is essential: Python text-mode pipes translate LF to CRLF on
    # Windows, which corrupts YAML/shell/config files on the Linux guests.
    upload_binary(node, path, data, mode)


def upload_binary(node: str, path: str, data: bytes, mode: str = "0755") -> None:
    # ssh forwards stdin verbatim; this avoids scp's Windows path parsing and
    # keeps every byte (including LF-only configs) intact.
    parent = str(Path(path).parent).replace("\\", "/")
    proc = subprocess.Popen(
        [
            str(DM),
            "ssh",
            node,
            f"mkdir -p '{parent}' && cat > '{path}' && chmod {mode} '{path}'",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
    )
    assert (
        proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    )
    proc.stdin.write(data)
    proc.stdin.close()
    out = proc.stdout.read().decode("utf-8", "replace")
    err = proc.stderr.read().decode("utf-8", "replace")
    code = proc.wait()
    if code != 0:
        raise RuntimeError(f"upload to {node}:{path} failed: {out}\n{err}")


def load_secrets() -> dict[str, str]:
    path = GEN / "secrets.json"
    if path.exists():
        return json.loads(path.read_text())
    values = {
        "superuser": secrets.token_urlsafe(30),
        "replication": secrets.token_urlsafe(30),
        "gateway_db": secrets.token_urlsafe(30),
        "redis": secrets.token_urlsafe(30),
        "sentinel": secrets.token_urlsafe(30),
        "api_key": "shg_live_" + secrets.token_hex(4) + "_" + secrets.token_urlsafe(30),
        "admin_key": "shg_admin_" + secrets.token_urlsafe(30),
        "metrics_token": "shg_metrics_" + secrets.token_urlsafe(30),
        "chaos_key": "shg_chaos_" + secrets.token_urlsafe(30),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, indent=2) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return values


def ensure_certs() -> Path:
    certs = GEN / "certs"
    manifest = certs / "manifest.json"
    if manifest.exists():
        data = json.loads(manifest.read_text())
        if (
            all(ip in data.get("san_ip", []) for ip in [*NODES.values(), VIP])
            and (certs / "etcd-ca.crt").exists()
            and (certs / "etcd-client.crt").exists()
        ):
            return certs
    args = [
        str(Path(sys.executable)),
        str(DIST / "generate_certs.py"),
        "--out",
        str(certs),
    ]
    for ip in [*NODES.values(), VIP]:
        args.extend(["--ip", ip])
    run(args)
    return certs


def patroni_config(node: str, secrets_: dict[str, str]) -> str:
    ip = NODES[node]
    return f"""scope: shg
namespace: /service/
name: patroni-{node[-1]}
restapi:
  listen: 0.0.0.0:8008
  connect_address: {ip}:8008
etcd3:
  hosts: {','.join(f'{ip}:2379' for ip in NODES.values())}
  protocol: https
  cacert: /certs/etcd-ca.crt
  cert: /certs/etcd-client.crt
  key: /certs/etcd-client.key
bootstrap:
  dcs:
    ttl: 30
    loop_wait: 5
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    synchronous_mode: true
    synchronous_mode_strict: true
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        max_connections: 200
        shared_buffers: 256MB
        wal_level: replica
        hot_standby: "on"
        max_wal_senders: 10
        max_replication_slots: 10
        wal_keep_size: 256MB
        synchronous_commit: "on"
        ssl: "on"
        ssl_cert_file: /certs/server.crt
        ssl_key_file: /certs/server.key
        ssl_ca_file: /certs/ca.crt
        ssl_min_protocol_version: TLSv1.2
  initdb:
    - encoding: UTF8
    - data-checksums
    - auth-host: scram-sha-256
    - auth-local: trust
  pg_hba:
    - local all all trust
    - hostssl replication all 0.0.0.0/0 scram-sha-256 clientcert=verify-ca
    - hostssl all all 0.0.0.0/0 scram-sha-256 clientcert=verify-ca
    - hostnossl all all 0.0.0.0/0 reject
  post_bootstrap: /config/post_bootstrap.sh
postgresql:
  listen: 0.0.0.0:5432
  connect_address: {ip}:5432
  data_dir: /var/lib/postgresql/data
  pgpass: /tmp/pgpass0
  authentication:
    superuser:
      username: postgres
      password: {secrets_["superuser"]}
      sslmode: verify-full
      sslcert: /certs/replicator.crt
      sslkey: /certs/replicator.key
      sslrootcert: /certs/ca.crt
    replication:
      username: replicator
      password: {secrets_["replication"]}
      sslmode: verify-full
      sslcert: /certs/replicator.crt
      sslkey: /certs/replicator.key
      sslrootcert: /certs/ca.crt
    rewind:
      username: postgres
      password: {secrets_["superuser"]}
      sslmode: verify-full
      sslcert: /certs/replicator.crt
      sslkey: /certs/replicator.key
      sslrootcert: /certs/ca.crt
  parameters:
    unix_socket_directories: /var/run/postgresql
    ssl: "on"
    ssl_cert_file: /certs/server.crt
    ssl_key_file: /certs/server.key
    ssl_ca_file: /certs/ca.crt
"""


def redis_config(node: str, secrets_: dict[str, str]) -> str:
    master_ip = NODES["shg-node-b"]
    replica = "" if node == "shg-node-b" else f"replicaof {master_ip} 6379\n"
    return f"""port 0
tls-port 6379
tls-cert-file /certs/server.crt
tls-key-file /certs/server.key
tls-ca-cert-file /certs/ca.crt
tls-auth-clients yes
tls-replication yes
requirepass {secrets_["redis"]}
masterauth {secrets_["redis"]}
{replica}appendonly yes
appendfsync everysec
dir /data
save 60 1
protected-mode no
"""


def sentinel_config(node: str, secrets_: dict[str, str]) -> str:
    return f"""port 0
tls-port 26379
tls-cert-file /certs/server.crt
tls-key-file /certs/server.key
tls-ca-cert-file /certs/ca.crt
tls-auth-clients yes
tls-replication yes
requirepass {secrets_["sentinel"]}
sentinel monitor shg-master {NODES['shg-node-b']} 6379 2
sentinel auth-pass shg-master {secrets_["redis"]}
sentinel down-after-milliseconds shg-master 5000
sentinel failover-timeout shg-master 20000
sentinel parallel-syncs shg-master 1
"""


def haproxy_config(secrets_: dict[str, str]) -> str:
    return f"""global
  log stdout format raw local0
  maxconn 4096
  stats socket /tmp/haproxy.sock mode 660 level admin

defaults
  log global
  timeout connect 3s
  timeout client 60s
  timeout server 60s

frontend https
  bind *:8443 ssl crt /certs/server.pem alpn h2,http/1.1
  mode http
  default_backend gateways

frontend postgres
  bind *:5433
  mode tcp
  default_backend postgres_primary

frontend stats
  bind *:8404
  mode http
  stats enable
  stats uri /stats
  stats refresh 2s

backend gateways
  mode http
  balance roundrobin
  option httpchk GET /readyz
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 init-addr none
  server gateway-a {NODES['shg-node-a']}:8000 check check-ssl ssl verify required ca-file /certs/ca.crt crt /certs/client.pem
  server gateway-b {NODES['shg-node-b']}:8000 check check-ssl ssl verify required ca-file /certs/ca.crt crt /certs/client.pem

backend postgres_primary
  mode tcp
  balance first
  option httpchk GET /primary
  http-check expect status 200
  default-server inter 1s fall 2 rise 2
  server patroni-a {NODES['shg-node-a']}:5432 check port 8008
  server patroni-b {NODES['shg-node-b']}:5432 check port 8008
  server patroni-c {NODES['shg-node-c']}:5432 check port 8008
"""


def keepalived_config(node: str) -> str:
    """Active/passive VRRP instance for the public and database VIP.

    Both HAProxy nodes are identical; keepalived only decides which one owns
    the VIP. The VIP is a lab-local entry point, not an independent external
    load balancer. A real deployment still needs a separately managed LB or
    DNS service outside the PostgreSQL/Redis failure domain.
    """
    peer = next(value for value in LB_NODES if value != node)
    priority = 150 if node == "shg-node-a" else 100
    return f"""global_defs {{
  router_id SHG_{node[-1].upper()}
  enable_script_security
  script_user root
}}

vrrp_script chk_haproxy {{
  script "/usr/bin/nc -z 127.0.0.1 8443"
  interval 1
  timeout 2
  fall 2
  rise 2
}}

vrrp_instance SHG_VIP {{
  state BACKUP
  interface eth1
  virtual_router_id 51
  priority {priority}
  advert_int 1
  nopreempt
  unicast_src_ip {NODES[node]}
  unicast_peer {{
    {NODES[peer]}
  }}
  virtual_ipaddress {{
    {VIP}/24 dev eth1
  }}
  track_script {{
    chk_haproxy
  }}
}}
"""


def gateway_env(node: str, secrets_: dict[str, str]) -> str:
    return (
        "\n".join(
            [
                "SHG_ENVIRONMENT=production",
                f"SHG_DATABASE_URL=postgresql+asyncpg://gateway:{secrets_['gateway_db']}@{VIP}:5433/gateway",
                "SHG_DATABASE_SSL_CA_CERT=/certs/ca.crt",
                "SHG_DATABASE_SSL_CLIENT_CERT=/certs/gateway.crt",
                "SHG_DATABASE_SSL_CLIENT_KEY=/certs/gateway.key",
                f"SHG_REDIS_URL=rediss://:{secrets_['redis']}@127.0.0.1:6379/0",
                "SHG_REDIS_SSL_CA_CERT=/certs/ca.crt",
                "SHG_REDIS_SSL_CLIENT_CERT=/certs/gateway.crt",
                "SHG_REDIS_SSL_CLIENT_KEY=/certs/gateway.key",
                "SHG_REDIS_SENTINEL_HOSTS="
                + ",".join(f"{value}:26379" for value in NODES.values()),
                "SHG_REDIS_SENTINEL_MASTER=shg-master",
                f"SHG_REDIS_SENTINEL_PASSWORD={secrets_['sentinel']}",
                "SHG_PROVIDER_MODE=mock",
                "SHG_SEED_DEMO_DATA=false",
                f"SHG_BOOTSTRAP_API_KEY={secrets_['api_key']}",
                f"SHG_ADMIN_API_KEY={secrets_['admin_key']}",
                f"SHG_METRICS_TOKEN={secrets_['metrics_token']}",
                f"SHG_CHAOS_API_KEY={secrets_['chaos_key']}",
                "SHG_CORS_ORIGINS=https://localhost:8443",
                "SHG_QUEUE_WORKER_ENABLED=true",
                "SHG_QUEUE_WORKER_CONCURRENCY=2",
                f"SHG_PUBLIC_BASE_URL=https://{VIP}:8443",
                "SHG_WEB_WORKERS=1",
            ]
        )
        + "\n"
    )


def prepare_node(node: str, certs: Path, secrets_: dict[str, str]) -> None:
    log(f"preparing {node}")
    # Stop every lab container before deleting its bind-mounted data/certificate
    # directories. A still-running container can recreate a removed bind mount
    # as root and make the next non-root upload fail.
    docker(node, "rm", "-f", *SERVICES, f"fence-{node[-1]}", check=False)
    ssh(
        node,
        f"sudo rm -rf '{BASE}' && mkdir -p '{BASE}/certs' '{BASE}/configs' '{BASE}/data' && sudo chown -R $(id -u):$(id -g) '{BASE}'",
    )
    server_crt = (certs / "server.crt").read_bytes()
    server_key = (certs / "server.key").read_bytes()
    ca = (certs / "ca.crt").read_bytes()
    gateway_crt = (certs / "gateway.crt").read_bytes()
    gateway_key = (certs / "gateway.key").read_bytes()
    repl_crt = (certs / "replicator.crt").read_bytes()
    repl_key = (certs / "replicator.key").read_bytes()
    etcd_ca = (certs / "etcd-ca.crt").read_bytes()
    etcd_server_crt = (certs / "etcd-server.crt").read_bytes()
    etcd_server_key = (certs / "etcd-server.key").read_bytes()
    etcd_client_crt = (certs / "etcd-client.crt").read_bytes()
    etcd_client_key = (certs / "etcd-client.key").read_bytes()
    server_pem = server_crt + server_key
    client_pem = gateway_crt + gateway_key
    for directory, extra in (
        (
            "pg",
            {
                "server.crt": server_crt,
                "server.key": server_key,
                "ca.crt": ca,
                "replicator.crt": repl_crt,
                "replicator.key": repl_key,
                "etcd-ca.crt": etcd_ca,
                "etcd-client.crt": etcd_client_crt,
                "etcd-client.key": etcd_client_key,
            },
        ),
        (
            "redis",
            {
                "server.crt": server_crt,
                "server.key": server_key,
                "ca.crt": ca,
                "replicator.crt": repl_crt,
                "replicator.key": repl_key,
            },
        ),
        (
            "gateway",
            {
                "server.crt": server_crt,
                "server.key": server_key,
                "ca.crt": ca,
                "gateway.crt": gateway_crt,
                "gateway.key": gateway_key,
            },
        ),
        ("haproxy", {"server.pem": server_pem, "client.pem": client_pem, "ca.crt": ca}),
        (
            "etcd",
            {
                "ca.crt": etcd_ca,
                "server.crt": etcd_server_crt,
                "server.key": etcd_server_key,
                "client.crt": etcd_client_crt,
                "client.key": etcd_client_key,
            },
        ),
    ):
        for filename, data in extra.items():
            write_remote(node, f"{BASE}/certs/{directory}/{filename}", data, "0600")
    ssh(
        node,
        f"sudo chmod 644 {BASE}/certs/*/*.crt && sudo chmod 600 {BASE}/certs/haproxy/server.pem {BASE}/certs/haproxy/client.pem",
    )
    ssh(
        node,
        f"sudo chown -R 70:70 {BASE}/certs/pg && sudo chmod 700 {BASE}/certs/pg && sudo chmod 600 {BASE}/certs/pg/server.key {BASE}/certs/pg/replicator.key",
    )
    ssh(
        node,
        f"sudo chown -R 999:999 {BASE}/certs/redis && sudo chmod 700 {BASE}/certs/redis && sudo chmod 600 {BASE}/certs/redis/server.key {BASE}/certs/redis/replicator.key",
    )
    ssh(
        node,
        f"sudo chown -R 10001:10001 {BASE}/certs/gateway && sudo chmod 700 {BASE}/certs/gateway && sudo chmod 600 {BASE}/certs/gateway/server.key {BASE}/certs/gateway/gateway.key",
    )
    ssh(
        node,
        f"sudo chown -R 99:99 {BASE}/certs/haproxy && sudo chmod 700 {BASE}/certs/haproxy && sudo chmod 600 {BASE}/certs/haproxy/server.pem {BASE}/certs/haproxy/client.pem",
    )
    ssh(
        node,
        f"sudo chown -R 0:0 {BASE}/certs/etcd && sudo chmod 700 {BASE}/certs/etcd && sudo chmod 600 {BASE}/certs/etcd/server.key {BASE}/certs/etcd/client.key",
    )
    if node in NODES:
        write_remote(
            node,
            f"{BASE}/configs/patroni.yml",
            patroni_config(node, secrets_).encode(),
            "0644",
        )
        ssh(
            node,
            f"sudo chown 70:70 {BASE}/configs/patroni.yml && sudo chmod 640 {BASE}/configs/patroni.yml",
        )
    write_remote(
        node,
        f"{BASE}/configs/redis.conf",
        redis_config(node, secrets_).encode(),
        "0644",
    )
    write_remote(
        node,
        f"{BASE}/configs/sentinel.conf",
        sentinel_config(node, secrets_).encode(),
        "0644",
    )
    ssh(
        node,
        f"sudo chown 999:999 {BASE}/configs/redis.conf {BASE}/configs/sentinel.conf && sudo chmod 600 {BASE}/configs/redis.conf {BASE}/configs/sentinel.conf",
    )
    if node in LB_NODES:
        write_remote(
            node,
            f"{BASE}/configs/haproxy.cfg",
            haproxy_config(secrets_).encode(),
            "0644",
        )
        write_remote(
            node,
            f"{BASE}/configs/keepalived.conf",
            keepalived_config(node).encode(),
            "0644",
        )
    if node in ("shg-node-a", "shg-node-b"):
        write_remote(
            node,
            f"{BASE}/configs/gateway-{node[-1]}.env",
            gateway_env(node, secrets_).encode(),
            "0600",
        )


def start_fence(node: str) -> None:
    script = (DIST / "fence_container.sh").read_text(encoding="utf-8")
    name = f"fence-{node[-1]}"
    docker(node, "rm", "-f", name, check=False)
    ssh(node, f"sudo rm -rf '{BASE}/fence.sh'")
    write_remote(node, f"{BASE}/fence.sh", script.encode(), "0755")
    endpoints = ",".join(f"https://{ip}:2379" for ip in NODES.values())
    docker(
        node,
        "run",
        "-d",
        "--name",
        name,
        "--restart",
        "unless-stopped",
        "--network",
        "host",
        "--privileged",
        "--pid",
        "host",
        "-e",
        f"ETCD_ENDPOINTS={endpoints}",
        "-e",
        "ETCD_CACERT=/certs/ca.crt",
        "-e",
        "ETCD_CERT=/certs/client.crt",
        "-e",
        "ETCD_KEY=/certs/client.key",
        "-e",
        "FENCE_FAILURES=10",
        "-e",
        "FENCE_INTERVAL_SECONDS=2",
        "-v",
        f"{BASE}/fence.sh:/fence.sh:ro",
        "-v",
        f"{BASE}/certs/etcd:/certs:ro",
        "shg-fence:dist",
        "/fence.sh",
    )
    time.sleep(2)
    inspect_ = docker(
        node, "inspect", "-f", "{{.State.Running}}|{{.HostConfig.PidMode}}", name
    )
    state = inspect_.stdout.strip()
    if state != "true|host":
        logs = docker(node, "logs", "--tail", "20", name, check=False)
        raise RuntimeError(
            f"fence container on {node} is not running with --pid=host: "
            f"state={state!r} {logs.stdout} {logs.stderr}"
        )
    log(f"self-fence container running on {node}")


def load_image(node: str, image: str, tar_path: Path) -> None:
    log(f"loading {image} into {node}")
    proc = subprocess.Popen(
        [str(DM), "ssh", node, "docker load"],
        stdin=open(tar_path, "rb"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
    )
    out, err = proc.communicate(timeout=1800)
    if proc.returncode != 0:
        raise RuntimeError(
            f"docker load {image} on {node}: {out.decode(errors='replace')}\n{err.decode(errors='replace')}"
        )
    log(out.decode(errors="replace").strip()[-300:])


def docker(
    node: str, *args: str, check: bool = True, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    return ssh(
        node,
        "docker " + " ".join(shlex.quote(arg) for arg in args),
        check=check,
        timeout=timeout,
    )


def https_get(url: str, certs: Path, *, timeout: float = 5.0) -> tuple[int, str]:
    context = ssl.create_default_context(cafile=str(certs / "ca.crt"))
    context.load_cert_chain(str(certs / "gateway.crt"), str(certs / "gateway.key"))
    request = urllib.request.Request(url, headers={"User-Agent": "shg-deploy/1"})
    try:
        with urllib.request.urlopen(
            request, context=context, timeout=timeout
        ) as response:
            return response.status, response.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(2000).decode("utf-8", "replace")


def http_get(url: str, *, timeout: float = 3.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, response.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(2000).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, repr(exc)


def wait_until(label: str, predicate, timeout: float, interval: float = 2.0):
    deadline = time.monotonic() + timeout
    last: object = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                log(f"{label}: ready")
                return last
        except Exception as exc:  # noqa: BLE001 - readiness probes report the last error
            last = exc
        time.sleep(interval)
    raise RuntimeError(f"{label}: timed out; last={last!r}")


def etcdctl_args() -> list[str]:
    return [
        "--cacert=/certs/ca.crt",
        "--cert=/certs/client.crt",
        "--key=/certs/client.key",
    ]


def wait_etcd() -> None:
    for node in NODES:
        wait_until(
            f"etcd {node}",
            lambda n=node: docker(
                n,
                "exec",
                f"etcd-{n[-1]}",
                "etcdctl",
                f"--endpoints=https://{NODES[n]}:2379",
                *etcdctl_args(),
                "endpoint",
                "health",
                check=False,
            ).returncode
            == 0,
            90,
        )
    health = docker(
        "shg-node-c",
        "exec",
        "etcd-c",
        "etcdctl",
        "--endpoints=" + ",".join(f"https://{ip}:2379" for ip in NODES.values()),
        *etcdctl_args(),
        "endpoint",
        "health",
        "--write-out=json",
    )
    log("etcd cluster: " + health.stdout[-800:])


def wait_patroni_primary(timeout: float = 120) -> str:
    def probe() -> str | None:
        for node in NODES:
            status, body = http_get(f"http://{NODES[node]}:8008/primary")
            if status == 200:
                return node
        return None

    return wait_until("Patroni primary", probe, timeout)


def wait_redis_master(password: str) -> str:
    def probe() -> str | None:
        for node in NODES:
            result = docker(
                node,
                "exec",
                f"redis-{node[-1]}",
                "sh",
                "-c",
                f"REDISCLI_AUTH='{password}' redis-cli --tls --cacert /certs/ca.crt --cert /certs/server.crt --key /certs/server.key -h {NODES[node]} -p 6379 role | head -1",
                check=False,
            )
            if result.returncode == 0 and "master" in result.stdout:
                return node
        return None

    return wait_until("Redis master", probe, 120)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--skip-load",
        action="store_true",
        help="Reuse images already loaded on the guests",
    )
    parser.add_argument("--skip-prepare", action="store_true")
    parser.add_argument("--skip-pull", action="store_true")
    args = parser.parse_args()

    GEN.mkdir(parents=True, exist_ok=True)
    secrets_ = load_secrets()
    certs = ensure_certs()
    if not args.skip_prepare:
        for node in NODES:
            prepare_node(node, certs, secrets_)

    tar_dir = Path(tempfile.mkdtemp(prefix="shg-dist-images-"))
    try:
        if not args.skip_load:
            for image in (
                "shg-backend:dist",
                "shg-patroni:dist",
                "shg-fence:dist",
                "shg-keepalived:dist",
            ):
                tar = tar_dir / (image.replace(":", "-") + ".tar")
                log(f"saving {image}")
                run(["docker", "save", image, "-o", str(tar)], timeout=900)
                for node in NODES:
                    load_image(node, image, tar)
                tar.unlink(missing_ok=True)

        if not args.skip_pull:
            for node in NODES:
                images = ["redis:7-alpine", "quay.io/coreos/etcd:v3.5.17"]
                if node in LB_NODES:
                    images.append("haproxy:2.9-alpine")
                for image in images:
                    log(f"pulling {image} on {node}")
                    docker(node, "pull", image, timeout=600)

        for node in NODES:
            docker(node, "rm", "-f", *SERVICES, check=False)
        for node in NODES:
            ssh(node, f"sudo rm -rf {BASE}/data/*")

        for node in NODES:
            name = f"etcd-{node[-1]}"
            peer = ",".join(
                f"etcd-{other[-1]}=https://{NODES[other]}:2380" for other in NODES
            )
            docker(
                node,
                "run",
                "-d",
                "--name",
                name,
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "-v",
                f"{BASE}/data/etcd:/etcd-data",
                "-v",
                f"{BASE}/certs/etcd:/certs:ro",
                "quay.io/coreos/etcd:v3.5.17",
                "/usr/local/bin/etcd",
                f"--name={name}",
                "--data-dir=/etcd-data",
                f"--listen-client-urls=https://{NODES[node]}:2379",
                f"--advertise-client-urls=https://{NODES[node]}:2379",
                f"--listen-peer-urls=https://{NODES[node]}:2380",
                f"--initial-advertise-peer-urls=https://{NODES[node]}:2380",
                f"--initial-cluster={peer}",
                "--initial-cluster-state=new",
                "--initial-cluster-token=shg-distributed",
                "--cert-file=/certs/server.crt",
                "--key-file=/certs/server.key",
                "--trusted-ca-file=/certs/ca.crt",
                "--client-cert-auth",
                "--peer-cert-file=/certs/server.crt",
                "--peer-key-file=/certs/server.key",
                "--peer-trusted-ca-file=/certs/ca.crt",
                "--peer-client-cert-auth",
            )
        wait_etcd()
        for node in NODES:
            start_fence(node)

        docker(
            "shg-node-a",
            "run",
            "-d",
            "--name",
            "patroni-a",
            "--restart",
            "unless-stopped",
            "--network",
            "host",
            "-e",
            "PATRONI_CONFIG=/config/patroni.yml",
            "-e",
            "POSTGRES_USER=gateway",
            "-e",
            f"POSTGRES_PASSWORD={secrets_['gateway_db']}",
            "-v",
            f"{BASE}/configs/patroni.yml:/config/patroni.yml:ro",
            "-v",
            f"{BASE}/certs/pg:/certs:ro",
            "-v",
            f"{BASE}/data/patroni:/var/lib/postgresql/data",
            "shg-patroni:dist",
        )
        wait_until(
            "Patroni a REST",
            lambda: http_get(f"http://{NODES['shg-node-a']}:8008/")[0] == 200,
            180,
        )
        docker(
            "shg-node-b",
            "run",
            "-d",
            "--name",
            "patroni-b",
            "--restart",
            "unless-stopped",
            "--network",
            "host",
            "-e",
            "PATRONI_CONFIG=/config/patroni.yml",
            "-e",
            "POSTGRES_USER=gateway",
            "-e",
            f"POSTGRES_PASSWORD={secrets_['gateway_db']}",
            "-v",
            f"{BASE}/configs/patroni.yml:/config/patroni.yml:ro",
            "-v",
            f"{BASE}/certs/pg:/certs:ro",
            "-v",
            f"{BASE}/data/patroni:/var/lib/postgresql/data",
            "shg-patroni:dist",
        )
        docker(
            "shg-node-c",
            "run",
            "-d",
            "--name",
            "patroni-c",
            "--restart",
            "unless-stopped",
            "--network",
            "host",
            "-e",
            "PATRONI_CONFIG=/config/patroni.yml",
            "-e",
            "POSTGRES_USER=gateway",
            "-e",
            f"POSTGRES_PASSWORD={secrets_['gateway_db']}",
            "-v",
            f"{BASE}/configs/patroni.yml:/config/patroni.yml:ro",
            "-v",
            f"{BASE}/certs/pg:/certs:ro",
            "-v",
            f"{BASE}/data/patroni:/var/lib/postgresql/data",
            "shg-patroni:dist",
        )
        wait_until(
            "Patroni c replica",
            lambda: http_get(f"http://{NODES['shg-node-c']}:8008/replica")[0] == 200,
            300,
        )
        primary = wait_patroni_primary()
        log(f"Patroni primary: {primary}")
        for node in NODES:
            if node == primary:
                continue
            wait_until(
                f"Patroni replica {node}",
                lambda n=node: http_get(f"http://{NODES[n]}:8008/replica")[0] == 200,
                180,
            )

        # Start Redis master on B, replicas on A and C, then sentinels.
        for node in ("shg-node-b", "shg-node-a", "shg-node-c"):
            docker(
                node,
                "run",
                "-d",
                "--name",
                f"redis-{node[-1]}",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "-v",
                f"{BASE}/certs/redis:/certs:ro",
                "-v",
                f"{BASE}/configs/redis.conf:/etc/redis/redis.conf:ro",
                "-v",
                f"{BASE}/data/redis:/data",
                "redis:7-alpine",
                "redis-server",
                "/etc/redis/redis.conf",
            )
        wait_redis_master(secrets_["redis"])
        for node in NODES:
            ssh(
                node,
                f"sudo mkdir -p {BASE}/data/sentinel && sudo cp {BASE}/configs/sentinel.conf {BASE}/data/sentinel/sentinel.conf && sudo chown -R 999:999 {BASE}/data/sentinel",
            )
            docker(
                node,
                "run",
                "-d",
                "--name",
                f"sentinel-{node[-1]}",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "-v",
                f"{BASE}/certs/redis:/certs:ro",
                "-v",
                f"{BASE}/data/sentinel:/data",
                "redis:7-alpine",
                "redis-server",
                "/data/sentinel.conf",
                "--sentinel",
            )
        wait_until(
            "Redis Sentinel quorum",
            lambda: sum(
                "shg-master"
                in docker(
                    n,
                    "exec",
                    f"sentinel-{n[-1]}",
                    "redis-cli",
                    "-p",
                    "26379",
                    "--tls",
                    "--cacert",
                    "/certs/ca.crt",
                    "--cert",
                    "/certs/server.crt",
                    "--key",
                    "/certs/server.key",
                    "-a",
                    secrets_["sentinel"],
                    "sentinel",
                    "masters",
                    check=False,
                ).stdout
                for n in NODES
            )
            >= 1,
            120,
        )

        for node in LB_NODES:
            docker(
                node,
                "run",
                "-d",
                "--name",
                f"haproxy-{node[-1]}",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "-v",
                f"{BASE}/configs/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro",
                "-v",
                f"{BASE}/certs/haproxy:/certs:ro",
                "haproxy:2.9-alpine",
            )
        for node in LB_NODES:
            wait_until(
                f"HAProxy stats on {node}",
                lambda n=node: http_get(f"http://{NODES[n]}:8404/stats")[0] == 200,
                90,
            )
            docker(
                node,
                "run",
                "-d",
                "--name",
                f"keepalived-{node[-1]}",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "--cap-add",
                "NET_ADMIN",
                "--cap-add",
                "NET_BROADCAST",
                "--cap-add",
                "NET_RAW",
                "-v",
                f"{BASE}/configs/keepalived.conf:/etc/keepalived/keepalived.conf:ro",
                "shg-keepalived:dist",
            )
        wait_until(
            "VIP public entry point",
            lambda: http_get(f"http://{VIP}:8404/stats")[0] == 200,
            90,
        )

        # Seed the same database once with demo mock deployments, then run the
        # gateways with production guards. The seed is a lab provisioning step.
        seed_env = (
            gateway_env("shg-node-a", secrets_)
            .replace("SHG_ENVIRONMENT=production", "SHG_ENVIRONMENT=test")
            .replace("SHG_SEED_DEMO_DATA=false", "SHG_SEED_DEMO_DATA=true")
        )
        seed_env = seed_env.replace(f"@{VIP}:5433", f"@{NODES[primary]}:5432")
        write_remote(
            "shg-node-a", f"{BASE}/configs/seed.env", seed_env.encode(), "0600"
        )
        docker(
            "shg-node-a",
            "run",
            "--rm",
            "--network",
            "host",
            "--env-file",
            f"{BASE}/configs/seed.env",
            "-v",
            f"{BASE}/certs/gateway:/certs:ro",
            "shg-backend:dist",
            "sh",
            "-c",
            "alembic upgrade head && python -c 'import asyncio; from app.bootstrap import bootstrap; asyncio.run(bootstrap())'",
            timeout=300,
        )

        for node in ("shg-node-a", "shg-node-b"):
            docker(
                node,
                "run",
                "-d",
                "--name",
                f"gateway-{node[-1]}",
                "--restart",
                "unless-stopped",
                "--network",
                "host",
                "--no-healthcheck",
                "--env-file",
                f"{BASE}/configs/gateway-{node[-1]}.env",
                "-v",
                f"{BASE}/certs/gateway:/certs:ro",
                "shg-backend:dist",
                "sh",
                "-c",
                "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --no-server-header --timeout-keep-alive 5 --timeout-graceful-shutdown 30 --limit-concurrency 1000 --backlog 2048 --workers 1 --loop asyncio --ssl-keyfile /certs/server.key --ssl-certfile /certs/server.crt --ssl-ca-certs /certs/ca.crt --ssl-cert-reqs 2",
            )
        for node in ("shg-node-a", "shg-node-b"):
            wait_until(
                f"gateway {node} readiness",
                lambda n=node: https_get(f"https://{NODES[n]}:8000/readyz", certs)[0]
                == 200,
                240,
            )

        wait_until(
            "HAProxy external readiness via VIP",
            lambda: https_get(f"https://{VIP}:8443/readyz", certs)[0] == 200,
            120,
        )
        status, body = https_get(f"https://{VIP}:8443/events", certs)
        log(f"external probe status={status} body={body[:200]}")
        summary = {
            "finished_at": now(),
            "nodes": NODES,
            "primary": wait_patroni_primary(),
            "redis_master": wait_redis_master(secrets_["redis"]),
            "ha_endpoint": f"https://{VIP}:8443",
            "secrets_file": str(GEN / "secrets.json"),
            "certs": str(certs),
        }
        (GEN / "deployment.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        shutil.rmtree(tar_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
