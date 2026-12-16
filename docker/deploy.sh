#!/usr/bin/env bash
set -euo pipefail

compose=(docker compose -f docker-compose.prod.yml)
archive_path=$(
  "${compose[@]}" config --format json | python3 -c '
import json
import sys

backend = json.load(sys.stdin)["services"]["backend"]
enabled = backend["environment"]["PMS_ARCHIVE_ENABLED"].lower()
if enabled == "false":
    print("")
elif enabled == "true":
    print(next(volume["source"] for volume in backend["volumes"] if volume["target"] == "/app/archive_media"))
else:
    raise SystemExit("PMS_ARCHIVE_ENABLED must be True or False.")
'
)

if [[ -z "$archive_path" ]]; then
  compose+=(-f docker-compose.no-archive.yml)
elif [[ ! -d "$archive_path" ]] || ! mountpoint -q -- "$archive_path"; then
  printf 'Archive disk is not mounted at %s. Mount the durable archive filesystem there, then rerun deployment.\n' "$archive_path" >&2
  exit 1
fi

"${compose[@]}" up -d --build
docker image prune -f
