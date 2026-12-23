"""Customer portal sign-in: mobile number + 4-digit PIN, or mobile number + SMS one-time code.

settings.PORTAL_LOGIN_METHOD chooses which one the portal offers ("pin" by
default, because it needs no paid SMS service).

Customers are not Django staff users: a signed-in customer is stored in the
session under CUSTOMER_SESSION_KEY together with the restaurant it belongs
to, so a customer can never reach staff pages and only ever sees their own
records in their own cafe.
"""

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import ratelimit
from .models import Customer, OTPVerification, normalize_mobile, pin_problem
from .sms import SMSDeliveryError, SMSNotConfigured, send_sms

CUSTOMER_SESSION_KEY = "portal_customer"
WRONG_PIN = "That mobile number and PIN do not match. If you joined at the counter, ask the staff to set your PIN."


def uses_pin():
    return getattr(settings, "PORTAL_LOGIN_METHOD", "pin") == "pin"


# --------------------------------------------------------------------------- PIN sign-in


def _pin_key(restaurant_id, mobile):
    return f"{restaurant_id}:{mobile}"


def authenticate_pin(request, restaurant, *, mobile, pin):
    """Return the customer for a correct mobile + PIN, else raise ValidationError.

    Wrong PINs are counted per mobile number (locked for PIN_LOCK_SECONDS after
    PIN_MAX_FAILURES) and per IP address. Unknown numbers and numbers without a
    PIN get the same answer as a wrong PIN, so numbers cannot be probed.
    Must be called inside restaurant_context(restaurant.pk).
    """
    mobile = normalize_mobile(mobile)
    if not mobile:
        raise ValidationError("Enter a valid 10-digit mobile number, e.g. 98XXXXXXXX.")
    ip = ratelimit.client_ip(request)
    key = _pin_key(restaurant.pk, mobile)
    minutes = max(settings.PIN_LOCK_SECONDS // 60, 1)
    if ratelimit.is_blocked("pin-mobile", key, settings.PIN_MAX_FAILURES):
        raise ValidationError(f"Too many wrong PINs for this number. Try again in {minutes} minutes or ask the staff.")
    if ratelimit.is_blocked("pin-ip", ip, settings.PIN_MAX_FAILURES_PER_IP):
        raise ValidationError("Too many wrong PINs from this connection. Try again later.")

    customer = Customer.objects.filter(mobile=mobile).first()
    pin = str(pin or "").strip()
    if customer is not None and customer.check_portal_pin(pin):
        ratelimit.reset("pin-mobile", key)
        return customer

    ratelimit.hit("pin-ip", ip, settings.PIN_MAX_FAILURES_PER_IP, window=settings.PIN_LOCK_SECONDS)
    ratelimit.hit("pin-mobile", key, settings.PIN_MAX_FAILURES, window=settings.PIN_LOCK_SECONDS)
    if ratelimit.is_blocked("pin-mobile", key, settings.PIN_MAX_FAILURES):
        raise ValidationError(f"Too many wrong PINs for this number. Try again in {minutes} minutes or ask the staff.")
    raise ValidationError(WRONG_PIN)


def set_pin(customer, pin):
    """Validate and save a new PIN for the customer, and lift any wrong-PIN lock."""
    problem = pin_problem(pin)
    if problem:
        raise ValidationError(problem)
    customer.set_portal_pin(str(pin).strip())
    customer.save(update_fields=["portal_pin"])
    if customer.mobile:
        ratelimit.reset("pin-mobile", _pin_key(customer.restaurant_id, customer.mobile))


def register_with_pin(*, name, mobile, pin):
    """Create a portal customer with a PIN. Raises ValidationError if the number is taken."""
    problem = pin_problem(pin)
    if problem:
        raise ValidationError(problem)
    customer = Customer(name=name, phone=mobile)
    customer.set_portal_pin(str(pin).strip())
    try:
        with transaction.atomic():
            customer.save()
    except IntegrityError as exc:
        raise ValidationError("This mobile number is already registered. Sign in instead.") from exc
    return customer


# --------------------------------------------------------------------------- SMS one-time codes


def _hash_code(code, salt):
    return hmac.new(settings.SECRET_KEY.encode(), f"{salt}:{code}".encode(), hashlib.sha256).hexdigest()


def _ip_hash(request):
    return hashlib.sha256(ratelimit.client_ip(request).encode()).hexdigest()


def request_code(request, restaurant, *, mobile, purpose, name="", cafe_name=""):
    """Create and send a one-time code. Raises ValidationError with a user-facing message.

    Must be called inside restaurant_context(restaurant.pk).
    """
    mobile = normalize_mobile(mobile)
    if not mobile:
        raise ValidationError("Enter a valid 10-digit mobile number, e.g. 98XXXXXXXX.")
    if ratelimit.hit("otp-ip", ratelimit.client_ip(request), settings.OTP_MAX_PER_IP_PER_HOUR):
        raise ValidationError("Too many code requests from this connection. Try again in an hour.")

    now = timezone.now()
    recent = OTPVerification.objects.filter(mobile=mobile, created_at__gte=now - timedelta(hours=1))
    latest = recent.order_by("-created_at").first()
    if latest and (now - latest.created_at).total_seconds() < settings.OTP_RESEND_SECONDS:
        wait = settings.OTP_RESEND_SECONDS - int((now - latest.created_at).total_seconds())
        raise ValidationError(f"Please wait {wait} seconds before asking for a new code.")
    if recent.count() >= settings.OTP_MAX_PER_MOBILE_PER_HOUR:
        raise ValidationError("Too many codes were sent to this number. Try again in an hour.")

    exists = Customer.objects.filter(mobile=mobile).exists()
    if purpose == OTPVerification.Purpose.REGISTER and exists:
        raise ValidationError("This mobile number is already registered. Sign in instead.")
    if purpose == OTPVerification.Purpose.LOGIN and not exists:
        # Nothing is sent, but the reply looks the same so numbers cannot be probed.
        return None

    code = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(8)
    # Older unused codes for this number stop working once a new one is issued.
    OTPVerification.objects.filter(mobile=mobile, purpose=purpose, consumed_at__isnull=True).update(consumed_at=now)
    otp = OTPVerification.objects.create(
        mobile=mobile,
        purpose=purpose,
        name=name[:120],
        code_hash=_hash_code(code, salt),
        salt=salt,
        expires_at=now + timedelta(seconds=settings.OTP_TTL_SECONDS),
        requested_ip_hash=_ip_hash(request),
    )
    minutes = max(settings.OTP_TTL_SECONDS // 60, 1)
    try:
        send_sms(mobile, f"{code} is your {cafe_name or 'cafe'} sign-in code. It expires in {minutes} minutes. Do not share it.")
    except SMSNotConfigured as exc:
        otp.consumed_at = now
        otp.save(update_fields=["consumed_at"])
        raise ValidationError("SMS sign-in is not available yet. Please ask the cafe staff.") from exc
    except SMSDeliveryError as exc:
        otp.consumed_at = now
        otp.save(update_fields=["consumed_at"])
        raise ValidationError(str(exc)) from exc
    return otp


def verify_code(*, mobile, purpose, code):
    """Check a code. Returns the OTPVerification on success, else raises ValidationError.

    The failed-attempt counter is committed before the error is raised, so
    wrong guesses always count.
    """
    otp, error = _check_code(mobile, purpose, code)
    if error:
        raise ValidationError(error)
    return otp


@transaction.atomic
def _check_code(mobile, purpose, code):
    mobile = normalize_mobile(mobile)
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    otp = (
        OTPVerification.objects.select_for_update()
        .filter(mobile=mobile, purpose=purpose, consumed_at__isnull=True)
        .order_by("-created_at")
        .first()
    )
    now = timezone.now()
    if not otp or otp.expires_at <= now:
        return None, "This code has expired. Ask for a new one."
    if otp.attempts >= settings.OTP_MAX_ATTEMPTS:
        otp.consumed_at = now
        otp.save(update_fields=["consumed_at"])
        return None, "Too many wrong codes. Ask for a new one."
    otp.attempts += 1
    if len(code) != 6 or not hmac.compare_digest(otp.code_hash, _hash_code(code, otp.salt)):
        remaining = settings.OTP_MAX_ATTEMPTS - otp.attempts
        if remaining <= 0:
            otp.consumed_at = now
        otp.save(update_fields=["attempts", "consumed_at"])
        if remaining <= 0:
            return None, "Too many wrong codes. Ask for a new one."
        return None, f"That code is not right. {remaining} attempt{'s' if remaining != 1 else ''} left."
    otp.consumed_at = now
    otp.save(update_fields=["attempts", "consumed_at"])
    return otp, None


def complete_registration(otp):
    """Create the customer for a verified registration code (or reuse one created meanwhile)."""
    try:
        with transaction.atomic():
            customer = Customer.objects.create(name=otp.name or "Customer", phone=otp.mobile)
    except IntegrityError:
        customer = Customer.objects.get(mobile=otp.mobile)
    return customer


def sign_in(request, customer, restaurant):
    """Start a customer portal session. The session key is rotated to prevent fixation."""
    request.session.cycle_key()
    request.session[CUSTOMER_SESSION_KEY] = {"customer_id": customer.pk, "restaurant_id": restaurant.pk}
    if not request.user.is_authenticated:
        request.session.set_expiry(settings.CUSTOMER_SESSION_SECONDS)
    now = timezone.now()
    customer.last_portal_login_at = now
    fields = ["last_portal_login_at"]
    if not customer.portal_joined_at:
        customer.portal_joined_at = now
        fields.append("portal_joined_at")
    customer.save(update_fields=fields)


def sign_out(request):
    request.session.pop(CUSTOMER_SESSION_KEY, None)
    request.session.cycle_key()


def current_customer(request, restaurant):
    """The signed-in customer for this restaurant, or None. Call inside its restaurant_context."""
    data = request.session.get(CUSTOMER_SESSION_KEY)
    if not isinstance(data, dict) or data.get("restaurant_id") != restaurant.pk:
        return None
    return Customer.objects.filter(pk=data.get("customer_id")).first()
