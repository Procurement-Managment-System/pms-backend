#!/bin/sh
# Production start: static files, migrations (optional), CFO bootstrap, Gunicorn.
# RUN_MIGRATIONS_ON_START defaults to true, which keeps the previous behavior.
# Set it to false when migrations run as a separate release step.
set -e

python manage.py collectstatic --noinput

case "$(printf '%s' "${RUN_MIGRATIONS_ON_START:-true}" | tr '[:upper:]' '[:lower:]')" in
    false|0|no|off)
        echo "Skipping migrations on start (RUN_MIGRATIONS_ON_START is off)."
        ;;
    *)
        python manage.py migrate --noinput
        ;;
esac

python manage.py seed_default_department_budgets
python manage.py bootstrap_cfo --from-env
exec gunicorn core.wsgi:application --bind "0.0.0.0:${PORT:-8000}" --workers 3 --timeout "${GUNICORN_TIMEOUT:-120}"
