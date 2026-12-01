#!/usr/bin/env bash
# Start the harness's own rootless PostgreSQL container.
#
# This is deliberately NOT the operator's host PostgreSQL: the harness owns a
# dedicated container, a dedicated named volume, and a non-default host port so
# it cannot collide with anything already listening on 5432.
#
# Note on the mount path: the postgres/pgvector 18 images place the cluster in a
# major-version subdirectory of /var/lib/postgresql. Mounting a volume at
# /var/lib/postgresql/data (the pre-18 convention, still used by many templates)
# makes the entrypoint refuse to start.
set -euo pipefail

NAME="${PUNTY_PG_CONTAINER:-punty-postgres}"
VOLUME="${PUNTY_PG_VOLUME:-punty-pgdata}"
IMAGE="${PUNTY_PG_IMAGE:-docker.io/pgvector/pgvector:pg18}"
PORT="${PUNTY_PG_PORT:-5434}"
USER_NAME="${PUNTY_PG_USER:-harness}"
DB_NAME="${PUNTY_PG_DB:-harness}"
PASSWORD="${POSTGRES_PASSWORD:-harness}"

if podman container exists "$NAME"; then
  podman start "$NAME" >/dev/null
else
  podman volume create "$VOLUME" >/dev/null 2>&1 || true
  podman run -d --name "$NAME" \
    -e POSTGRES_USER="$USER_NAME" \
    -e POSTGRES_PASSWORD="$PASSWORD" \
    -e POSTGRES_DB="$DB_NAME" \
    -e POSTGRES_INITDB_ARGS=--data-checksums \
    -p "127.0.0.1:${PORT}:5432" \
    -v "${VOLUME}:/var/lib/postgresql" \
    --health-cmd "pg_isready -U ${USER_NAME} -d ${DB_NAME}" \
    --health-interval 5s --health-retries 20 \
    "$IMAGE" >/dev/null
fi

for _ in $(seq 1 40); do
  if podman exec "$NAME" pg_isready -U "$USER_NAME" -d "$DB_NAME" >/dev/null 2>&1; then
    echo "postgres ready: postgresql://${USER_NAME}@127.0.0.1:${PORT}/${DB_NAME}"
    exit 0
  fi
  sleep 1
done

echo "postgres did not become ready; inspect with: podman logs $NAME" >&2
exit 1
