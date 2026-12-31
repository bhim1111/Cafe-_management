"""Staff-side loyalty: POS customer lookup/registration, admin settings, reports and refunds."""

import base64
import json

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import CreateView, TemplateView, UpdateView

from . import customer_auth, loyalty
from .forms import LoyaltyAdjustmentForm, LoyaltySettingsForm, QuickCustomerForm, RewardForm
from .models import (
    Customer,
    Order,
    PointsTransaction,
    Product,
    Refund,
    Restaurant,
    Reward,
    RewardClaim,
    RewardRedemption,
    StampTransaction,
    normalize_mobile,
    pin_problem,
)
from .refunds import can_refund, create_refund, refundable_items, refunded_amount
from .views import AdminOnlyMixin, CafeRoleRequiredMixin, ManagerRequiredMixin, SafeDeleteView, qr_code_svg


def portal_link(request):
    """The customer portal address of the current cafe, and a QR code image that opens it."""
    from .tenant_context import get_current_restaurant_id

    slug = Restaurant.objects.get(pk=get_current_restaurant_id()).slug
    url = request.build_absolute_uri(reverse("portal-login", args=[slug]))
    image = base64.b64encode(qr_code_svg(url)).decode()
    return {"portal_url": url, "portal_qr": f"data:image/svg+xml;base64,{image}"}

POS_CUSTOMER_ROLES = ("admin", "manager", "cashier")


def customer_payload(customer, rules=None):
    rules = rules or loyalty.get_settings()
    points = customer.available_loyalty_points
    rewards = loyalty.available_rewards(customer) if rules.stamps_enabled else []
    return {
        "id": customer.pk,
        "name": customer.name,
        "mobile": customer.mobile or customer.phone,
        "points": points,
        "points_value": str(loyalty.discount_for_points(points, rules)),
        "stamps": customer.available_stamps,
        "lifetime_points": customer.lifetime_points_earned,
        "tier": customer.membership_tier,
        "has_pin": customer.has_portal_pin,
        "credit_enabled": customer.allows_credit,
        "credit_available": str(customer.available_credit),
        "credit_balance": str(customer.credit_balance),
        "rewards": [
            {
                "id": reward.pk,
                "name": reward.name,
                "stamps_required": reward.stamps_required,
                "unlocked": reward.unlocked,
                "enough_stamps": reward.enough_stamps,
                "product_ids": [product.pk for product in reward.items],
                "item_names": [product.name for product in reward.items],
            }
            for reward in rewards
        ],
    }


# --------------------------------------------------------------------------- POS


class POSCustomerSearchView(CafeRoleRequiredMixin, View):
    allowed_roles = POS_CUSTOMER_ROLES

    def get(self, request):
        query = request.GET.get("q", "").strip()[:40]
        if len(query) < 2:
            return JsonResponse({"results": []})
        mobile = normalize_mobile(query)
        digits = "".join(ch for ch in query if ch.isdigit())
        filters = Q(name__icontains=query)
        if mobile:
            filters |= Q(mobile=mobile)
        elif len(digits) >= 3:
            filters |= Q(mobile__contains=digits) | Q(phone__contains=digits)
        customers = Customer.objects.filter(filters).order_by("name")[:8]
        rules = loyalty.get_settings()
        return JsonResponse({"results": [customer_payload(customer, rules) for customer in customers]})


class POSCustomerLoyaltyView(CafeRoleRequiredMixin, View):
    allowed_roles = POS_CUSTOMER_ROLES

    def get(self, request, pk):
        customer = get_object_or_404(Customer, pk=pk)
        return JsonResponse(customer_payload(customer))


class POSCustomerRegisterView(CafeRoleRequiredMixin, View):
    allowed_roles = POS_CUSTOMER_ROLES

    def post(self, request):
        try:
            payload = json.loads(request.body or "{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return JsonResponse({"error": "Invalid request."}, status=400)
        form = QuickCustomerForm({"name": payload.get("name", ""), "mobile": payload.get("mobile", "")})
        if not form.is_valid():
            errors = [error for field_errors in form.errors.values() for error in field_errors]
            return JsonResponse({"error": " ".join(errors)}, status=400)
        pin = str(payload.get("pin") or "").strip()
        if pin and pin_problem(pin):
            return JsonResponse({"error": pin_problem(pin)}, status=400)
        customer = Customer(name=form.cleaned_data["name"], phone=form.cleaned_data["mobile"])
        if pin:
            customer.set_portal_pin(pin)
        try:
            with transaction.atomic():
                customer.save()
        except IntegrityError:
            return JsonResponse({"error": "This mobile number is already registered."}, status=400)
        return JsonResponse({"customer": customer_payload(customer)}, status=201)


class POSCustomerPinView(CafeRoleRequiredMixin, View):
    """Set or reset a customer's portal PIN at the counter (the customer is present)."""

    allowed_roles = POS_CUSTOMER_ROLES

    def post(self, request, pk):
        customer = get_object_or_404(Customer, pk=pk)
        try:
            payload = json.loads(request.body or "{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return JsonResponse({"error": "Invalid request."}, status=400)
        if not customer.mobile:
            return JsonResponse({"error": "Add a valid mobile number for this customer first."}, status=400)
        try:
            customer_auth.set_pin(customer, payload.get("pin", ""))
        except ValidationError as exc:
            return JsonResponse({"error": " ".join(exc.messages)}, status=400)
        return JsonResponse({"customer": customer_payload(customer)})


# --------------------------------------------------------------------------- admin


class LoyaltyDashboardView(AdminOnlyMixin, TemplateView):
    template_name = "cafe/loyalty_dashboard.html"

    @staticmethod
    def stamp_setup(rules):
        """What still blocks the stamp card from working, in the order an admin should fix it."""
        stamp_products = Product.objects.filter(earns_stamp=True).count()
        active_rewards = (
            Reward.objects.filter(is_active=True, products__is_available=True).distinct().count()
        )
        empty_rewards = list(
            Reward.objects.filter(is_active=True).exclude(products__is_available=True).values_list("name", flat=True)
        )
        first_empty = Reward.objects.filter(is_active=True).exclude(products__is_available=True).first()
        steps = [
            {"done": rules.is_enabled, "text": "Loyalty programme switched on", "url": reverse("loyalty-settings")},
            {"done": rules.stamps_enabled, "text": "Stamps switched on", "url": reverse("loyalty-settings")},
            {
                "done": stamp_products > 0,
                "text": f"Products that earn a stamp ({stamp_products} chosen)",
                "url": reverse("loyalty-settings"),
            },
            {
                "done": active_rewards > 0,
                "text": f"An active stamp reward with at least one free item, e.g. 10 stamps = Free Coffee "
                f"({active_rewards} ready)",
                "url": reverse("reward-edit", args=[first_empty.pk]) if first_empty else reverse("reward-add"),
            },
        ]
        for name in empty_rewards:
            reward = Reward.objects.filter(name=name).first()
            steps.append(
                {
                    "done": False,
                    "text": f"Reward \u201c{name}\u201d has no free item on the menu, so nobody can claim it. "
                    "Tick at least one available product",
                    "url": reverse("reward-edit", args=[reward.pk]) if reward else reverse("loyalty-settings"),
                }
            )
        return {"steps": steps, "ready": all(step["done"] for step in steps)}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rules = loyalty.get_settings()
        points = PointsTransaction.objects.aggregate(
            issued=Sum("points", filter=Q(kind__in=["earn", "opening"]) | Q(kind="adjustment", points__gt=0)),
            redeemed=Sum("points", filter=Q(kind="redeem")),
            returned=Sum("points", filter=Q(kind="redeem_reversal")),
            reversed=Sum("points", filter=Q(kind="earn_reversal")),
        )
        stamps = StampTransaction.objects.aggregate(issued=Sum("stamps", filter=Q(kind="earn")))
        query = self.request.GET.get("q", "").strip()
        customers = Customer.objects.all()
        if query:
            mobile = normalize_mobile(query)
            customers = customers.filter(Q(name__icontains=query) | Q(phone__icontains=query) | Q(mobile=mobile or "-"))
        context.update(
            rules=rules,
            total_customers=Customer.objects.count(),
            active_members=Customer.objects.filter(
                Q(points_transactions__kind="earn") | Q(stamp_transactions__kind="earn")
            )
            .distinct()
            .count(),
            portal_members=Customer.objects.filter(portal_joined_at__isnull=False).count(),
            points_issued=points["issued"] or 0,
            points_redeemed=-(points["redeemed"] or 0) - (points["returned"] or 0),
            points_reversed=-(points["reversed"] or 0),
            points_outstanding=Customer.objects.filter(loyalty_points__gt=0).aggregate(total=Sum("loyalty_points"))[
                "total"
            ]
            or 0,
            stamps_issued=stamps["issued"] or 0,
            rewards_redeemed=RewardRedemption.objects.filter(status=RewardRedemption.Status.REDEEMED).count(),
            top_customers=Customer.objects.annotate(
                order_count=Count("orders", filter=~Q(orders__status=Order.Status.CANCELLED), distinct=True),
                spend=Sum("orders__total", filter=Q(orders__payment__is_settled=True) & ~Q(orders__status="cancelled")),
            )
            .filter(lifetime_points_earned__gt=0)
            .order_by("-lifetime_points_earned", "name")[:10],
            search_results=customers.order_by("name")[:20] if query else None,
            missing_mobile=Customer.objects.filter(mobile__isnull=True).exclude(phone="").count(),
            stamp_setup=self.stamp_setup(rules),
            query=query,
            recent_points=PointsTransaction.objects.select_related("customer", "order", "created_by")[:15],
            recent_stamps=StampTransaction.objects.select_related("customer", "order")[:10],
            rewards=Reward.objects.annotate(
                times=Count("redemptions", filter=Q(redemptions__status=RewardRedemption.Status.REDEEMED))
            ),
            **portal_link(self.request),
        )
        return context


class LoyaltyQRSignView(AdminOnlyMixin, View):
    """A counter sign customers scan to join the loyalty programme. It carries the cafe's own brand only."""

    def get(self, request):
        rules = loyalty.get_settings()
        if not rules.portal_enabled:
            messages.error(request, "Switch on the customer portal first, then print the QR sign.")
            return redirect("loyalty-settings")
        return render(request, "cafe/loyalty_qr_sign.html", {"rules": rules, **portal_link(request)})


class LoyaltySettingsView(AdminOnlyMixin, View):
    template_name = "cafe/loyalty_settings.html"

    def get(self, request):
        return render(request, self.template_name, self.context(LoyaltySettingsForm(instance=loyalty.get_settings())))

    def post(self, request):
        form = LoyaltySettingsForm(request.POST, instance=loyalty.get_settings())
        if not form.is_valid():
            return render(request, self.template_name, self.context(form), status=400)
        settings_row = form.save(commit=False)
        settings_row.updated_by = request.user
        settings_row.save()
        form.save_m2m()
        chosen = {product.pk for product in form.cleaned_data["stamp_products"]}
        Product.objects.filter(pk__in=chosen).update(earns_stamp=True)
        Product.objects.exclude(pk__in=chosen).update(earns_stamp=False)
        messages.success(request, "Loyalty settings saved. New rules apply to payments from now on.")
        return redirect("loyalty-settings")

    def context(self, form):
        return {"form": form, "rewards": Reward.objects.prefetch_related("products")}


class RewardCreateView(AdminOnlyMixin, CreateView):
    model = Reward
    form_class = RewardForm
    template_name = "cafe/reward_form.html"
    extra_context = {"page_title": "Add stamp reward"}

    def get_success_url(self):
        messages.success(self.request, f"Reward “{self.object.name}” saved.")
        return reverse("loyalty-settings")


class RewardUpdateView(AdminOnlyMixin, UpdateView):
    model = Reward
    form_class = RewardForm
    template_name = "cafe/reward_form.html"
    extra_context = {"page_title": "Edit stamp reward"}

    def get_success_url(self):
        messages.success(self.request, f"Reward “{self.object.name}” saved.")
        return reverse("loyalty-settings")


class CustomerLoyaltyView(ManagerRequiredMixin, View):
    """Customer loyalty account: balances, ledgers, purchases. Adjustments are admin-only."""

    template_name = "cafe/customer_loyalty.html"

    def is_admin(self, request):
        role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        return request.user.is_superuser or role == "admin"

    def get(self, request, pk, form=None, status=200):
        customer = get_object_or_404(Customer, pk=pk)
        return render(
            request,
            self.template_name,
            {
                "customer": customer,
                "rules": loyalty.get_settings(),
                "points_value": loyalty.discount_for_points(customer.available_loyalty_points, loyalty.get_settings()),
                "points": customer.points_transactions.select_related("order", "created_by")[:50],
                "stamps": customer.stamp_transactions.select_related("order", "created_by")[:50],
                "orders": customer.orders.select_related("payment")[:25],
                "redemptions": customer.reward_redemptions.select_related("reward", "order")[:20],
                "can_adjust": self.is_admin(request),
                "form": form or LoyaltyAdjustmentForm(),
            },
            status=status,
        )

    def post(self, request, pk):
        if not self.is_admin(request):
            raise PermissionDenied
        get_object_or_404(Customer, pk=pk)
        form = LoyaltyAdjustmentForm(request.POST)
        if not form.is_valid():
            return self.get(request, pk, form=form, status=400)
        try:
            loyalty.manual_adjustment(
                pk,
                points=form.cleaned_data.get("points") or 0,
                stamps=form.cleaned_data.get("stamps") or 0,
                reason=form.cleaned_data["reason"],
                staff=request.user,
            )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
            return self.get(request, pk, form=form, status=400)
        messages.success(request, "Adjustment recorded in the loyalty ledger.")
        return redirect("customer-loyalty", pk=pk)


# --------------------------------------------------------------------------- refunds


class OrderRefundView(ManagerRequiredMixin, View):
    template_name = "cafe/order_refund.html"

    def get_order(self, pk):
        return get_object_or_404(Order.objects.select_related("payment", "customer").prefetch_related("items"), pk=pk)

    def get(self, request, pk, error=None, status=200):
        order = self.get_order(pk)
        if not can_refund(order):
            messages.error(request, "Only fully paid, non-cancelled orders with something left to refund can be refunded.")
            return redirect("order-detail", pk=pk)
        items = refundable_items(order)
        # Opened from one item's "Cancel & refund" button: fill in that item. After an
        # error, keep what the manager typed.
        chosen = request.GET.get("item", "")
        for item in items:
            item.refund_quantity = request.POST.get(f"qty_{item.pk}") or (
                item.refundable_quantity if chosen == str(item.pk) else 0
            )
        return render(
            request,
            self.template_name,
            {
                "order": order,
                "items": items,
                "already_refunded": refunded_amount(order),
                "methods": Refund.Method.choices,
                "default_method": order.payment.method if order.payment.method in Refund.Method.values else "cash",
                "error": error,
            },
            status=status,
        )

    def post(self, request, pk):
        quantities = {
            key.removeprefix("qty_"): value or "0"
            for key, value in request.POST.items()
            if key.startswith("qty_")
        }
        try:
            refund = create_refund(
                order_id=pk,
                quantities=quantities,
                method=request.POST.get("method", ""),
                reason=request.POST.get("reason", ""),
                staff=request.user,
            )
        except ValidationError as exc:
            return self.get(request, pk, error=" ".join(exc.messages), status=400)
        note = ""
        result = getattr(refund, "loyalty_result", {}) or {}
        if result.get("points_removed") or result.get("stamps_removed"):
            note += f" {result.get('points_removed', 0)} earned points and {result.get('stamps_removed', 0)} earned stamps were taken back."
        if result.get("points_returned") or result.get("stamps_returned"):
            note += (
                f" {result.get('points_returned', 0)} points and {result.get('stamps_returned', 0)} reward stamps "
                "the customer had used were given back."
            )
        messages.success(request, f"Refunded {refund.amount} ({refund.get_method_display()}).{note}")
        return redirect("order-detail", pk=pk)


class RewardDeleteView(AdminOnlyMixin, SafeDeleteView):
    model = Reward
    success_url_name = "loyalty-settings"
    keep_hint = "Rewards that were claimed are kept for loyalty history. Edit it and untick Active instead."
    ignore_relations = ()

    def label(self, obj):
        return f"Reward “{obj.name}”"


# --------------------------------------------------------------------------- reward claims from the portal


def claim_payload(claim):
    from django.utils.timesince import timesince

    return {
        "id": claim.pk,
        "code": claim.code,
        "customer": claim.customer.name,
        "mobile": claim.customer.mobile or claim.customer.phone,
        "reward": claim.reward.name,
        "product": claim.product_name,
        "note": claim.note,
        "created_at": claim.created_at.isoformat(),
        "waiting": "just now" if timesince(claim.created_at).startswith("0") else timesince(claim.created_at).split(",")[0] + " ago",
        "serve_url": f"{reverse('pos')}?claim={claim.pk}",
    }


class RewardClaimFeedView(CafeRoleRequiredMixin, View):
    """Polled by every staff screen so a new claim shows up within seconds."""

    allowed_roles = POS_CUSTOMER_ROLES

    def get(self, request):
        claims = list(loyalty.pending_claims()[:20])
        response = JsonResponse({"pending": len(claims), "claims": [claim_payload(claim) for claim in claims]})
        response["Cache-Control"] = "no-store"
        return response


class RewardClaimListView(CafeRoleRequiredMixin, TemplateView):
    template_name = "cafe/reward_claims.html"
    allowed_roles = POS_CUSTOMER_ROLES

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            pending=loyalty.pending_claims(),
            recent=(
                RewardClaim.objects.exclude(status=RewardClaim.Status.PENDING)
                .select_related("customer", "reward", "handled_by", "redemption__order")[:30]
            ),
        )
        return context


class RewardClaimDeclineView(CafeRoleRequiredMixin, View):
    allowed_roles = POS_CUSTOMER_ROLES

    def post(self, request, pk):
        try:
            claim = loyalty.decline_claim(pk, staff=request.user, reason=request.POST.get("reason", ""))
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"Claim from {claim.customer.name} declined. Their stamps were not touched.")
        return redirect("reward-claims")
