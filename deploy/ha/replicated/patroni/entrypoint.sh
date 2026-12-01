#!/bin/sh
set -eu
: "${PATRONI_NAME:?PATRONI_NAME is required}"
: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"
: "${REPLICATION_PASSWORD:?REPLICATION_PASSWORD is required}"
sed \
  -e "s/__NAME__/${PATRONI_NAME}/g" \
  -e "s/__SUPERPASS__/${POSTGRES_PASSWORD}/g" \
  -e "s/__REPPASS__/${REPLICATION_PASSWORD}/g" \
  /config/patroni.yml.tmpl > /tmp/patroni.yml
mkdir -p /var/lib/postgresql/data /var/run/postgresql
chown -R postgres:postgres /var/lib/postgresql /var/run/postgresql /tmp/patroni.yml
chmod 700 /var/lib/postgresql/data
exec gosu postgres patroni /tmp/patroni.yml
