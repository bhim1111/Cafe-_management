# Production image for the cafe POS (used by Coolify on the VPS).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DJANGO_ENV=production

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

# Static files are collected at build time. These throwaway values exist only so the
# settings load here (collectstatic never connects to that database); the real
# secret key, hosts and DATABASE_URL come from Coolify at run time.
RUN DJANGO_SECRET_KEY=build-only-not-secret DJANGO_ALLOWED_HOSTS=localhost \
    DATABASE_URL=postgres://build:build@localhost:5432/build \
    python manage.py collectstatic --noinput \
 && chmod +x docker-entrypoint.sh \
 && useradd --create-home --uid 1000 app \
 && mkdir -p /app/media \
 && chown -R app:app /app/media

USER app
EXPOSE 8000
ENTRYPOINT ["./docker-entrypoint.sh"]
