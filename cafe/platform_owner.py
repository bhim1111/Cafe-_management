"""Platform-owner (SaaS operator) actions on cafe subscriptions.

Every change runs in the cafe's tenant context inside a transaction with the
subscription row locked, and is written to SubscriptionEvent so there is a
record of who changed what.
"""

import calendar
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Restaurant, RestaurantSubscription, StaffProfile, SubscriptionEvent, SubscriptionPayment

TRIAL_DAYS = 14
from .tenant_context import restaurant_context


def add_months(value, months=1):
    """Add calendar months, keeping the day where possible (31 Jan + 1 month = 28/29 Feb)."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def next_period_start(subscription, now=None):
    """A new paid period starts at the later of now, the current paid end, or the trial end."""
    now = now or timezone.now()
    start = now
    if subscription.current_period_ends_at and subscription.current_period_ends_at > start:
        start = subscription.current_period_ends_at
    if subscription.status == RestaurantSubscription.Status.TRIAL:
        if subscription.trial_ends_at and subscription.trial_ends_at > start:
            start = subscription.trial_ends_at
    return start


def _locked_subscription(restaurant_id, create=False):
    queryset = RestaurantSubscription.all_objects.select_for_update()
    subscription = queryset.filter(restaurant_id=restaurant_id).first()
    if subscription is None:
        if not create:
            raise ValidationError("This cafe has no subscription yet.")
        RestaurantSubscription.objects.get_or_create(
            restaurant_id=restaurant_id,
            defaults={"status": RestaurantSubscription.Status.TRIAL, "trial_ends_at": timezone.now()},
        )
        subscription = queryset.get(restaurant_id=restaurant_id)
    return subscription


def _log(restaurant_id, kind, note, user):
    SubscriptionEvent.objects.create(restaurant_id=restaurant_id, kind=kind, note=note[:300], created_by=user)


def _paid_datetime(paid_on):
    if paid_on is None:
        return timezone.now()
    if isinstance(paid_on, datetime):
        return paid_on
    return timezone.make_aware(datetime.combine(paid_on, time(12, 0)))


def record_payment(restaurant_id, *, amount, months, method, reference="", paid_on=None, note="", user=None):
    """Record a payment received outside the eSewa checkout and extend the cafe's access."""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("The amount must be more than zero.")
    if not 1 <= int(months) <= 24:
        raise ValidationError("Choose between 1 and 24 months.")
    if method == SubscriptionPayment.Method.ESEWA_ONLINE:
        raise ValidationError("Online eSewa payments are recorded automatically.")
    restaurant = Restaurant.objects.get(pk=restaurant_id)
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        start = next_period_start(subscription)
        end = add_months(start, int(months))
        payment = SubscriptionPayment.objects.create(
            subscription=subscription,
            transaction_uuid=uuid.uuid4().hex,
            amount=amount,
            currency="NPR",
            status=SubscriptionPayment.Status.COMPLETE,
            gateway_reference=reference[:80],
            method=method,
            months=int(months),
            period_start=start,
            period_end=end,
            note=note[:200],
            recorded_by=user,
            paid_at=_paid_datetime(paid_on),
        )
        subscription.status = RestaurantSubscription.Status.ACTIVE
        subscription.current_period_ends_at = end
        subscription.save(update_fields=["status", "current_period_ends_at", "updated_at"])
        label = payment.get_method_display()
        _log(
            restaurant_id,
            SubscriptionEvent.Kind.PAYMENT,
            f"NPR {amount} by {label} for {months} month{'s' if int(months) != 1 else ''}"
            f"{f' (ref {reference})' if reference else ''}; access until {timezone.localtime(end):%d %b %Y}."
            f"{f' {note}' if note else ''}",
            user,
        )
    payment.restaurant_name = restaurant.name
    return payment


def void_payment(payment_id, *, reason, user=None):
    """Cancel a payment recorded by mistake and take back the time it added.

    Only the newest payment can be voided, so the periods never overlap wrongly.
    """
    if not reason.strip():
        raise ValidationError("Give a reason for voiding the payment.")
    payment = SubscriptionPayment.all_objects.get(pk=payment_id)
    with restaurant_context(payment.restaurant_id), transaction.atomic():
        subscription = _locked_subscription(payment.restaurant_id)
        payment = SubscriptionPayment.all_objects.select_for_update().get(pk=payment_id)
        if payment.status != SubscriptionPayment.Status.COMPLETE:
            raise ValidationError("Only completed payments can be voided.")
        if payment.period_end is None or subscription.current_period_ends_at != payment.period_end:
            raise ValidationError(
                "Only the newest payment can be voided. Void newer payments first, or set the end date by hand."
            )
        payment.status = SubscriptionPayment.Status.VOID
        payment.note = f"{payment.note} [voided: {reason.strip()}]".strip()[:200]
        payment.save(update_fields=["status", "note"])
        others = SubscriptionPayment.all_objects.filter(
            subscription=subscription, status=SubscriptionPayment.Status.COMPLETE
        ).exclude(pk=payment.pk)
        if others.exists():
            subscription.current_period_ends_at = payment.period_start
        else:
            subscription.status = RestaurantSubscription.Status.TRIAL
            subscription.current_period_ends_at = None
        subscription.save(update_fields=["status", "current_period_ends_at", "updated_at"])
        _log(
            payment.restaurant_id,
            SubscriptionEvent.Kind.PAYMENT_VOID,
            f"Voided NPR {payment.amount} ({payment.get_method_display()}): {reason.strip()}",
            user,
        )
    return payment


def extend_trial(restaurant_id, *, days, note="", user=None):
    if not 1 <= int(days) <= 90:
        raise ValidationError("Choose between 1 and 90 days.")
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        if subscription.status != RestaurantSubscription.Status.TRIAL:
            raise ValidationError("This cafe is not on a trial. Record a payment or set the end date instead.")
        base = max(subscription.trial_ends_at or timezone.now(), timezone.now())
        subscription.trial_ends_at = base + timedelta(days=int(days))
        subscription.save(update_fields=["trial_ends_at", "updated_at"])
        _log(
            restaurant_id,
            SubscriptionEvent.Kind.TRIAL_EXTENDED,
            f"Trial extended by {days} days to {timezone.localtime(subscription.trial_ends_at):%d %b %Y}. {note}".strip(),
            user,
        )
    return subscription


def set_access_end(restaurant_id, *, ends_on, note, user=None):
    """Correct the paid-until date by hand (for mistakes or goodwill)."""
    if not note.strip():
        raise ValidationError("Give a reason for changing the date.")
    ends_at = timezone.make_aware(datetime.combine(ends_on, time(23, 59)))
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        if subscription.status == RestaurantSubscription.Status.TRIAL:
            subscription.trial_ends_at = ends_at
            fields = ["trial_ends_at", "updated_at"]
        else:
            subscription.current_period_ends_at = ends_at
            fields = ["current_period_ends_at", "updated_at"]
        subscription.save(update_fields=fields)
        _log(
            restaurant_id,
            SubscriptionEvent.Kind.END_DATE_SET,
            f"{'Trial' if subscription.status == RestaurantSubscription.Status.TRIAL else 'Paid access'} "
            f"now ends {ends_on:%d %b %Y}. {note.strip()}",
            user,
        )
    return subscription


def suspend(restaurant_id, *, reason, user=None):
    if not reason.strip():
        raise ValidationError("Give a reason for suspending the cafe.")
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        subscription.suspended_at = timezone.now()
        subscription.suspension_reason = reason.strip()[:200]
        subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
        _log(restaurant_id, SubscriptionEvent.Kind.SUSPENDED, reason.strip(), user)
    return subscription


def reactivate(restaurant_id, *, note="", user=None):
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id)
        subscription.suspended_at = None
        subscription.suspension_reason = ""
        subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
        _log(restaurant_id, SubscriptionEvent.Kind.REACTIVATED, note.strip() or "Reactivated.", user)
    return subscription


def activate_cafe(restaurant_id, *, user=None):
    """Do what the signup email link does, for when email can't be delivered.

    Switches the cafe and its admin login(s) on and starts the free trial if
    there is no subscription yet. Safe to run more than once.
    """
    from django.contrib.auth import get_user_model

    with restaurant_context(restaurant_id), transaction.atomic():
        restaurant = Restaurant.objects.select_for_update().get(pk=restaurant_id)
        admin_ids = list(
            StaffProfile.all_objects.filter(restaurant_id=restaurant_id, role=StaffProfile.Role.ADMIN).values_list(
                "user_id", flat=True
            )
        )
        if not admin_ids:
            raise ValidationError("This cafe has no admin account, so it cannot be activated.")
        activated_users = get_user_model().objects.filter(pk__in=admin_ids, is_active=False).update(is_active=True)
        changed = []
        if not restaurant.is_active:
            restaurant.is_active = True
            restaurant.save(update_fields=["is_active"])
            changed.append("cafe switched on")
        if activated_users:
            changed.append(f"{activated_users} admin login{'s' if activated_users != 1 else ''} switched on")
        subscription, created = RestaurantSubscription.all_objects.get_or_create(
            restaurant_id=restaurant_id,
            defaults={
                "status": RestaurantSubscription.Status.TRIAL,
                "trial_ends_at": timezone.now() + timedelta(days=TRIAL_DAYS),
            },
        )
        if created:
            changed.append(f"{TRIAL_DAYS}-day trial started")
        if not changed:
            return subscription, []
        _log(restaurant_id, SubscriptionEvent.Kind.ACTIVATED, "Activated without email: " + ", ".join(changed) + ".", user)
    return subscription, changed
