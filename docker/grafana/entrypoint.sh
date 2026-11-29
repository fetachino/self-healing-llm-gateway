#!/bin/sh
set -eu

password="${GF_SECURITY_ADMIN_PASSWORD:-}"
case "$password" in
  ""|admin|password|change-me|changeme|CHANGE_ME*|REPLACE_*)
    echo "GRAFANA_ADMIN_PASSWORD must be a unique non-placeholder value" >&2
    exit 1
    ;;
esac
if [ "${#password}" -lt 12 ]; then
  echo "GRAFANA_ADMIN_PASSWORD must be at least 12 characters" >&2
  exit 1
fi

exec /run.sh "$@"
