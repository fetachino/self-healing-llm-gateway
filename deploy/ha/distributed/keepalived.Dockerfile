FROM alpine:3.20

RUN apk add --no-cache keepalived netcat-openbsd iproute2 \
    && addgroup -S keepalived \
    && adduser -S -G keepalived keepalived

ENTRYPOINT ["keepalived", "-n", "-l", "-f", "/etc/keepalived/keepalived.conf"]
