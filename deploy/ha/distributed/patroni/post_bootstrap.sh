#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -v app_user="${POSTGRES_USER:-gateway}" \
  -v app_password="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'app_user', :'app_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user');
\gexec
SELECT 'CREATE DATABASE gateway OWNER ' || quote_ident(:'app_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'gateway');
\gexec
SQL
psql -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -v app_user="${POSTGRES_USER:-gateway}" -c \
  "ALTER DATABASE gateway OWNER TO \"${POSTGRES_USER:-gateway}\""
