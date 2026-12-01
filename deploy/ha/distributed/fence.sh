#!/bin/sh
# Self-fencing agent for a PostgreSQL/Patroni node.
#
# If this node cannot reach any etcd endpoint for FENCE_FAILURES consecutive
# checks, it must not keep serving as a primary. Powering off the guest is a
# real fence: a partitioned former primary cannot commit after it has been
# isolated from the DCS. This is deliberately conservative and is not a
# substitute for a managed STONITH device.
set -eu

ETCD_ENDPOINTS="${ETCD_ENDPOINTS:?ETCD_ENDPOINTS is required}"
FENCE_FAILURES="${FENCE_FAILURES:-10}"
interval="${FENCE_INTERVAL_SECONDS:-2}"
failures=0

log() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) node=$(hostname) $*"
}

while true; do
  healthy=0
  for endpoint in $ETCD_ENDPOINTS; do
    if curl -fsS --max-time 2 "$endpoint/health" >/dev/null 2>&1; then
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
