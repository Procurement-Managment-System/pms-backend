#!/bin/sh
# Safe, repeatable baseline data for the dev environment.
set -eu

python manage.py seed_procurement_config --only-missing
python manage.py seed_greenhill_departments
