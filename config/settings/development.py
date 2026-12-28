"""Local development: debug pages on, plain HTTP, no HTTPS-only cookies."""

from .base import *  # noqa: F401,F403

DEBUG = True
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_HSTS_SECONDS = 0
