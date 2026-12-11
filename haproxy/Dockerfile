# The official HAProxy image, on a pinned minor. 3.2 is an LTS branch and
# carries everything this config needs. Pinning the tag keeps a rebuild from
# silently moving to a different config parser.
FROM haproxy:3.2.28-trixie

USER root

# curl is for the compose healthcheck (`curl --fail 127.0.0.1:8404/hapstats`).
# The official image ships no curl, and without it the container would serve
# traffic forever while reporting unhealthy.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /run/haproxy

COPY haproxy.cfg /usr/local/etc/haproxy/haproxy.cfg

# The official image's entrypoint prepends `haproxy` only to arguments starting
# with `-`, so it would exec `haproxy haproxy ...`. Cleared for a plain command.
ENTRYPOINT []

# -W: master-worker mode, so config reloads are possible. -db: no background
# daemon; the master stays in the foreground as the container's PID 1.
CMD ["haproxy", "-W", "-db", "-f", "/usr/local/etc/haproxy/haproxy.cfg"]
