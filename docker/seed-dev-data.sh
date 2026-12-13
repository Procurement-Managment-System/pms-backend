#!/bin/sh
# Safe, repeatable baseline data for the dev environment.
set -eu

compose() {
    docker compose -f docker-compose.dev.prod.yml "$@"
}

compose exec -T backend python manage.py seed_procurement_config --only-missing
compose exec -T backend python manage.py seed_greenhill_departments
