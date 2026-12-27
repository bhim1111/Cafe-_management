"""Owner console: the platform owner's view of every cafe, to set them up and switch them on or off.

Only Django superusers (the platform owner) can open these pages. They read
across all cafes with the unscoped `all_objects` managers and change a cafe's
access only through cafe.platform_owner. There is no payment or trial.
"""

from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Max, Q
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


class ReasonForm(_Form):
    reason = forms.CharField(max_length=200, required=False, label="Reason (optional)")


class CreateCafeForm(_Form):
    name = forms.CharField(max_length=120, label="Cafe name")
    username = forms.CharField(max_length=150, label="Owner's login username", help_text="The cafe owner signs in with this.")
    password = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(render_value=True, attrs={"autocomplete": "new-password"}),
        help_text="At least 8 characters. Give it to the owner; they can change it later.",
    )
    email = forms.EmailField(required=False, label="Owner's email (optional)")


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


def _state(restaurant, subscription):
    """One of: active, deactivated, unverified (signed up but never switched on)."""
    if subscription is None or not restaurant.is_active:
        return "unverified"
    if subscription.suspended_at:
        return "deactivated"
    return "active"


STATE_LABELS = {
    "active": ("Active", "success"),
    "deactivated": ("Deactivated", "danger"),
    "unverified": ("Not activated", "secondary"),
}


def _delete(request, restaurant, confirm_name):
    """Delete a cafe and all its records. Returns True when it was deleted."""
    try:
        name = platform_owner.delete_cafe(restaurant.pk, confirm_name=confirm_name, user=request.user)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return False
    if request.session.get("restaurant_id") == restaurant.pk:
        request.session.pop("restaurant_id", None)
    messages.success(request, f"{name} and all its records were deleted.")
    return True


def _switch(request, restaurant, action, reason=""):
    """Run an activate/deactivate action and add the message. Returns True when it worked."""
    try:
        if action == "deactivate":
            platform_owner.deactivate(restaurant.pk, reason=reason, user=request.user)
            messages.success(request, f"{restaurant.name} is deactivated. Its staff can no longer use the POS.")
        elif action == "activate":
            _, changed = platform_owner.activate_cafe(restaurant.pk, user=request.user)
            if changed:
                messages.success(request, f"{restaurant.name} is active: {', '.join(changed)}.")
            else:
                messages.info(request, f"{restaurant.name} was already active.")
        else:
            return False
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return True


# --------------------------------------------------------------------------- views


class OwnerDashboardView(OwnerRequiredMixin, View):
    template_name = "cafe/owner/dashboard.html"

    def get(self, request):
        now = timezone.now()
        subscriptions = {sub.restaurant_id: sub for sub in RestaurantSubscription.all_objects.all()}
        recent_orders = Order.all_objects.filter(created_at__gte=now - timedelta(days=30))
        activity = dict(
            recent_orders.values("restaurant_id").annotate(n=Count("id")).values_list("restaurant_id", "n")
        )
        last_order = dict(
            Order.all_objects.values("restaurant_id").annotate(last=Max("created_at")).values_list("restaurant_id", "last")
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
        if state_filter not in STATE_LABELS:
            state_filter = ""
        restaurants = Restaurant.objects.order_by("-created_at")
        if query:
            restaurants = restaurants.filter(
                Q(name__icontains=query)
                | Q(slug__icontains=query)
                | Q(staffprofile__user__email__icontains=query)
                | Q(staffprofile__user__username__icontains=query)
            ).distinct()

        counts = {key: 0 for key in STATE_LABELS}
        for restaurant in Restaurant.objects.all():
            counts[_state(restaurant, subscriptions.get(restaurant.pk))] += 1
        rows = []
        for restaurant in restaurants:
            subscription = subscriptions.get(restaurant.pk)
            state = _state(restaurant, subscription)
            if state_filter and state != state_filter:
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
                    "last_order": last_order.get(restaurant.pk),
                }
            )

        return render(
            request,
            self.template_name,
            {
                "rows": rows,
                "counts": counts,
                "total": sum(counts.values()),
                "orders_30d": recent_orders.count(),
                "query": query,
                "state_filter": state_filter,
            },
        )

    def post(self, request):
        """Quick switch from the list: activate or deactivate one cafe."""
        restaurant = get_object_or_404(Restaurant, pk=request.POST.get("restaurant", "") or 0)
        action = request.POST.get("action", "")
        if action == "delete":
            _delete(request, restaurant, request.POST.get("confirm_name", ""))
        elif not _switch(request, restaurant, action):
            messages.error(request, "Unknown action.")
        back = reverse("owner-dashboard")
        state = request.POST.get("state", "")
        if state in STATE_LABELS:
            back += f"?state={state}"
        return redirect(back)


class OwnerCafeView(OwnerRequiredMixin, View):
    template_name = "cafe/owner/cafe.html"
    actions = {
        "deactivate": ReasonForm,
        "add_admin": AddAdminForm,
    }

    def get(self, request, pk, forms_override=None, status=200):
        restaurant = get_object_or_404(Restaurant, pk=pk)
        now = timezone.now()
        subscription = RestaurantSubscription.all_objects.filter(restaurant=restaurant).first()
        state = _state(restaurant, subscription)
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
                "forms": forms_,
                "events": SubscriptionEvent.objects.filter(restaurant=restaurant).select_related("created_by")[:30],
                "staff": StaffProfile.all_objects.filter(restaurant=restaurant).select_related("user").order_by("role"),
                "stats": {
                    "orders_30d": orders.filter(created_at__gte=now - timedelta(days=30)).count(),
                    "orders_total": orders.count(),
                    "last_order": orders.aggregate(last=Max("created_at"))["last"],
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
        if action in {"activate", "reactivate"}:
            _switch(request, restaurant, "activate")
            return redirect("owner-cafe", pk=restaurant.pk)
        if action == "delete":
            if _delete(request, restaurant, request.POST.get("confirm_name", "")):
                return redirect("owner-dashboard")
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
        if action == "deactivate":
            _switch(request, restaurant, "deactivate", data["reason"])
            return redirect("owner-cafe", pk=restaurant.pk)
        try:
            account = platform_owner.add_cafe_admin(
                restaurant.pk,
                username=data["username"],
                password=data["password"],
                email=data["email"] or "",
                user=request.user,
            )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return self.get(request, pk, forms_override={action: form}, status=400)
        messages.success(
            request,
            f"{account.username} is now the admin of {restaurant.name}. "
            "Click Activate cafe now if the cafe isn't active yet.",
        )
        return redirect("owner-cafe", pk=restaurant.pk)


class OwnerCafeCreateView(OwnerRequiredMixin, View):
    """Set up a cafe yourself: cafe + admin login, ready to use, no email needed."""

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
                    user=request.user,
                )
            except ValidationError as exc:
                form.add_error(None, " ".join(exc.messages))
            else:
                messages.success(
                    request,
                    f"{restaurant.name} is ready to use. "
                    f"The owner signs in with username {admin.username}.",
                )
                return redirect("owner-cafe", pk=restaurant.pk)
        return render(request, self.template_name, {"form": form}, status=400)
