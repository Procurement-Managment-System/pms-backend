FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
# Build deps for mysqlclient (MySQL support).
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc pkg-config default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Production start: gather static files, apply migrations unless
# RUN_MIGRATIONS_ON_START=false, bootstrap the CFO, run Gunicorn.
# PORT is set by the platform; 8000 is the fallback. docker-compose.yml
# overrides this with runserver for local development.
CMD ["sh", "docker/start.sh"]
