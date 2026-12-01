#!/bin/sh
set -eu
: "${PATRONI_CONFIG:-/config/patroni.yml}"
mkdir -p /var/lib/postgresql/data /var/run/postgresql
chown -R postgres:postgres /var/lib/postgresql /var/run/postgresql
chmod 700 /var/lib/postgresql/data
exec gosu postgres patroni "$PATRONI_CONFIG"
