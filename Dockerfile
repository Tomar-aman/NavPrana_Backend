# NavPrana backend: Django + gunicorn. The same image runs the Celery worker
# and beat (see docker-compose.yml). PostgreSQL is NOT in Docker; it runs on
# the server and is reached through DB_HOST.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# libcairo/pkg-config: pycairo (pulled in by xhtml2pdf via svglib).
# libpq5: psycopg2 at runtime. fonts: fallback glyphs for PDFs.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential pkg-config libcairo2-dev libpq5 fonts-dejavu-core curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

RUN useradd --create-home --uid 1000 app \
 && mkdir -p /app/media /app/private_media /app/logs /app/staticfiles \
 && chown -R app:app /app \
 && chmod +x docker/entrypoint.sh

USER app

EXPOSE 8000
ENTRYPOINT ["docker/entrypoint.sh"]
CMD ["web"]
