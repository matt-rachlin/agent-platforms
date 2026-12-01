#!/usr/bin/env bash
set -euo pipefail

NAME="${PUNTY_NATS_CONTAINER:-punty-nats}"
VOLUME="${PUNTY_NATS_VOLUME:-punty-natsdata}"
IMAGE="${PUNTY_NATS_IMAGE:-docker.io/nats:2.12-alpine}"
CLIENT_PORT="${PUNTY_NATS_PORT:-4222}"
MONITOR_PORT="${PUNTY_NATS_MONITOR_PORT:-8222}"

if podman container exists "$NAME"; then
  podman start "$NAME" >/dev/null
else
  podman volume create "$VOLUME" >/dev/null
  podman run -d --name "$NAME" \
    -p "127.0.0.1:${CLIENT_PORT}:4222" \
    -p "127.0.0.1:${MONITOR_PORT}:8222" \
    -v "${VOLUME}:/data:Z" \
    "$IMAGE" -js -m 8222 --store_dir /data >/dev/null
fi

for _ in $(seq 1 30); do
  if podman exec "$NAME" wget -qO- http://127.0.0.1:8222/healthz >/dev/null 2>&1; then
    echo "nats ready: nats://127.0.0.1:${CLIENT_PORT}"
    exit 0
  fi
  sleep 1
done
podman logs "$NAME" >&2
exit 1
