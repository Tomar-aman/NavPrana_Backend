#!/bin/sh
# One image, three roles: web | worker | beat. Anything else is run as given
# (e.g. `docker compose run --rm web python manage.py createsuperuser`).
set -e

case "$1" in
  web)
    python manage.py migrate --noinput
    python manage.py collectstatic --noinput
    exec gunicorn config.wsgi:application \
      --bind 0.0.0.0:8000 \
      --workers "${GUNICORN_WORKERS:-3}" \
      --timeout "${GUNICORN_TIMEOUT:-120}" \
      --access-logfile - --error-logfile -
    ;;
  worker)
    exec celery -A config worker --loglevel=INFO \
      --concurrency "${CELERY_CONCURRENCY:-2}"
    ;;
  beat)
    # Schedule lives in config/celery.py; state file kept inside the container.
    exec celery -A config beat --loglevel=INFO \
      --schedule /tmp/celerybeat-schedule
    ;;
  *)
    exec "$@"
    ;;
esac
