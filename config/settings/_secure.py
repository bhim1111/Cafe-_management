"""HTTPS settings shared by staging and production."""

import os

from django.core.exceptions import ImproperlyConfigured


def https_settings(default_hsts_seconds):
    try:
        hsts_seconds = int(os.environ.get("DJANGO_SECURE_HSTS_SECONDS", str(default_hsts_seconds)))
    except ValueError as exc:
        raise ImproperlyConfigured("DJANGO_SECURE_HSTS_SECONDS must be a whole number of seconds.") from exc
    if hsts_seconds < 0:
        raise ImproperlyConfigured("DJANGO_SECURE_HSTS_SECONDS cannot be negative.")
    return {
        # Render (and most hosts) end HTTPS at a proxy that sets X-Forwarded-Proto.
        "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https"),
        "SECURE_SSL_REDIRECT": True,
        "SESSION_COOKIE_SECURE": True,
        "CSRF_COOKIE_SECURE": True,
        "SESSION_COOKIE_HTTPONLY": True,
        "SECURE_CONTENT_TYPE_NOSNIFF": True,
        "SECURE_REFERRER_POLICY": "same-origin",
        # Browsers remember to use HTTPS only for this long. 0 turns HSTS off.
        "SECURE_HSTS_SECONDS": hsts_seconds,
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": bool(hsts_seconds)
        and os.environ.get("DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS", "1") == "1",
        "SECURE_HSTS_PRELOAD": False,
    }
