"""Loyalty points, digital stamps and rewards.

This module is the only code that changes a customer's points or stamp
balance. Every change is written as an immutable ledger row
(PointsTransaction / StampTransaction) in the same database transaction as
the cached balance on Customer, with the customer row locked by
select_for_update(), so concurrent tills cannot double-spend.
"""

from decimal import ROUND_FLOOR, ROUND_DOWN, Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from .models import (
    Customer,
    LoyaltySettings,
    Order,
    PointsTransaction,
    Product,
    Reward,
    RewardClaim,
    RewardRedemption,
    StampTransaction,
)

CENT = Decimal("0.01")


def get_settings():
    """The current restaurant's loyalty rules, created with defaults the first time."""
    settings_row = LoyaltySettings.objects.first()
    if settings_row is None:
        settings_row, _ = LoyaltySettings.objects.get_or_create()
    return settings_row


# --------------------------------------------------------------------------- rules


def points_for_spend(amount, rules):
    """Whole points for an eligible spend: every full earn_spend_amount earns earn_points."""
    if not rules.is_enabled or amount is None or amount <= 0:
        return 0
    blocks = int((Decimal(amount) / rules.earn_spend_amount).to_integral_value(rounding=ROUND_DOWN))
    return max(blocks, 0) * rules.earn_points


def discount_for_points(points, rules):
    """Discount value of redeeming points, rounded down to the cent."""
    if points <= 0:
        return Decimal("0")
    value = Decimal(points) * rules.redeem_value / Decimal(rules.redeem_points)
    return value.quantize(CENT, rounding=ROUND_DOWN)


def points_needed_for(amount, rules):
    """Smallest number of points whose discount does not exceed amount (for POS hints)."""
    if amount <= 0:
        return 0
    points = int((Decimal(amount) * rules.redeem_points / rules.redeem_value).to_integral_value(rounding=ROUND_DOWN))
    while points > 0 and discount_for_points(points, rules) > amount:
        points -= 1
    return points


def validate_points_redemption(customer, points, max_discount, rules):
    """Return the discount for redeeming points on an order, or raise ValidationError."""
    if points == 0:
        return Decimal("0")
    if not rules.is_enabled:
        raise ValidationError("The loyalty programme is switched off.")
    if not customer:
        raise ValidationError("Select a customer before redeeming loyalty points.")
    if points < 0:
        raise ValidationError("Loyalty points to redeem cannot be negative.")
    if points > customer.available_loyalty_points:
        raise ValidationError(f"{customer.name} does not have enough loyalty points.")
    if points < rules.min_redeem_points:
        raise ValidationError(f"Redeem at least {rules.min_redeem_points} points at a time.")
    discount = discount_for_points(points, rules)
    if discount <= 0:
        raise ValidationError("Redeem more points to receive a discount.")
    if discount > max_discount:
        raise ValidationError("Loyalty points cannot discount more than the order subtotal.")
    return discount


def eligible_spend(order, paid_amount):
    """Spend that earns points: money actually paid, never more than the order total.

    The total is already net of manual discounts, points redeemed and free
    reward items, so those are never rewarded. Amounts put on customer credit
    are not included because paid_amount excludes them.
    """
    return max(min(Decimal(paid_amount or 0), order.total), Decimal("0"))


def stamp_eligible_quantities(order):
    """{order_item_id: qty} of stamp-earning items, minus the unit given free as a reward."""
    quantities = {
        item.pk: item.quantity
        for item in order.items.select_related("product").all()
        if item.product.earns_stamp
    }
    redemption = order.reward_redemptions.filter(status=RewardRedemption.Status.REDEEMED).first()
    if redemption and redemption.product_id:
        for item in order.items.all():
            if item.product_id == redemption.product_id and item.pk in quantities:
                quantities[item.pk] = max(quantities[item.pk] - 1, 0)
                break
    return {pk: qty for pk, qty in quantities.items() if qty > 0}


# --------------------------------------------------------------------------- ledger


def _lock_customer(customer_or_id):
    customer_id = getattr(customer_or_id, "pk", customer_or_id)
    return Customer.objects.select_for_update().get(pk=customer_id)


def _post_points(customer, kind, points, *, order=None, refund=None, note="", staff=None, lifetime=0, allow_negative=False):
    """Apply a signed points change to a locked customer and record it.

    Spending can never take the balance below zero. Reversals of points that
    were earned and then spent may (allow_negative): the customer then owes
    points, which later earnings pay back, and nothing can be redeemed until
    the balance is positive again.
    """
    new_balance = customer.loyalty_points + points
    if new_balance < 0 and not allow_negative:
        raise ValidationError(f"{customer.name} does not have enough loyalty points.")
    customer.loyalty_points = new_balance
    customer.lifetime_points_earned = max(customer.lifetime_points_earned + lifetime, 0)
    customer.save(update_fields=["loyalty_points", "lifetime_points_earned"])
    return PointsTransaction.objects.create(
        customer=customer,
        kind=kind,
        points=points,
        balance_after=new_balance,
        order=order,
        refund=refund,
        note=note[:255],
        created_by=staff,
    )


def _post_stamps(customer, kind, stamps, *, order=None, refund=None, redemption=None, note="", staff=None, lifetime=0, allow_negative=False):
    new_balance = customer.stamps_balance + stamps
    if new_balance < 0 and not allow_negative:
        raise ValidationError(f"{customer.name} does not have enough stamps.")
    customer.stamps_balance = new_balance
    customer.lifetime_stamps_earned = max(customer.lifetime_stamps_earned + lifetime, 0)
    customer.save(update_fields=["stamps_balance", "lifetime_stamps_earned"])
    return StampTransaction.objects.create(
        customer=customer,
        kind=kind,
        stamps=stamps,
        balance_after=new_balance,
        order=order,
        refund=refund,
        redemption=redemption,
        note=note[:255],
        created_by=staff,
    )


# --------------------------------------------------------------------------- order hooks


def redeem_for_new_order(order, customer, *, points, redemption_data, staff):
    """Record the points and stamp reward used on a just-created order.

    Called inside create_paid_order's transaction with the customer row locked.
    """
    if points:
        _post_points(
            customer,
            PointsTransaction.Kind.REDEEM,
            -points,
            order=order,
            note=f"Redeemed on order {order.number}",
            staff=staff,
        )
    if redemption_data:
        reward = redemption_data["reward"]
        product = redemption_data["product"]
        redemption = RewardRedemption.objects.create(
            customer=customer,
            reward=reward,
            order=order,
            product=product,
            product_name=product.name,
            value=redemption_data["value"],
            stamps_used=reward.stamps_required,
            created_by=staff,
        )
        _post_stamps(
            customer,
            StampTransaction.Kind.REDEEM,
            -reward.stamps_required,
            order=order,
            redemption=redemption,
            note=f"{reward.name}: free {product.name} on order {order.number}",
            staff=staff,
        )
        serve_claim_for_redemption(redemption, claim_id=redemption_data.get("claim_id"), staff=staff)


def prepare_stamp_reward(customer, reward_request, product_prices, rules):
    """Validate a requested stamp reward against the cart.

    reward_request: {"reward_id": .., "product_id": ..}. product_prices maps the
    cart's product ids to their base menu price. Returns data for
    redeem_for_new_order, or None.
    """
    if not reward_request:
        return None
    if not isinstance(reward_request, dict):
        raise ValidationError("The stamp reward request is invalid.")
    if not (rules.is_enabled and rules.stamps_enabled):
        raise ValidationError("The stamp card is switched off.")
    if not customer:
        raise ValidationError("Select a customer before claiming a stamp reward.")
    try:
        reward_id = int(str(reward_request.get("reward_id")))
        product_id = int(str(reward_request.get("product_id")))
    except (TypeError, ValueError) as exc:
        raise ValidationError("Choose a valid stamp reward and item.") from exc
    reward = Reward.objects.filter(pk=reward_id, is_active=True).first()
    if not reward:
        raise ValidationError("That stamp reward is not available.")
    if product_id not in product_prices:
        raise ValidationError("Add the free item to the order before claiming the reward.")
    if not reward.products.filter(pk=product_id).exists():
        raise ValidationError(f"That item is not part of the {reward.name} reward.")
    if customer.stamps_balance < reward.stamps_required:
        raise ValidationError(
            f"{customer.name} has {customer.stamps_balance} of the {reward.stamps_required} stamps needed."
        )
    product = Product.objects.get(pk=product_id)
    claim_id = str(reward_request.get("claim_id") or "")
    return {
        "reward": reward,
        "product": product,
        "value": product_prices[product_id],
        "claim_id": int(claim_id) if claim_id.isdigit() else None,
    }


def award_for_payment(order, customer, paid_amount, staff=None):
    """Issue points and stamps once an order's payment has been recorded.

    Safe to call more than once: an order earns at most once, enforced by a
    lock on the customer row, a check of the ledger and a unique constraint.
    Returns (points, stamps) awarded by this call.
    """
    if not customer:
        return 0, 0
    rules = get_settings()
    if not rules.is_enabled:
        return 0, 0
    order = Order.objects.select_for_update().get(pk=order.pk)
    customer = _lock_customer(customer)
    if order.status == Order.Status.CANCELLED:
        return 0, 0
    points = 0
    stamps = 0
    if not order.points_transactions.filter(kind=PointsTransaction.Kind.EARN, refund__isnull=True).exists():
        points = points_for_spend(eligible_spend(order, paid_amount), rules)
        if points:
            try:
                with transaction.atomic():
                    _post_points(
                        customer,
                        PointsTransaction.Kind.EARN,
                        points,
                        order=order,
                        note=f"Purchase {order.number}",
                        staff=staff,
                        lifetime=points,
                    )
            except IntegrityError:
                customer.refresh_from_db()
                points = 0
            else:
                order.loyalty_points_earned = points
    if rules.stamps_enabled and not order.stamp_transactions.filter(
        kind=StampTransaction.Kind.EARN, refund__isnull=True
    ).exists():
        stamps = sum(stamp_eligible_quantities(order).values())
        if stamps:
            try:
                with transaction.atomic():
                    _post_stamps(
                        customer,
                        StampTransaction.Kind.EARN,
                        stamps,
                        order=order,
                        note=f"Purchase {order.number}",
                        staff=staff,
                        lifetime=stamps,
                    )
            except IntegrityError:
                customer.refresh_from_db()
                stamps = 0
            else:
                order.stamps_earned = stamps
    if points or stamps:
        order.save(update_fields=["loyalty_points_earned", "stamps_earned"])
    return points, stamps


def _points_already_reversed(order):
    return -(
        order.points_transactions.filter(kind=PointsTransaction.Kind.EARN_REVERSAL).aggregate(total=Sum("points"))[
            "total"
        ]
        or 0
    )


def _points_already_returned(order):
    """Redeemed points already given back for this order (by refunds or cancellation)."""
    return (
        order.points_transactions.filter(kind=PointsTransaction.Kind.REDEEM_REVERSAL).aggregate(total=Sum("points"))[
            "total"
        ]
        or 0
    )


def _return_reward(customer, redemption, order, *, note, staff, refund=None):
    _post_stamps(
        customer,
        StampTransaction.Kind.REDEEM_REVERSAL,
        redemption.stamps_used,
        order=order,
        refund=refund,
        redemption=redemption,
        note=note,
        staff=staff,
    )
    redemption.status = RewardRedemption.Status.REVERSED
    redemption.reversed_at = timezone.now()
    redemption.save(update_fields=["status", "reversed_at"])
    return redemption.stamps_used


def _stamps_already_reversed(order):
    return -(
        order.stamp_transactions.filter(kind=StampTransaction.Kind.EARN_REVERSAL).aggregate(total=Sum("stamps"))[
            "total"
        ]
        or 0
    )


def reverse_for_cancellation(order, staff=None):
    """Undo everything an order did to its customer's loyalty account.

    Earned points and stamps not yet reversed are taken back in full (the
    balance may go negative if they were already spent), and points or
    stamps spent on the order are returned.
    Returns a dict describing what was reversed.
    """
    result = {"points_returned": 0, "points_removed": 0, "stamps_returned": 0, "stamps_removed": 0}
    if not order.customer_id:
        return result
    customer = _lock_customer(order.customer_id)

    points_left = order.loyalty_points_redeemed - _points_already_returned(order)
    if points_left > 0 and not order.points_transactions.filter(
        kind=PointsTransaction.Kind.REDEEM_REVERSAL, refund__isnull=True
    ).exists():
        _post_points(
            customer,
            PointsTransaction.Kind.REDEEM_REVERSAL,
            points_left,
            order=order,
            note=f"Points returned: order {order.number} cancelled",
            staff=staff,
        )
        result["points_returned"] = points_left

    outstanding = order.loyalty_points_earned - _points_already_reversed(order)
    if outstanding > 0 and not order.points_transactions.filter(
        kind=PointsTransaction.Kind.EARN_REVERSAL, refund__isnull=True
    ).exists():
        _post_points(
            customer,
            PointsTransaction.Kind.EARN_REVERSAL,
            -outstanding,
            order=order,
            note=f"Order {order.number} cancelled",
            staff=staff,
            lifetime=-outstanding,
            allow_negative=True,
        )
        result["points_removed"] = outstanding

    redemption = order.reward_redemptions.select_for_update().filter(status=RewardRedemption.Status.REDEEMED).first()
    if redemption:
        result["stamps_returned"] = _return_reward(
            customer, redemption, order, note=f"Reward returned: order {order.number} cancelled", staff=staff
        )

    outstanding_stamps = order.stamps_earned - _stamps_already_reversed(order)
    if outstanding_stamps > 0 and not order.stamp_transactions.filter(
        kind=StampTransaction.Kind.EARN_REVERSAL, refund__isnull=True
    ).exists():
        _post_stamps(
            customer,
            StampTransaction.Kind.EARN_REVERSAL,
            -outstanding_stamps,
            order=order,
            note=f"Order {order.number} cancelled",
            staff=staff,
            lifetime=-outstanding_stamps,
            allow_negative=True,
        )
        result["stamps_removed"] = outstanding_stamps
    return result


def reverse_for_refund(refund, staff=None):
    """Take back the points and stamps attributable to a (partial) refund.

    Points: the order keeps the points its remaining net value would have
    earned. Stamps: one stamp per refunded stamp-earning unit.
    """
    from .refunds import refunded_quantities

    order = refund.order
    result = {"points_removed": 0, "stamps_removed": 0, "points_returned": 0, "stamps_returned": 0}
    if not order.customer_id:
        return result
    rules = get_settings()
    customer = _lock_customer(order.customer_id)
    refunded_total = order.refunds.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    paid = order.payment.paid_amount if hasattr(order, "payment") else order.total
    refunded_units = refunded_quantities(order)
    items = list(order.items.all())
    fully_refunded = bool(items) and all(refunded_units.get(item.pk, 0) >= item.quantity for item in items)

    # Points the customer spent on this order come back in proportion to the money refunded.
    if order.loyalty_points_redeemed:
        if fully_refunded:
            due = order.loyalty_points_redeemed
        elif paid > 0:
            share = min(refunded_total / paid, Decimal("1"))
            due = int((Decimal(order.loyalty_points_redeemed) * share).to_integral_value(rounding=ROUND_FLOOR))
        else:
            due = 0
        to_return = due - _points_already_returned(order)
        if to_return > 0:
            _post_points(
                customer,
                PointsTransaction.Kind.REDEEM_REVERSAL,
                to_return,
                order=order,
                refund=refund,
                note=f"Points returned: refund on order {order.number}",
                staff=staff,
            )
            result["points_returned"] = to_return

    # The stamp reward comes back once every unit of the free item (or the whole order) is refunded.
    redemption = order.reward_redemptions.select_for_update().filter(status=RewardRedemption.Status.REDEEMED).first()
    if redemption:
        reward_lines = [item for item in items if item.product_id == redemption.product_id]
        free_item_refunded = bool(reward_lines) and all(
            refunded_units.get(item.pk, 0) >= item.quantity for item in reward_lines
        )
        if fully_refunded or free_item_refunded:
            result["stamps_returned"] = _return_reward(
                customer, redemption, order, note=f"Reward returned: refund on order {order.number}", staff=staff, refund=refund
            )

    remaining_spend = max(eligible_spend(order, paid) - refunded_total, Decimal("0"))
    should_keep = points_for_spend(remaining_spend, rules) if order.loyalty_points_earned else 0
    to_reverse = order.loyalty_points_earned - _points_already_reversed(order) - should_keep
    if to_reverse > 0:
        _post_points(
            customer,
            PointsTransaction.Kind.EARN_REVERSAL,
            -to_reverse,
            order=order,
            refund=refund,
            note=f"Refund on order {order.number}",
            staff=staff,
            lifetime=-to_reverse,
            allow_negative=True,
        )
        result["points_removed"] = to_reverse

    if order.stamps_earned:
        eligible = stamp_eligible_quantities(order)
        refunded_units = sum(item.quantity for item in refund.items.all() if item.order_item_id in eligible)
        to_reverse = min(refunded_units, order.stamps_earned - _stamps_already_reversed(order))
        if to_reverse > 0:
            _post_stamps(
                customer,
                StampTransaction.Kind.EARN_REVERSAL,
                -to_reverse,
                order=order,
                refund=refund,
                note=f"Refund on order {order.number}",
                staff=staff,
                lifetime=-to_reverse,
                allow_negative=True,
            )
            result["stamps_removed"] = to_reverse
    return result


# --------------------------------------------------------------------------- admin


@transaction.atomic
def manual_adjustment(customer_id, *, points=0, stamps=0, reason, staff):
    """Administrator correction with an audit trail. Balances cannot go below zero."""
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Give a reason for the adjustment.")
    if not points and not stamps:
        raise ValidationError("Enter a points or stamps change.")
    customer = _lock_customer(customer_id)
    note = f"{reason} (by {staff.get_username()})" if staff else reason
    if points:
        _post_points(
            customer,
            PointsTransaction.Kind.ADJUSTMENT,
            points,
            note=note,
            staff=staff,
            lifetime=max(points, 0),
        )
    if stamps:
        _post_stamps(
            customer,
            StampTransaction.Kind.ADJUSTMENT,
            stamps,
            note=note,
            staff=staff,
            lifetime=max(stamps, 0),
        )
    return customer


def available_rewards(customer):
    """Active rewards with whether this customer has enough stamps for each."""
    rewards = list(Reward.objects.filter(is_active=True).prefetch_related("products"))
    for reward in rewards:
        # Only items still on the menu can be given free.
        reward.items = [product for product in reward.products.all() if product.is_available]
        reward.enough_stamps = customer is not None and customer.stamps_balance >= reward.stamps_required
        reward.unlocked = reward.enough_stamps and bool(reward.items)
        reward.unavailable = not reward.items
        reward.stamps_short = max(reward.stamps_required - (customer.stamps_balance if customer else 0), 0)
    return rewards


def unlocked_rewards(customer):
    """Rewards the customer can claim right now (enough stamps and a free item on the menu)."""
    if customer is None or not get_settings().stamps_enabled:
        return []
    return [reward for reward in available_rewards(customer) if reward.unlocked]


def ledger_mismatches():
    """Customers whose cached balance differs from their ledger (for the reconcile command)."""
    problems = []
    for customer in Customer.objects.all():
        points = customer.points_transactions.aggregate(total=Sum("points"))["total"] or 0
        stamps = customer.stamp_transactions.aggregate(total=Sum("stamps"))["total"] or 0
        if points != customer.loyalty_points or stamps != customer.stamps_balance:
            problems.append((customer, points, stamps))
    return problems


# --------------------------------------------------------------------------- reward claims from the portal

MAX_OPEN_CLAIMS = 3
CLAIM_CODE_CHARS = "ACDEFGHJKMNPQRTUVWXY34679"  # no look-alikes such as 0/O or 1/I


def _claim_code():
    import secrets

    return "".join(secrets.choice(CLAIM_CODE_CHARS) for _ in range(4))


def create_claim(customer, *, reward_id, product_id, note=""):
    """A signed-in customer asks to use a reward. Stamps are not taken until staff serve it."""
    rules = get_settings()
    if not (rules.is_enabled and rules.stamps_enabled):
        raise ValidationError("Stamp rewards are switched off at this cafe right now.")
    try:
        reward_id, product_id = int(str(reward_id)), int(str(product_id))
    except (TypeError, ValueError) as exc:
        raise ValidationError("Choose a reward and a free item.") from exc
    with transaction.atomic():
        customer = _lock_customer(customer)
        reward = next((item for item in available_rewards(customer) if item.pk == reward_id), None)
        if reward is None:
            raise ValidationError("That reward is not available any more.")
        if not reward.enough_stamps:
            raise ValidationError(f"You need {reward.stamps_short} more stamp{'s' if reward.stamps_short != 1 else ''} for {reward.name}.")
        product = next((item for item in reward.items if item.pk == product_id), None)
        if product is None:
            raise ValidationError(f"Choose one of the free items for {reward.name}.")
        open_claims = customer.reward_claims.filter(status=RewardClaim.Status.PENDING)
        if open_claims.filter(reward=reward).exists():
            raise ValidationError(f"You have already sent a claim for {reward.name}. The staff will be with you shortly.")
        if open_claims.count() >= MAX_OPEN_CLAIMS:
            raise ValidationError("You already have claims waiting. Please wait for the staff to serve them first.")
        return RewardClaim.objects.create(
            customer=customer,
            reward=reward,
            product=product,
            product_name=product.name,
            note=(note or "").strip()[:80],
            code=_claim_code(),
        )


def cancel_claim(customer, claim_id):
    with transaction.atomic():
        claim = (
            RewardClaim.objects.select_for_update()
            .filter(pk=claim_id, customer=customer, status=RewardClaim.Status.PENDING)
            .first()
        )
        if claim is None:
            raise ValidationError("This claim can't be cancelled any more.")
        claim.status = RewardClaim.Status.CANCELLED
        claim.handled_at = timezone.now()
        claim.save(update_fields=["status", "handled_at"])
        return claim


def decline_claim(claim_id, *, staff, reason=""):
    with transaction.atomic():
        claim = RewardClaim.objects.select_for_update().filter(pk=claim_id, status=RewardClaim.Status.PENDING).first()
        if claim is None:
            raise ValidationError("This claim was already handled.")
        claim.status = RewardClaim.Status.DECLINED
        claim.decline_reason = (reason or "").strip()[:160]
        claim.handled_by = staff
        claim.handled_at = timezone.now()
        claim.save(update_fields=["status", "decline_reason", "handled_by", "handled_at"])
        return claim


def serve_claim_for_redemption(redemption, *, claim_id=None, staff=None):
    """Mark the customer's waiting claim for this reward as served by this order."""
    claims = RewardClaim.objects.select_for_update().filter(
        customer_id=redemption.customer_id, reward_id=redemption.reward_id, status=RewardClaim.Status.PENDING
    )
    claim = None
    if claim_id:
        claim = claims.filter(pk=claim_id).first()
    if claim is None:
        claim = claims.order_by("created_at").first()
    if claim is None:
        return None
    claim.status = RewardClaim.Status.SERVED
    claim.redemption = redemption
    claim.handled_by = staff
    claim.handled_at = timezone.now()
    claim.save(update_fields=["status", "redemption", "handled_by", "handled_at"])
    return claim


def pending_claims():
    return RewardClaim.objects.filter(status=RewardClaim.Status.PENDING).select_related("customer", "reward").order_by("created_at")
