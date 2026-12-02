FROM alpine:3.20

RUN apk add --no-cache curl \
    && addgroup -S fence \
    && adduser -S -G fence fence

COPY fence_container.sh /fence.sh
RUN chmod 0555 /fence.sh

USER root
ENTRYPOINT ["/bin/sh", "/fence.sh"]
