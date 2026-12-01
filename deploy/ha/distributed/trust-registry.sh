#!/bin/sh
set -eu
cat > /var/lib/boot2docker/profile <<'PROFILE'
EXTRA_ARGS='--insecure-registry 192.168.99.1:5000 --label provider=virtualbox'
CACERT=/var/lib/boot2docker/ca.pem
DOCKER_HOST='-H tcp://0.0.0.0:2376'
DOCKER_STORAGE=overlay2
DOCKER_TLS=auto
SERVERKEY=/var/lib/boot2docker/server-key.pem
SERVERCERT=/var/lib/boot2docker/server.pem
PROFILE
/etc/init.d/docker restart
grep '^EXTRA_ARGS=' /var/lib/boot2docker/profile