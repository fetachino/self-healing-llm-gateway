FROM postgres:16-alpine

RUN apk add --no-cache py3-pip py3-psycopg2 curl \
    && pip install --no-cache-dir --break-system-packages "patroni[etcd]==4.0.4"

COPY patroni.yml.tmpl /config/patroni.yml.tmpl
COPY post_bootstrap.sh /config/post_bootstrap.sh
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh /config/post_bootstrap.sh

ENTRYPOINT ["/entrypoint.sh"]
