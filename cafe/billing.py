import base64
import binascii
import calendar
import hashlib
import hmac
import json
import uuid
from decimal import Decimal, InvalidOperation
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import RestaurantSubscription, StaffProfile, SubscriptionPayment
from .tenant_context import get_current_restaurant_id, restaurant_context


class EsewaVerificationError(ValueError):
    pass


class EsewaUnavailableError(Exception):
    pass


def _esewa_endpoints():
    if settings.ESEWA_TEST_MODE:
        return (
            "https://rc-epay.esewa.com.np/api/epay/main/v2/form",
            "https://rc.esewa.com.np/api/epay/transaction/status/",
        )
    return (
        "https://epay.esewa.com.np/api/epay/main/v2/form",
        "https://esewa.com.np/api/epay/transaction/status/",
    )


def _signature(secret, fields):
    message = ",".join(f"{name}={fields[name]}" for name in fields)
    digest = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _decode_esewa_response(encoded_data):
    try:
        response = json.loads(base64.b64decode(encoded_data, validate=True).decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
        raise EsewaVerificationError("Invalid payment response.") from exc

    if not isinstance(response, dict):
        raise EsewaVerificationError("Invalid payment response.")

    signed_names = response.get("signed_field_names", "")
    names = signed_names.split(",") if isinstance(signed_names, str) else []
    required = {"status", "total_amount", "transaction_uuid", "product_code"}
    if not required.issubset(names) or any(name not in response for name in names):
        raise EsewaVerificationError("Payment response is missing signed fields.")

    expected_signature = _signature(settings.ESEWA_SECRET_KEY, {name: response[name] for name in names})
    if not hmac.compare_digest(str(response.get("signature", "")), expected_signature):
        raise EsewaVerificationError("Payment response signature is invalid.")
    return response


def _decimal_amount(value):
    try:
        return Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise EsewaVerificationError("Payment amount is invalid.") from exc


def _verify_transaction_status(payment):
    _, status_url = _esewa_endpoints()
    query = urlencode(
        {
            "product_code": settings.ESEWA_PRODUCT_CODE,
            "total_amount": format(payment.amount, ".2f"),
            "transaction_uuid": payment.transaction_uuid,
        }
    )
    request = Request(f"{status_url}?{query}", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EsewaUnavailableError("Could not verify the payment with eSewa.") from exc

    if (
        not isinstance(result, dict)
        or result.get("status") != "COMPLETE"
        or result.get("product_code") != settings.ESEWA_PRODUCT_CODE
        or result.get("transaction_uuid") != payment.transaction_uuid
        or _decimal_amount(result.get("total_amount")) != payment.amount
    ):
        raise EsewaVerificationError("eSewa did not confirm this payment.")


def _add_calendar_month(value):
    month = value.month % 12 + 1
    year = value.year + (value.month == 12)
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _activate_payment(payment_id, payload, restaurant_id):
    with restaurant_context(restaurant_id), transaction.atomic():
        payment = SubscriptionPayment.all_objects.select_for_update().get(pk=payment_id)
        if payment.status == SubscriptionPayment.Status.COMPLETE:
            return

        subscription = RestaurantSubscription.all_objects.select_for_update().get(
            pk=payment.subscription_id
        )
        now = timezone.now()
        start = now
        if subscription.current_period_ends_at and subscription.current_period_ends_at > start:
            start = subscription.current_period_ends_at
        if subscription.status == RestaurantSubscription.Status.TRIAL:
            if subscription.trial_ends_at and subscription.trial_ends_at > start:
                start = subscription.trial_ends_at

        payment.status = SubscriptionPayment.Status.COMPLETE
        payment.gateway_reference = str(
            payload.get("transaction_code") or payload.get("ref_id") or ""
        )[:80]
        payment.paid_at = now
        payment.save(update_fields=["status", "gateway_reference", "paid_at"])

        subscription.status = RestaurantSubscription.Status.ACTIVE
        subscription.current_period_ends_at = _add_calendar_month(start)
        subscription.save(update_fields=["status", "current_period_ends_at", "updated_at"])


def _get_current_subscription():
    restaurant_id = get_current_restaurant_id()
    if restaurant_id is None:
        return None
    return RestaurantSubscription.objects.filter(restaurant_id=restaurant_id).first()


@login_required
def subscription_page(request):
    profile = StaffProfile.objects.filter(user_id=request.user.pk).first()
    can_manage_subscription = request.user.is_superuser or (
        profile is not None and profile.role == StaffProfile.Role.ADMIN
    )
    if not can_manage_subscription and profile is None:
        raise PermissionDenied

    subscription = _get_current_subscription()
    if subscription is None:
        if not can_manage_subscription:
            raise PermissionDenied
        return HttpResponse("Subscription workspace not found.", status=404)
    if not can_manage_subscription and subscription.has_access:
        raise PermissionDenied

    payments = (
        SubscriptionPayment.objects.filter(subscription=subscription)[:10]
        if can_manage_subscription
        else SubscriptionPayment.objects.none()
    )
    return render(
        request,
        "cafe/subscription.html",
        {
            "subscription": subscription,
            "payments": payments,
            "can_manage_subscription": can_manage_subscription,
            "monthly_price": settings.SUBSCRIPTION_PRICE,
            "currency": settings.SUBSCRIPTION_CURRENCY,
            "gateway_configured": bool(settings.ESEWA_PRODUCT_CODE and settings.ESEWA_SECRET_KEY),
        },
    )


@login_required
@require_POST
def subscription_checkout(request):
    profile = StaffProfile.objects.filter(user_id=request.user.pk).first()
    if not request.user.is_superuser and (
        not profile or profile.role != StaffProfile.Role.ADMIN
    ):
        raise PermissionDenied

    subscription = _get_current_subscription()
    if subscription is None:
        return HttpResponse("Subscription workspace not found.", status=404)
    if not settings.ESEWA_PRODUCT_CODE or not settings.ESEWA_SECRET_KEY:
        messages.error(request, "eSewa checkout is not configured for this site yet.")
        return redirect("subscription")

    transaction_uuid = uuid.uuid4().hex
    payment = SubscriptionPayment.objects.create(
        subscription=subscription,
        transaction_uuid=transaction_uuid,
        amount=settings.SUBSCRIPTION_PRICE,
        currency=settings.SUBSCRIPTION_CURRENCY,
    )
    success_url = request.build_absolute_uri(reverse("esewa-success"))
    failure_url = request.build_absolute_uri(reverse("esewa-failure"))
    fields = {
        "amount": format(payment.amount, ".2f"),
        "tax_amount": "0",
        "total_amount": format(payment.amount, ".2f"),
        "transaction_uuid": payment.transaction_uuid,
        "product_code": settings.ESEWA_PRODUCT_CODE,
        "product_service_charge": "0",
        "product_delivery_charge": "0",
        "success_url": success_url,
        "failure_url": failure_url,
        "signed_field_names": "total_amount,transaction_uuid,product_code",
    }
    fields["signature"] = _signature(
        settings.ESEWA_SECRET_KEY,
        {
            "total_amount": fields["total_amount"],
            "transaction_uuid": fields["transaction_uuid"],
            "product_code": fields["product_code"],
        },
    )
    payment_url, _ = _esewa_endpoints()
    return render(
        request,
        "cafe/esewa_checkout.html",
        {"payment_url": payment_url, "fields": fields},
    )


def esewa_success(request):
    if not settings.ESEWA_PRODUCT_CODE or not settings.ESEWA_SECRET_KEY:
        return HttpResponse("Payment verification is not configured.", status=503)
    try:
        payload = _decode_esewa_response(request.GET.get("data", ""))
        if (
            payload.get("status") != "COMPLETE"
            or payload.get("product_code") != settings.ESEWA_PRODUCT_CODE
        ):
            raise EsewaVerificationError("Payment was not completed.")
        payment = get_object_or_404(
            SubscriptionPayment.all_objects.select_related("subscription"),
            transaction_uuid=payload.get("transaction_uuid"),
        )
        if _decimal_amount(payload.get("total_amount")) != payment.amount:
            raise EsewaVerificationError("Payment amount does not match.")
        if payment.status != SubscriptionPayment.Status.COMPLETE:
            _verify_transaction_status(payment)
            _activate_payment(payment.pk, payload, payment.restaurant_id)
    except EsewaUnavailableError:
        return HttpResponse("Payment received but could not yet be verified. Please retry.", status=503)
    except EsewaVerificationError:
        return HttpResponseBadRequest("Payment could not be verified.")

    if request.user.is_authenticated:
        messages.success(request, "eSewa payment verified. Your restaurant subscription is active.")
        return redirect("subscription")
    return redirect("login")


def esewa_failure(request):
    if request.user.is_authenticated:
        messages.warning(request, "The eSewa payment was not completed. No subscription time was added.")
        return redirect("subscription")
    return redirect("login")
