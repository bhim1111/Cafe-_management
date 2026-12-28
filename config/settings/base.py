"""Settings shared by every environment.

Do not point DJANGO_SETTINGS_MODULE here: use config.settings, which picks
development, staging or production from DJANGO_ENV (see __init__.py).
Everything secret comes from environment variables, never from this file.
"""

import os
from pathlib import Path
from decimal import Decimal, InvalidOperation

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def current_environment():
    """development, staging or production. Falls back to the old DJANGO_DEBUG switch."""
    name = os.environ.get("DJANGO_ENV", "").strip().lower()
    if not name:
        name = "development" if os.environ.get("DJANGO_DEBUG", "0") == "1" else "production"
    if name not in {"development", "staging", "production"}:
        raise ImproperlyConfigured("DJANGO_ENV must be development, staging or production.")
    return name


ENVIRONMENT = current_environment()

# Security: debug pages only ever run in development.
DEBUG = ENVIRONMENT == "development"

if not DEBUG and not os.environ.get("DATABASE_URL"):
    raise ImproperlyConfigured(
        "DATABASE_URL must be configured outside development."
    )

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-cafe-pos-key"
    else:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY must be configured outside development.")

# Hosts
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get(
        "DJANGO_ALLOWED_HOSTS",
        "localhost,127.0.0.1"
    ).split(",")
    if host.strip()
]

RENDER_EXTERNAL_HOSTNAME = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)

CSRF_TRUSTED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]
if RENDER_EXTERNAL_HOSTNAME:
    CSRF_TRUSTED_ORIGINS.append(f"https://{RENDER_EXTERNAL_HOSTNAME}")
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(CSRF_TRUSTED_ORIGINS))

# Applications
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "cafe",
]

# Middleware
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "cafe.middleware.RestaurantContextMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "cafe.middleware.SubscriptionAccessMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "cafe.context_processors.cafe_brand",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Database
DATABASES = {
    "default": dj_database_url.config(
        default="postgresql:///cafe_pos" if DEBUG else "",
        conn_max_age=600,
    )
}
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Language and timezone
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kathmandu"
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

# Product photos go to Cloudinary when its keys are set (CLOUDINARY_URL on Render).
# Without them, photos are saved on the server's own disk instead of crashing the
# upload. On Render's free plan that disk is wiped on every deploy or restart, so set
# CLOUDINARY_URL there to keep photos.
# Clean up values pasted into Render with spaces, quotes or a line break.
for _name in ("CLOUDINARY_URL", "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"):
    if os.environ.get(_name):
        os.environ[_name] = "".join(os.environ[_name].split()).strip("\"'")
CLOUDINARY_CONFIGURED = bool(
    os.environ.get("CLOUDINARY_URL")
    or (
        os.environ.get("CLOUDINARY_CLOUD_NAME")
        and os.environ.get("CLOUDINARY_API_KEY")
        and os.environ.get("CLOUDINARY_API_SECRET")
    )
)
STORAGES = {
    "default": {
        "BACKEND": (
            "cloudinary_storage.storage.MediaCloudinaryStorage"
            if CLOUDINARY_CONFIGURED
            else "django.core.files.storage.FileSystemStorage"
        ),
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Media
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Default primary key
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Authentication
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

# Email
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "0") == "1"
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "0" if EMAIL_USE_SSL else "1") == "1"
if EMAIL_USE_SSL and EMAIL_USE_TLS:
    raise ImproperlyConfigured("Set only one of EMAIL_USE_SSL or EMAIL_USE_TLS.")
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "15"))
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
if RESEND_API_KEY:
    EMAIL_BACKEND = "cafe.email_backends.ResendEmailBackend"
else:
    EMAIL_BACKEND = os.environ.get(
        "EMAIL_BACKEND",
        "django.core.mail.backends.smtp.EmailBackend"
        if EMAIL_HOST
        else "django.core.mail.backends.console.EmailBackend",
    )
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL") or EMAIL_HOST_USER
if (RESEND_API_KEY or EMAIL_HOST) and not DEFAULT_FROM_EMAIL:
    raise ImproperlyConfigured("Set DEFAULT_FROM_EMAIL to a sender address verified with your provider.")
if EMAIL_BACKEND == "cafe.email_backends.ResendEmailBackend" and not RESEND_API_KEY:
    raise ImproperlyConfigured("RESEND_API_KEY is required for the Resend email backend.")

# Signup abuse throttling
REDIS_URL = os.environ.get("REDIS_URL")
if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
        }
    }

# Client IP detection for rate limiting (see cafe/ratelimit.py).
# Render sits behind Cloudflare, which sets True-Client-IP to the real visitor
# address; REMOTE_ADDR there is a proxy shared by every visitor.
CLIENT_IP_HEADER = os.environ.get(
    "CLIENT_IP_HEADER",
    "True-Client-IP" if RENDER_EXTERNAL_HOSTNAME else "",
).strip()
TRUSTED_PROXY_COUNT = int(os.environ.get("TRUSTED_PROXY_COUNT", "0"))
if TRUSTED_PROXY_COUNT < 0:
    raise ImproperlyConfigured("TRUSTED_PROXY_COUNT cannot be negative.")

# Sign-in throttling: failed attempts allowed per window before blocking.
LOGIN_FAILURE_LIMIT_PER_IP = int(os.environ.get("LOGIN_FAILURE_LIMIT_PER_IP", "20"))
LOGIN_FAILURE_LIMIT_PER_USERNAME = int(os.environ.get("LOGIN_FAILURE_LIMIT_PER_USERNAME", "5"))
LOGIN_FAILURE_WINDOW_SECONDS = int(os.environ.get("LOGIN_FAILURE_WINDOW_SECONDS", str(15 * 60)))

# Customer portal sign-in: "pin" (mobile number + 4-digit PIN, no SMS needed) or
# "otp" (mobile number + SMS one-time code; needs a working SMS_BACKEND).
PORTAL_LOGIN_METHOD = os.environ.get("PORTAL_LOGIN_METHOD", "pin").strip().lower()
if PORTAL_LOGIN_METHOD not in {"pin", "otp"}:
    raise ImproperlyConfigured("PORTAL_LOGIN_METHOD must be 'pin' or 'otp'.")
PIN_MAX_FAILURES = int(os.environ.get("PIN_MAX_FAILURES", "5"))
PIN_LOCK_SECONDS = int(os.environ.get("PIN_LOCK_SECONDS", str(15 * 60)))
PIN_MAX_FAILURES_PER_IP = int(os.environ.get("PIN_MAX_FAILURES_PER_IP", "30"))

# Customer portal SMS one-time codes (used when PORTAL_LOGIN_METHOD=otp).
# SMS_BACKEND: "sparrow" (Sparrow SMS, Nepal), "console" (writes codes to the log;
# development only) or "" (SMS sign-in switched off). Production never falls
# back to the console backend unless SMS_ALLOW_CONSOLE=1 is set deliberately.
SMS_BACKEND = os.environ.get("SMS_BACKEND", "console" if DEBUG else "").strip().lower()
SMS_ALLOW_CONSOLE = DEBUG or os.environ.get("SMS_ALLOW_CONSOLE", "0") == "1"
if SMS_BACKEND not in {"", "console", "sparrow"}:
    raise ImproperlyConfigured("SMS_BACKEND must be 'sparrow', 'console' or empty.")
SPARROW_SMS_TOKEN = os.environ.get("SPARROW_SMS_TOKEN", "")
SPARROW_SMS_FROM = os.environ.get("SPARROW_SMS_FROM", "")
SPARROW_SMS_URL = os.environ.get("SPARROW_SMS_URL", "https://api.sparrowsms.com/v2/sms/")
if SMS_BACKEND == "sparrow" and not (SPARROW_SMS_TOKEN and SPARROW_SMS_FROM):
    raise ImproperlyConfigured("SPARROW_SMS_TOKEN and SPARROW_SMS_FROM are required when SMS_BACKEND=sparrow.")
OTP_TTL_SECONDS = int(os.environ.get("OTP_TTL_SECONDS", "300"))
OTP_RESEND_SECONDS = int(os.environ.get("OTP_RESEND_SECONDS", "60"))
OTP_MAX_ATTEMPTS = int(os.environ.get("OTP_MAX_ATTEMPTS", "5"))
OTP_MAX_PER_MOBILE_PER_HOUR = int(os.environ.get("OTP_MAX_PER_MOBILE_PER_HOUR", "5"))
OTP_MAX_PER_IP_PER_HOUR = int(os.environ.get("OTP_MAX_PER_IP_PER_HOUR", "20"))
CUSTOMER_SESSION_SECONDS = int(os.environ.get("CUSTOMER_SESSION_SECONDS", str(30 * 24 * 3600)))

# Shown to cafe admins on the Subscription page: how to pay you by bank, Khalti or eSewa.
# Use "\n" for new lines, e.g. "Bank: NIC Asia, A/C 123...\nKhalti: 98XXXXXXXX".
SUBSCRIPTION_PAYMENT_INSTRUCTIONS = os.environ.get("SUBSCRIPTION_PAYMENT_INSTRUCTIONS", "").replace("\\n", "\n")

# Subscription billing
try:
    SUBSCRIPTION_PRICE = Decimal(os.environ.get("SUBSCRIPTION_PRICE", "1499.00"))
except InvalidOperation as exc:
    raise ImproperlyConfigured("SUBSCRIPTION_PRICE must be a valid decimal amount.") from exc
if SUBSCRIPTION_PRICE <= 0:
    raise ImproperlyConfigured("SUBSCRIPTION_PRICE must be greater than zero.")
SUBSCRIPTION_CURRENCY = os.environ.get("SUBSCRIPTION_CURRENCY", "NPR")
ESEWA_PRODUCT_CODE = os.environ.get("ESEWA_PRODUCT_CODE", "")
ESEWA_SECRET_KEY = os.environ.get("ESEWA_SECRET_KEY", "")
ESEWA_TEST_MODE = os.environ.get("ESEWA_TEST_MODE", "1" if DEBUG else "0") == "1"

# Logging (shows errors in Render logs)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}
# Show error messages in red (Bootstrap calls that style "danger").
from django.contrib.messages import constants as message_constants  # noqa: E402

MESSAGE_TAGS = {message_constants.ERROR: "danger"}
