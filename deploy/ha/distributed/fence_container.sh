#!/bin/sh
# Privileged container fence for a distributed-lab guest.
#
# The container uses --pid=host and shares the host kernel, so poweroff(2)
# powers off the guest, not just the container. This is an explicit STONITH-equivalent for the lab; it is
# not a managed power controller and does not protect against a failed Docker
# daemon or a host that never schedules the container.
set -eu

: "${ETCD_ENDPOINTS:?ETCD_ENDPOINTS is required}"
FENCE_FAILURES="${FENCE_FAILURES:-10}"
interval="${FENCE_INTERVAL_SECONDS:-2}"
failures=0

log() {
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) node=$(hostname) $*"
}

while true; do
  healthy=0
  for endpoint in $(printf '%s' "$ETCD_ENDPOINTS" | tr ',' ' '); do
    if wget -q -T 2 -O /dev/null "$endpoint/health" 2>/dev/null; then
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