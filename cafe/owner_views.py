"""Owner console: the SaaS operator's view of every cafe, their subscriptions and payments.

Only Django superusers (the platform owner) can open these pages. They read
across all cafes with the unscoped `all_objects` managers and change
subscriptions only through cafe.platform_owner.
"""

from datetime import timedelta
from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Max, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from . import platform_owner
from .models import (
    Order,
    Restaurant,
    RestaurantSubscription,
    StaffProfile,
    SubscriptionEvent,
    SubscriptionPayment,
)


class OwnerRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_superuser:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


# --------------------------------------------------------------------------- forms


class _Form(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            css = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            field.widget.attrs.setdefault("class", css)


class RecordPaymentForm(_Form):
    MANUAL_METHODS = [
        choice for choice in SubscriptionPayment.Method.choices if choice[0] != SubscriptionPayment.Method.ESEWA_ONLINE
    ]
    months = forms.IntegerField(min_value=1, max_value=24, initial=1, label="Months paid for")
    amount = forms.DecimalField(min_value=Decimal("1"), max_digits=10, decimal_places=2, label="Amount received (NPR)")
    method = forms.ChoiceField(choices=MANUAL_METHODS, label="Paid by")
    reference = forms.CharField(max_length=80, required=False, label="Reference / transaction ID")
    paid_on = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), label="Date received")
    note = forms.CharField(max_length=200, required=False, label="Note (optional)")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["amount"].initial = settings.SUBSCRIPTION_PRICE
        self.fields["paid_on"].initial = timezone.localdate()

    def clean_paid_on(self):
        value = self.cleaned_data["paid_on"]
        if value > timezone.localdate():
            raise ValidationError("The date cannot be in the future.")
        return value


class ExtendTrialForm(_Form):
    days = forms.IntegerField(min_value=1, max_value=90, initial=7, label="Extra days")
    note = forms.CharField(max_length=200, required=False, label="Note (optional)")


class SetEndDateForm(_Form):
    ends_on = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), label="Access ends on")
    note = forms.CharField(max_length=200, label="Reason")


class ReasonForm(_Form):
    reason = forms.CharField(max_length=200, label="Reason")


class CreateCafeForm(_Form):
    name = forms.CharField(max_length=120, label="Cafe name")
    username = forms.CharField(max_length=150, label="Owner's login username", help_text="The cafe owner signs in with this.")
    password = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(render_value=True, attrs={"autocomplete": "new-password"}),
        help_text="At least 8 characters. Give it to the owner; they can change it later.",
    )
    email = forms.EmailField(required=False, label="Owner's email (optional)")
    trial_days = forms.IntegerField(min_value=1, max_value=90, initial=14, label="Free trial (days)")


class AddAdminForm(_Form):
    username = forms.CharField(
        max_length=150,
        label="Username",
        help_text="A new username, or an existing login that isn't linked to any cafe (e.g. one made in Django admin).",
    )
    password = forms.CharField(
        required=False,
        label="Password",
        widget=forms.PasswordInput(render_value=True, attrs={"autocomplete": "new-password"}),
        help_text="Required for a new login. For an existing login, leave empty to keep its password.",
    )
    email = forms.EmailField(required=False, label="Email (optional)")


# --------------------------------------------------------------------------- helpers


def _state(subscription, now):
    """One of: paid, grace, trial, trial_ending, expired, suspended, unverified."""
    if subscription is None:
        return "unverified"
    if subscription.suspended_at:
        return "suspended"
    if not subscription.has_access:
        return "expired"
    if subscription.status == RestaurantSubscription.Status.TRIAL:
        if subscription.trial_ends_at and subscription.trial_ends_at <= now + timedelta(days=3):
            return "trial_ending"
        return "trial"
    if subscription.current_period_ends_at and subscription.current_period_ends_at < now:
        return "grace"
    return "paid"


STATE_LABELS = {
    "paid": ("Paid", "success"),
    "grace": ("Overdue (grace)", "warning"),
    "trial": ("Trial", "info"),
    "trial_ending": ("Trial ending", "warning"),
    "expired": ("Expired", "danger"),
    "suspended": ("Suspended", "dark"),
    "unverified": ("Not verified", "secondary"),
}


def _month_start(value):
    return value.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _revenue(start=None, end=None):
    payments = SubscriptionPayment.all_objects.filter(status=SubscriptionPayment.Status.COMPLETE)
    if start is not None:
        payments = payments.filter(paid_at__gte=start)
    if end is not None:
        payments = payments.filter(paid_at__lt=end)
    return payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")


# --------------------------------------------------------------------------- views


class OwnerDashboardView(OwnerRequiredMixin, View):
    template_name = "cafe/owner/dashboard.html"

    def get(self, request):
        now = timezone.now()
        local_now = timezone.localtime(now)
        this_month = _month_start(local_now)
        last_month = _month_start(this_month - timedelta(days=1))
        subscriptions = {sub.restaurant_id: sub for sub in RestaurantSubscription.all_objects.all()}
        activity = dict(
            Order.all_objects.filter(created_at__gte=now - timedelta(days=30))
            .values("restaurant_id")
            .annotate(n=Count("id"))
            .values_list("restaurant_id", "n")
        )
        last_paid = dict(
            SubscriptionPayment.all_objects.filter(status=SubscriptionPayment.Status.COMPLETE)
            .values("restaurant_id")
            .annotate(last=Max("paid_at"))
            .values_list("restaurant_id", "last")
        )
        owners = {}
        for profile in (
            StaffProfile.all_objects.filter(role=StaffProfile.Role.ADMIN)
            .select_related("user")
            .order_by("restaurant_id", "pk")
        ):
            owners.setdefault(profile.restaurant_id, profile.user)

        query = request.GET.get("q", "").strip()
        state_filter = request.GET.get("state", "")
        restaurants = Restaurant.objects.order_by("-created_at")
        if query:
            restaurants = restaurants.filter(
                Q(name__icontains=query)
                | Q(slug__icontains=query)
                | Q(staffprofile__user__email__icontains=query)
                | Q(staffprofile__user__username__icontains=query)
            ).distinct()

        rows = []
        counts = {key: 0 for key in STATE_LABELS}
        for restaurant in Restaurant.objects.all():
            counts[_state(subscriptions.get(restaurant.pk), now)] += 1
        for restaurant in restaurants:
            subscription = subscriptions.get(restaurant.pk)
            state = _state(subscription, now)
            if state_filter == "attention" and state not in {"trial_ending", "grace", "expired"}:
                continue
            if state_filter and state_filter != "attention" and state != state_filter:
                continue
            label, tone = STATE_LABELS[state]
            rows.append(
                {
                    "restaurant": restaurant,
                    "subscription": subscription,
                    "state": state,
                    "label": label,
                    "tone": tone,
                    "owner": owners.get(restaurant.pk),
                    "orders_30d": activity.get(restaurant.pk, 0),
                    "last_paid": last_paid.get(restaurant.pk),
                    "access_ends": subscription.access_ends_at if subscription else None,
                }
            )

        paying = counts["paid"] + counts["grace"]
        return render(
            request,
            self.template_name,
            {
                "rows": rows,
                "counts": counts,
                "total": sum(counts.values()),
                "paying": paying,
                "attention": counts["trial_ending"] + counts["grace"] + counts["expired"],
                "revenue_this_month": _revenue(this_month),
                "revenue_last_month": _revenue(last_month, this_month),
                "revenue_all_time": _revenue(),
                "expected_monthly": settings.SUBSCRIPTION_PRICE * paying,
                "price": settings.SUBSCRIPTION_PRICE,
                "query": query,
                "state_filter": state_filter,
                "recent_payments": SubscriptionPayment.all_objects.filter(status=SubscriptionPayment.Status.COMPLETE)
                .select_related("restaurant", "recorded_by")
                .order_by("-paid_at")[:8],
                "this_month_label": f"{local_now:%B %Y}",
                "now": now,
            },
        )


class OwnerCafeView(OwnerRequiredMixin, View):
    template_name = "cafe/owner/cafe.html"
    actions = {
        "payment": RecordPaymentForm,
        "trial": ExtendTrialForm,
        "end_date": SetEndDateForm,
        "suspend": ReasonForm,
        "void": ReasonForm,
        "add_admin": AddAdminForm,
    }

    def get(self, request, pk, forms_override=None, status=200):
        restaurant = get_object_or_404(Restaurant, pk=pk)
        now = timezone.now()
        subscription = RestaurantSubscription.all_objects.filter(restaurant=restaurant).first()
        state = _state(subscription, now)
        payments = SubscriptionPayment.all_objects.filter(restaurant=restaurant).select_related("recorded_by")
        newest = payments.filter(status=SubscriptionPayment.Status.COMPLETE).order_by("-created_at").first()
        forms_ = {key: form() for key, form in self.actions.items()}
        forms_.update(forms_override or {})
        orders = Order.all_objects.filter(restaurant=restaurant)
        return render(
            request,
            self.template_name,
            {
                "restaurant": restaurant,
                "subscription": subscription,
                "state": state,
                "state_label": STATE_LABELS[state],
                "staff": StaffProfile.all_objects.filter(restaurant=restaurant).select_related("user").order_by("role"),
                "payments": payments[:30],
                "voidable_id": newest.pk
                if newest and subscription and newest.period_end
                and newest.period_end == subscription.current_period_ends_at
                else None,
                "events": SubscriptionEvent.objects.filter(restaurant=restaurant).select_related("created_by")[:30],
                "forms": forms_,
                "stats": {
                    "orders_total": orders.count(),
                    "orders_30d": orders.filter(created_at__gte=now - timedelta(days=30)).count(),
                    "last_order": orders.aggregate(last=Max("created_at"))["last"],
                    "paid_total": payments.filter(status=SubscriptionPayment.Status.COMPLETE).aggregate(
                        total=Sum("amount")
                    )["total"]
                    or Decimal("0"),
                },
                "portal_url": request.build_absolute_uri(reverse("portal-login", args=[restaurant.slug])),
                "can_open_workspace": not StaffProfile.all_objects.filter(user=request.user).exists(),
                "has_admin": StaffProfile.all_objects.filter(
                    restaurant=restaurant, role=StaffProfile.Role.ADMIN
                ).exists(),
                "needs_activation": not restaurant.is_active
                or subscription is None
                or StaffProfile.all_objects.filter(
                    restaurant=restaurant, role=StaffProfile.Role.ADMIN, user__is_active=False
                ).exists(),
            },
            status=status,
        )

    def post(self, request, pk):
        restaurant = get_object_or_404(Restaurant, pk=pk)
        action = request.POST.get("action", "")
        if action == "reactivate":
            try:
                platform_owner.reactivate(restaurant.pk, user=request.user)
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
            else:
                messages.success(request, f"{restaurant.name} is active again.")
            return redirect("owner-cafe", pk=restaurant.pk)
        if action == "activate":
            try:
                _, changed = platform_owner.activate_cafe(restaurant.pk, user=request.user)
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
            else:
                if changed:
                    messages.success(request, f"{restaurant.name} is activated: {', '.join(changed)}.")
                else:
                    messages.info(request, f"{restaurant.name} was already active.")
            return redirect("owner-cafe", pk=restaurant.pk)
        if action == "open":
            if StaffProfile.all_objects.filter(user=request.user).exists():
                raise PermissionDenied
            request.session["restaurant_id"] = restaurant.pk
            messages.info(request, f"You are now viewing {restaurant.name}.")
            return redirect("dashboard")
        form_class = self.actions.get(action)
        if form_class is None:
            messages.error(request, "Unknown action.")
            return redirect("owner-cafe", pk=restaurant.pk)
        form = form_class(request.POST)
        if not form.is_valid():
            return self.get(request, pk, forms_override={action: form}, status=400)
        data = form.cleaned_data
        try:
            if action == "payment":
                payment = platform_owner.record_payment(
                    restaurant.pk,
                    amount=data["amount"],
                    months=data["months"],
                    method=data["method"],
                    reference=data["reference"],
                    paid_on=data["paid_on"],
                    note=data["note"],
                    user=request.user,
                )
                message = (
                    f"Recorded NPR {payment.amount}. {restaurant.name} has access until "
                    f"{timezone.localtime(payment.period_end):%d %b %Y}."
                )
            elif action == "trial":
                subscription = platform_owner.extend_trial(
                    restaurant.pk, days=data["days"], note=data["note"], user=request.user
                )
                message = f"Trial extended to {timezone.localtime(subscription.trial_ends_at):%d %b %Y}."
            elif action == "end_date":
                platform_owner.set_access_end(
                    restaurant.pk, ends_on=data["ends_on"], note=data["note"], user=request.user
                )
                message = f"Access now ends on {data['ends_on']:%d %b %Y}."
            elif action == "suspend":
                platform_owner.suspend(restaurant.pk, reason=data["reason"], user=request.user)
                message = f"{restaurant.name} is suspended. Its staff can no longer use the POS."
            elif action == "add_admin":
                account = platform_owner.add_cafe_admin(
                    restaurant.pk,
                    username=data["username"],
                    password=data["password"],
                    email=data["email"] or "",
                    user=request.user,
                )
                message = (
                    f"{account.username} is now the admin of {restaurant.name}. "
                    "Click Activate cafe now if the cafe isn't active yet."
                )
            else:  # void
                payment_id = request.POST.get("payment_id", "")
                if not SubscriptionPayment.all_objects.filter(pk=payment_id, restaurant=restaurant).exists():
                    raise ValidationError("Payment not found for this cafe.")
                platform_owner.void_payment(int(payment_id), reason=data["reason"], user=request.user)
                message = "Payment voided and its time taken back."
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return self.get(request, pk, forms_override={action: form}, status=400)
        messages.success(request, message)
        return redirect("owner-cafe", pk=restaurant.pk)


class OwnerCafeCreateView(OwnerRequiredMixin, View):
    """Set up a cafe yourself: cafe + admin login + free trial, no email needed."""

    template_name = "cafe/owner/cafe_new.html"

    def get(self, request):
        return render(request, self.template_name, {"form": CreateCafeForm()})

    def post(self, request):
        form = CreateCafeForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                restaurant, admin = platform_owner.create_cafe(
                    name=data["name"],
                    username=data["username"],
                    password=data["password"],
                    email=data["email"] or "",
                    trial_days=data["trial_days"],
                    user=request.user,
                )
            except ValidationError as exc:
                form.add_error(None, " ".join(exc.messages))
            else:
                messages.success(
                    request,
                    f"{restaurant.name} is ready with a {data['trial_days']}-day free trial. "
                    f"The owner signs in with username {admin.username}.",
                )
                return redirect("owner-cafe", pk=restaurant.pk)
        return render(request, self.template_name, {"form": form}, status=400)
