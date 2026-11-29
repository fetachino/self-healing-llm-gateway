#!/bin/sh
# Render the scrape config at container start so an optional metrics token is
# sent to the backend. Prometheus does not expand environment variables itself.
set -eu
umask 077

src=/etc/prometheus/prometheus.yml
config="$src"

if [ -n "${SHG_METRICS_TOKEN:-}" ]; then
    config=/tmp/prometheus.yml
    printf '%s' "$SHG_METRICS_TOKEN" > /tmp/metrics-token
    # The config is rendered with a credentials_file so a token containing
    # YAML metacharacters cannot change the config structure.
    awk '
        /^[[:space:]]*static_configs:/ {
            print "    authorization:"
            print "      type: Bearer"
            print "      credentials_file: /tmp/metrics-token"
        }
        { print }
    ' "$src" > "$config"
fi

exec /bin/prometheus --config.file="$config" "$@"
