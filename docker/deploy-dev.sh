#!/bin/sh
# Start the isolated dev stack, wait for migrations/Gunicorn, then seed baseline data.
set -eu

compose() {
    docker compose -f docker-compose.dev.prod.yml "$@"
}

compose up -d --build

attempt=0
backend_id=""
status=""
while [ "$attempt" -lt 300 ]; do
    backend_id="$(compose ps -q backend)"
    if [ -n "$backend_id" ]; then
        status="$(docker inspect --format '{{.State.Health.Status}}' "$backend_id" 2>/dev/null || true)"
        if [ "$status" = "healthy" ]; then
            break
        fi
    fi
    attempt=$((attempt + 1))
    sleep 2
done

if [ "$status" != "healthy" ]; then
    compose logs --tail=80 backend
    echo "Dev backend did not become healthy; baseline seed was not run." >&2
    exit 1
fi

sh docker/seed-dev-data.sh
