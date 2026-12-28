#!/bin/sh
# Apply database changes, then start the web server.
set -e

python manage.py migrate --noinput

# 2 CPU cores: 3 workers is the usual (2 x cores) - 1 sizing. Override with WEB_CONCURRENCY.
exec gunicorn config.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers "${WEB_CONCURRENCY:-3}" \
    --timeout 60 \
    --forwarded-allow-ips="*" \
    --access-logfile - \
    --error-logfile -
