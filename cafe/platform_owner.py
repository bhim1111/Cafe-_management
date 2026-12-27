"""Platform-owner actions: set up cafes and switch them on or off.

There is no payment or trial: a cafe works until the platform owner
deactivates it. Every change runs in the cafe's tenant context inside a
transaction with the subscription row locked, and is written to
SubscriptionEvent so there is a record of who changed what.
"""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Restaurant, RestaurantSubscription, StaffProfile, SubscriptionEvent
from .tenant_context import restaurant_context


def _locked_subscription(restaurant_id, create=False):
    queryset = RestaurantSubscription.all_objects.select_for_update()
    subscription = queryset.filter(restaurant_id=restaurant_id).first()
    if subscription is None:
        if not create:
            raise ValidationError("This cafe has no subscription yet.")
        RestaurantSubscription.objects.get_or_create(
            restaurant_id=restaurant_id,
            defaults={"status": RestaurantSubscription.Status.ACTIVE},
        )
        subscription = queryset.get(restaurant_id=restaurant_id)
    return subscription


def _log(restaurant_id, kind, note, user):
    SubscriptionEvent.objects.create(restaurant_id=restaurant_id, kind=kind, note=note[:300], created_by=user)


def deactivate(restaurant_id, *, reason="", user=None):
    """Switch a cafe off: none of its staff can use the POS until it is activated again."""
    reason = reason.strip()
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        if subscription.suspended_at:
            raise ValidationError("This cafe is already deactivated.")
        subscription.suspended_at = timezone.now()
        subscription.suspension_reason = reason[:200]
        subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
        _log(restaurant_id, SubscriptionEvent.Kind.SUSPENDED, reason or "Deactivated.", user)
    return subscription


def reactivate(restaurant_id, *, note="", user=None):
    """Switch a deactivated cafe back on."""
    with restaurant_context(restaurant_id), transaction.atomic():
        subscription = _locked_subscription(restaurant_id, create=True)
        subscription.suspended_at = None
        subscription.suspension_reason = ""
        subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
        _log(restaurant_id, SubscriptionEvent.Kind.REACTIVATED, note.strip() or "Activated.", user)
    return subscription


def activate_cafe(restaurant_id, *, user=None):
    """Do what the signup email link does, for when email can't be delivered.

    Switches the cafe and its admin login(s) on. Safe to run more than once.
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
            defaults={"status": RestaurantSubscription.Status.ACTIVE},
        )
        if subscription.suspended_at:
            subscription.suspended_at = None
            subscription.suspension_reason = ""
            subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
            changed.append("switched back on")
        if not changed:
            return subscription, []
        _log(restaurant_id, SubscriptionEvent.Kind.ACTIVATED, "Activated without email: " + ", ".join(changed) + ".", user)
    return subscription, changed


def _validate_new_login(username, email, password):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password

    user_model = get_user_model()
    if user_model.objects.filter(username__iexact=username).exists():
        raise ValidationError(f'The username "{username}" is already taken.')
    if email and user_model.objects.filter(email__iexact=email).exists():
        raise ValidationError(f"An account with the email {email} already exists.")
    candidate = user_model(username=username, email=email)
    validate_password(password, user=candidate)


def create_cafe(*, name, username, password, email="", user=None):
    """Owner-led signup: create a cafe and its admin login in one step, ready to use."""
    from django.contrib.auth import get_user_model

    from .models import CafeSettings
    from .views import _create_restaurant_with_unique_slug

    name = " ".join(name.split())
    username = username.strip()
    email = email.strip()
    if len(name) < 2:
        raise ValidationError("Enter the cafe's name.")
    _validate_new_login(username, email, password)
    with transaction.atomic():
        restaurant = _create_restaurant_with_unique_slug(name)
        with restaurant_context(restaurant.pk):
            restaurant.is_active = True
            restaurant.save(update_fields=["is_active"])
            CafeSettings.objects.create(restaurant=restaurant, name=name)
            admin = get_user_model().objects.create_user(username=username, email=email, password=password)
            StaffProfile.objects.create(user=admin, role=StaffProfile.Role.ADMIN)
            RestaurantSubscription.objects.create(status=RestaurantSubscription.Status.ACTIVE)
            _log(
                restaurant.pk,
                SubscriptionEvent.Kind.ACTIVATED,
                f"Cafe created by owner with admin login '{username}'.",
                user,
            )
    return restaurant, admin


def add_cafe_admin(restaurant_id, *, username, password="", email="", user=None):
    """Give a cafe an admin login: link an existing unlinked account, or create a new one."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password

    user_model = get_user_model()
    username = username.strip()
    email = email.strip()
    existing = user_model.objects.filter(username__iexact=username).first()
    with restaurant_context(restaurant_id), transaction.atomic():
        restaurant = Restaurant.objects.select_for_update().get(pk=restaurant_id)
        if existing is not None:
            if existing.is_superuser:
                raise ValidationError("That is a platform owner account. Use a separate login for the cafe.")
            if StaffProfile.all_objects.filter(user=existing).exists():
                raise ValidationError(f'"{existing.username}" already belongs to a cafe.')
            account = user_model.objects.select_for_update().get(pk=existing.pk)
            fields = []
            if password:
                validate_password(password, user=account)
                account.set_password(password)
                fields.append("password")
            if email and not account.email:
                if user_model.objects.filter(email__iexact=email).exclude(pk=account.pk).exists():
                    raise ValidationError(f"An account with the email {email} already exists.")
                account.email = email
                fields.append("email")
            if not account.is_active:
                account.is_active = True
                fields.append("is_active")
            if fields:
                account.save(update_fields=fields)
            how = f"linked existing login '{account.username}'"
        else:
            if not password:
                raise ValidationError("Choose a password for the new login.")
            _validate_new_login(username, email, password)
            account = user_model.objects.create_user(username=username, email=email, password=password)
            how = f"created login '{account.username}'"
        StaffProfile.objects.create(user=account, role=StaffProfile.Role.ADMIN)
        _log(restaurant.pk, SubscriptionEvent.Kind.ACTIVATED, f"Admin account added: {how}.", user)
    return account


def delete_cafe(restaurant_id, *, confirm_name, user=None):
    """Delete a cafe for good: every record it owns, then its staff logins.

    Records are linked with PROTECT in places (an order item protects its
    product, a payment its order), so tables are emptied in passes until
    nothing of the cafe is left. It all runs in one transaction: if anything
    cannot be removed, nothing is.
    """
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from django.db.models import ProtectedError

    restaurant = Restaurant.objects.get(pk=restaurant_id)
    if confirm_name.strip() != restaurant.name:
        raise ValidationError("Type the cafe's name exactly as shown to confirm.")
    staff_user_ids = list(
        StaffProfile.all_objects.filter(restaurant_id=restaurant_id).values_list("user_id", flat=True)
    )
    owned = [
        (model, field.name)
        for model in apps.get_models()
        if model is not Restaurant
        for field in model._meta.get_fields()
        if field.is_relation and (field.many_to_one or field.one_to_one) and field.concrete
        and field.related_model is Restaurant
    ]
    with restaurant_context(restaurant_id), transaction.atomic():
        remaining = owned
        while remaining:
            blocked = []
            for model, field_name in remaining:
                rows = model._base_manager.filter(**{field_name: restaurant_id})
                try:
                    with transaction.atomic():
                        rows.delete()
                except ProtectedError:
                    blocked.append((model, field_name))
            if len(blocked) == len(remaining):
                names = ", ".join(sorted(str(model._meta.verbose_name_plural) for model, _ in blocked))
                raise ValidationError(f"Could not delete these records: {names}.")
            remaining = blocked
        restaurant.delete()
        # Staff logins belonged only to this cafe; never remove a platform owner account.
        get_user_model().objects.filter(pk__in=staff_user_ids, is_superuser=False).delete()
    return restaurant.name
