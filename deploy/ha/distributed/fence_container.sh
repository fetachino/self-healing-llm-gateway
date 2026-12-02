#!/bin/sh
# Privileged container fence for a distributed-lab guest.
#
# The container uses --pid=host and shares the host kernel, so poweroff(2)
# powers off the guest, not just the container. This is an explicit
# STONITH-equivalent for the lab; it is not a managed power controller and
# does not protect against a failed Docker daemon or a host that never
# schedules the container.
#
# etcd is mTLS-only in this lab. curl with the etcd client identity is used
# instead of BusyBox wget because BusyBox wget has no client-certificate
# options. The certificate and key are mounted read-only from the ignored
# lab certificate directory.
set -eu

: "${ETCD_ENDPOINTS:?ETCD_ENDPOINTS is required}"
: "${ETCD_CACERT:?ETCD_CACERT is required}"
: "${ETCD_CERT:?ETCD_CERT is required}"
: "${ETCD_KEY:?ETCD_KEY is required}"
FENCE_FAILURES="${FENCE_FAILURES:-10}"
interval="${FENCE_INTERVAL_SECONDS:-2}"
failures=0

log() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) node=$(hostname) $*"
}

while true; do
  healthy=0
  for endpoint in $(printf '%s' "$ETCD_ENDPOINTS" | tr ',' ' '); do
    if curl --fail --silent --show-error --max-time 2 \
      --cacert "$ETCD_CACERT" --cert "$ETCD_CERT" --key "$ETCD_KEY" \
      "$endpoint/health" >/dev/null 2>&1; then
      healthy=1
      break
    fi
  done
  if [ "$healthy" -eq 1 ]; then
    if [ "$failures" -ne 0 ]; then
      log "etcd reachable again after $failures failed checks"
    fi
    failures=0
  else
    failures=$((failures + 1))
    log "etcd unreachable (failure $failures/$FENCE_FAILURES)"
    if [ "$failures" -ge "$FENCE_FAILURES" ]; then
      log "FENCING: powering off guest to prevent split brain"
      sync
      poweroff -f
      exit 1
    fi
  fi
  sleep "$interval"
done
