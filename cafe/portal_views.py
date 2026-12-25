"""Customer portal: mobile + PIN (or SMS code) sign-in, loyalty dashboard, rewards and order history.

Every view resolves the cafe from the URL slug and runs inside that cafe's
restaurant_context, so customers only ever see their own cafe's data, and
signed-in views only query rows that belong to the signed-in customer.
"""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from . import customer_auth, loyalty, ratelimit
from .forms import PortalJoinForm, PortalPinChangeForm, PortalProfileForm, QuickCustomerForm
from .models import (
    CafeSettings,
    Order,
    OTPVerification,
    PointsTransaction,
    Product,
    Restaurant,
    RewardClaim,
    RewardRedemption,
    StampTransaction,
    normalize_mobile,
)
from .sms import sms_available
from .tenant_context import restaurant_context

PENDING_KEY = "portal_pending_code"


@method_decorator(never_cache, name="dispatch")
class PortalView(View):
    """Base view: resolves the cafe, enters its tenant context and (optionally) requires sign-in."""

    login_required = True
    template_name = None

    def dispatch(self, request, slug, *args, **kwargs):
        self.restaurant = get_object_or_404(Restaurant, slug=slug, is_active=True)
        with restaurant_context(self.restaurant.pk):
            self.rules = loyalty.get_settings()
            if not self.rules.portal_enabled:
                raise Http404("This cafe's customer portal is not available.")
            self.cafe = CafeSettings.current()
            self.customer = customer_auth.current_customer(request, self.restaurant)
            if self.login_required and self.customer is None:
                return redirect(self.url("portal-login"))
            if not self.login_required and self.customer is not None and request.method == "GET":
                return redirect(self.url("portal-dashboard"))
            return super().dispatch(request, *args, **kwargs)

    def url(self, name, *args):
        return reverse(name, args=[self.restaurant.slug, *args])

    def render(self, request, context=None, status=200, template=None):
        base = {
            "restaurant": self.restaurant,
            "cafe": self.cafe,
            "rules": self.rules,
            "customer": self.customer,
            "portal_slug": self.restaurant.slug,
            "sms_ready": sms_available(),
            "uses_pin": customer_auth.uses_pin(),
        }
        base.update(context or {})
        return render(request, template or self.template_name, base, status=status)


# --------------------------------------------------------------------------- sign in / register


class PortalLoginView(PortalView):
    login_required = False
    template_name = "cafe/portal/login.html"

    def get(self, request):
        return self.render(request, {"mobile": ""})

    def post(self, request):
        mobile = request.POST.get("mobile", "")
        if customer_auth.uses_pin():
            try:
                customer = customer_auth.authenticate_pin(
                    request, self.restaurant, mobile=mobile, pin=request.POST.get("pin", "")
                )
            except ValidationError as exc:
                return self.render(request, {"mobile": mobile, "error": " ".join(exc.messages)}, status=400)
            customer_auth.sign_in(request, customer, self.restaurant)
            messages.success(request, f"Welcome back, {customer.name}!")
            return redirect(self.url("portal-dashboard"))
        try:
            customer_auth.request_code(
                request,
                self.restaurant,
                mobile=mobile,
                purpose=OTPVerification.Purpose.LOGIN,
                cafe_name=self.cafe.name,
            )
        except ValidationError as exc:
            return self.render(request, {"mobile": mobile, "error": " ".join(exc.messages)}, status=400)
        request.session[PENDING_KEY] = {
            "mobile": normalize_mobile(mobile),
            "purpose": OTPVerification.Purpose.LOGIN,
            "restaurant_id": self.restaurant.pk,
        }
        messages.info(request, "If this number is registered, we have sent it a 6-digit code.")
        return redirect(self.url("portal-verify"))


class PortalRegisterView(PortalView):
    login_required = False
    template_name = "cafe/portal/register.html"

    def form_class(self):
        return PortalJoinForm if customer_auth.uses_pin() else QuickCustomerForm

    def get(self, request):
        return self.render(request, {"form": self.form_class()()})

    def post(self, request):
        form = self.form_class()(request.POST)
        if not form.is_valid():
            return self.render(request, {"form": form}, status=400)
        if customer_auth.uses_pin():
            if ratelimit.hit("portal-join-ip", ratelimit.client_ip(request), 20):
                form.add_error(None, "Too many sign-ups from this connection. Try again later.")
                return self.render(request, {"form": form}, status=429)
            try:
                customer = customer_auth.register_with_pin(
                    name=form.cleaned_data["name"], mobile=form.cleaned_data["mobile"], pin=form.cleaned_data["pin"]
                )
            except ValidationError as exc:
                form.add_error(None, " ".join(exc.messages))
                return self.render(request, {"form": form}, status=400)
            customer_auth.sign_in(request, customer, self.restaurant)
            messages.success(request, f"Welcome to the rewards club, {customer.name}!")
            return redirect(self.url("portal-dashboard"))
        try:
            customer_auth.request_code(
                request,
                self.restaurant,
                mobile=form.cleaned_data["mobile"],
                purpose=OTPVerification.Purpose.REGISTER,
                name=form.cleaned_data["name"],
                cafe_name=self.cafe.name,
            )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return self.render(request, {"form": form}, status=400)
        request.session[PENDING_KEY] = {
            "mobile": form.cleaned_data["mobile"],
            "purpose": OTPVerification.Purpose.REGISTER,
            "name": form.cleaned_data["name"],
            "restaurant_id": self.restaurant.pk,
        }
        messages.info(request, "We have sent a 6-digit code to your phone.")
        return redirect(self.url("portal-verify"))


class PortalVerifyView(PortalView):
    login_required = False
    template_name = "cafe/portal/verify.html"

    def dispatch(self, request, slug, *args, **kwargs):
        if customer_auth.uses_pin():
            return redirect(reverse("portal-login", args=[slug]))
        return super().dispatch(request, slug, *args, **kwargs)

    def pending(self, request):
        data = request.session.get(PENDING_KEY)
        if not isinstance(data, dict) or data.get("restaurant_id") != self.restaurant.pk:
            return None
        return data

    def get(self, request):
        pending = self.pending(request)
        if not pending:
            return redirect(self.url("portal-login"))
        return self.render(request, {"pending": pending, "masked": "••••••" + pending["mobile"][-4:]})

    def post(self, request):
        pending = self.pending(request)
        if not pending:
            return redirect(self.url("portal-login"))
        context = {"pending": pending, "masked": "••••••" + pending["mobile"][-4:]}
        if request.POST.get("action") == "resend":
            try:
                customer_auth.request_code(
                    request,
                    self.restaurant,
                    mobile=pending["mobile"],
                    purpose=pending["purpose"],
                    name=pending.get("name", ""),
                    cafe_name=self.cafe.name,
                )
            except ValidationError as exc:
                return self.render(request, {**context, "error": " ".join(exc.messages)}, status=400)
            messages.info(request, "A new code is on its way.")
            return redirect(self.url("portal-verify"))

        if ratelimit.hit("otp-verify-ip", ratelimit.client_ip(request), 60):
            return self.render(
                request, {**context, "error": "Too many attempts from this connection. Try again later."}, status=429
            )
        try:
            otp = customer_auth.verify_code(
                mobile=pending["mobile"], purpose=pending["purpose"], code=request.POST.get("code", "")
            )
        except ValidationError as exc:
            return self.render(request, {**context, "error": " ".join(exc.messages)}, status=400)

        if otp.purpose == OTPVerification.Purpose.REGISTER:
            customer = customer_auth.complete_registration(otp)
        else:
            from .models import Customer

            customer = Customer.objects.filter(mobile=otp.mobile).first()
            if customer is None:
                return redirect(self.url("portal-register"))
        request.session.pop(PENDING_KEY, None)
        customer_auth.sign_in(request, customer, self.restaurant)
        messages.success(request, f"Welcome, {customer.name}!")
        return redirect(self.url("portal-dashboard"))


class PortalLogoutView(PortalView):
    login_required = False

    def post(self, request):
        customer_auth.sign_out(request)
        messages.info(request, "You have signed out.")
        return redirect(self.url("portal-login"))

    def get(self, request):
        return redirect(self.url("portal-dashboard"))


# --------------------------------------------------------------------------- signed-in pages


class PortalDashboardView(PortalView):
    template_name = "cafe/portal/dashboard.html"

    def get(self, request):
        customer = self.customer
        rewards = loyalty.available_rewards(customer)
        next_reward = next((reward for reward in rewards if not reward.enough_stamps), None)
        return self.render(
            request,
            {
                "active": "dashboard",
                "points_value": loyalty.discount_for_points(customer.available_loyalty_points, self.rules),
                "rewards": rewards,
                "unlocked_rewards": [reward for reward in rewards if reward.unlocked],
                "next_reward": next_reward,
                "on_hold_rewards": [reward for reward in rewards if reward.enough_stamps and reward.unavailable],
                "stamp_slots": _stamp_slots(customer, self.rules),
                "recent_points": customer.points_transactions.select_related("order")[:5],
                "recent_orders": Order.objects.filter(customer=customer).select_related("payment")[:5],
            },
        )


class PortalProfileView(PortalView):
    template_name = "cafe/portal/profile.html"

    def page(self, request, form=None, pin_form=None, status=200):
        return self.render(
            request,
            {
                "active": "profile",
                "form": form or PortalProfileForm(instance=self.customer),
                "pin_form": pin_form or PortalPinChangeForm(customer=self.customer),
            },
            status=status,
        )

    def get(self, request):
        return self.page(request)

    def post(self, request):
        if request.POST.get("action") == "pin":
            if not customer_auth.uses_pin():
                return redirect(self.url("portal-profile"))
            pin_form = PortalPinChangeForm(request.POST, customer=self.customer)
            if not pin_form.is_valid():
                return self.page(request, pin_form=pin_form, status=400)
            customer_auth.set_pin(self.customer, pin_form.cleaned_data["new_pin"])
            messages.success(request, "Your PIN is changed.")
            return redirect(self.url("portal-profile"))
        form = PortalProfileForm(request.POST, instance=self.customer)
        if not form.is_valid():
            return self.page(request, form=form, status=400)
        form.save()
        messages.success(request, "Your profile is saved.")
        return redirect(self.url("portal-profile"))


class PortalRewardsView(PortalView):
    template_name = "cafe/portal/rewards.html"

    def get(self, request):
        claims = list(self.customer.reward_claims.select_related("reward")[:6])
        open_by_reward = {claim.reward_id: claim for claim in claims if claim.is_open}
        rewards = loyalty.available_rewards(self.customer)
        for reward in rewards:
            reward.open_claim = open_by_reward.get(reward.pk)
        return self.render(
            request,
            {
                "active": "rewards",
                "rewards": rewards,
                "unlocked_rewards": loyalty.unlocked_rewards(self.customer),
                "example_item": next((r.items[0].name for r in rewards if r.items), ""),
                "points_value": loyalty.discount_for_points(self.customer.available_loyalty_points, self.rules),
                "redemptions": self.customer.reward_redemptions.select_related("reward", "order")[:20],
                "claims": claims,
                "has_open_claim": bool(open_by_reward),
            },
        )


class PortalRewardClaimView(PortalView):
    """The customer taps "Claim now": staff are alerted straight away."""

    def post(self, request):
        if ratelimit.hit("portal-claim", f"{self.restaurant.pk}:{self.customer.pk}", 12, 60 * 60):
            messages.error(request, "Too many claims in a short time. Please ask the staff at the counter.")
            return redirect(self.url("portal-rewards") + "#claims")
        try:
            claim = loyalty.create_claim(
                self.customer,
                reward_id=request.POST.get("reward_id"),
                product_id=request.POST.get("product_id"),
                note=request.POST.get("note", ""),
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(
                request,
                f"Claim sent! The staff have been told. Show code {claim.code} at the counter if they ask.",
            )
        return redirect(self.url("portal-rewards") + "#claims")


class PortalRewardClaimCancelView(PortalView):
    def post(self, request, pk):
        try:
            loyalty.cancel_claim(self.customer, pk)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, "Claim cancelled. Your stamps are still on your card.")
        return redirect(self.url("portal-rewards") + "#claims")


class PortalPointsView(PortalView):
    template_name = "cafe/portal/points.html"

    def get(self, request):
        page = Paginator(
            PointsTransaction.objects.filter(customer=self.customer).select_related("order"), 25
        ).get_page(request.GET.get("page"))
        return self.render(request, {"active": "points", "page_obj": page})


class PortalStampsView(PortalView):
    template_name = "cafe/portal/stamps.html"

    def get(self, request):
        page = Paginator(
            StampTransaction.objects.filter(customer=self.customer).select_related("order", "redemption"), 25
        ).get_page(request.GET.get("page"))
        return self.render(
            request,
            {
                "active": "stamps",
                "page_obj": page,
                "stamp_slots": _stamp_slots(self.customer, self.rules),
                "rewards": loyalty.available_rewards(self.customer),
                "unlocked_rewards": loyalty.unlocked_rewards(self.customer),
                "example_item": next(
                    (r.items[0].name for r in loyalty.available_rewards(self.customer) if r.items), ""
                ),
                "stamp_products": Product.objects.filter(earns_stamp=True, is_available=True).order_by("name"),
            },
        )


class PortalOrdersView(PortalView):
    template_name = "cafe/portal/orders.html"

    def get(self, request):
        page = Paginator(
            Order.objects.filter(customer=self.customer).select_related("payment").prefetch_related("items"), 15
        ).get_page(request.GET.get("page"))
        return self.render(request, {"active": "orders", "page_obj": page})


class PortalOrderDetailView(PortalView):
    template_name = "cafe/portal/order_detail.html"

    def get(self, request, pk):
        order = get_object_or_404(
            Order.objects.select_related("payment", "table").prefetch_related("items__addons", "refunds"),
            pk=pk,
            customer=self.customer,
        )
        return self.render(
            request,
            {
                "active": "orders",
                "order": order,
                "redemption": order.reward_redemptions.filter(status=RewardRedemption.Status.REDEEMED).first(),
            },
        )


def _stamp_slots(customer, rules):
    """The stamp card to draw. A full card stays full until the reward is claimed."""
    size = rules.stamp_card_size or 10
    available = customer.available_stamps
    card_full = available >= size
    filled = size if card_full else available
    return {
        "size": size,
        "filled": filled,
        "remaining": size - filled,
        "slots": [index < filled for index in range(size)],
        "card_full": card_full,
        "extra": available - size if card_full else 0,
        "total": available,
    }
