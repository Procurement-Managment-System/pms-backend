FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Production start (Render): gather static files, apply migrations, run Gunicorn.
# PORT is set by Render; 8000 is the fallback. docker-compose.yml overrides this
# with runserver for local development.
CMD ["sh", "-c", "python manage.py collectstatic --noinput && python manage.py migrate --noinput && python manage.py bootstrap_cfo --from-env && gunicorn core.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers 3"]
