"""Outgoing SMS for customer portal one-time codes."""

import json
import logging
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

logger = logging.getLogger(__name__)


class SMSNotConfigured(Exception):
    pass


class SMSDeliveryError(Exception):
    pass


def sms_available():
    backend = getattr(settings, "SMS_BACKEND", "")
    if backend == "console":
        return getattr(settings, "SMS_ALLOW_CONSOLE", False)
    return backend == "sparrow"


def send_sms(mobile, text):
    """Send one SMS to a 10-digit Nepali mobile number."""
    backend = getattr(settings, "SMS_BACKEND", "")
    if not sms_available():
        raise SMSNotConfigured("SMS sending is not configured.")
    if backend == "console":
        logger.warning("SMS (console backend, not sent) to %s: %s", mobile, text)
        return
    data = urlencode(
        {
            "token": settings.SPARROW_SMS_TOKEN,
            "from": settings.SPARROW_SMS_FROM,
            "to": mobile,
            "text": text,
        }
    ).encode()
    request = Request(settings.SPARROW_SMS_URL, data=data, method="POST")
    try:
        with urlopen(request, timeout=10) as response:  # noqa: S310 - fixed HTTPS URL from settings
            body = response.read(2000).decode("utf-8", "replace")
            status = response.status
    except (URLError, TimeoutError, OSError) as exc:
        logger.error("SMS delivery failed for %s: %s", mobile[-4:], exc)
        raise SMSDeliveryError("The SMS could not be sent. Please try again.") from exc
    if status != 200:
        logger.error("SMS gateway returned HTTP %s: %s", status, body[:200])
        raise SMSDeliveryError("The SMS could not be sent. Please try again.")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("response_code") not in (None, 200):
        logger.error("SMS gateway rejected the message: %s", body[:200])
        raise SMSDeliveryError("The SMS could not be sent. Please try again.")
