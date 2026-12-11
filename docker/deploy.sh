#!/usr/bin/env bash
set -euo pipefail

compose=(docker compose -f docker-compose.prod.yml)
archive_path=$(
  "${compose[@]}" config --format json | python3 -c '
import json
import sys

volumes = json.load(sys.stdin)["services"]["backend"]["volumes"]
print(next(volume["source"] for volume in volumes if volume["target"] == "/app/archive_media"))
'
)

if [[ ! -d "$archive_path" ]] || ! mountpoint -q -- "$archive_path"; then
  printf 'Archive disk is not mounted at %s. Mount the durable archive filesystem there, then rerun deployment.\n' "$archive_path" >&2
  exit 1
fi

"${compose[@]}" up -d --build
docker image prune -f
