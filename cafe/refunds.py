"""Full and partial refunds of paid orders, with loyalty reversal."""

from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from . import loyalty
from .models import Order, OrderItem, Payment, Refund, RefundItem

CENT = Decimal("0.01")


def refunded_quantities(order):
    rows = RefundItem.objects.filter(refund__order=order).values("order_item_id").annotate(qty=Sum("quantity"))
    return {row["order_item_id"]: row["qty"] for row in rows}


def refunded_amount(order):
    return order.refunds.aggregate(total=Sum("amount"))["total"] or Decimal("0")


def refundable_items(order):
    """Order items with how many units can still be refunded and the value of one unit."""
    already = refunded_quantities(order)
    items = []
    for item in order.items.all():
        remaining = item.quantity - already.get(item.pk, 0)
        item.refundable_quantity = max(remaining, 0)
        item.refund_unit_value = _unit_value(order, item)
        items.append(item)
    return items


def _unit_value(order, item):
    """What one unit of an item actually cost the customer after discounts, including tax."""
    if not order.subtotal:
        return Decimal("0")
    share = item.unit_price / order.subtotal * order.total
    return share.quantize(CENT, rounding=ROUND_HALF_UP)


def can_refund(order):
    payment = getattr(order, "payment", None)
    return (
        order.status != Order.Status.CANCELLED
        and payment is not None
        and payment.is_settled
        and not payment.credit_due
        and refunded_amount(order) < order.total
    )


@transaction.atomic
def create_refund(*, order_id, quantities, method, reason, staff):
    """Refund some or all units of a paid order.

    quantities: {order_item_id: units}. The amount is each unit's share of
    what was actually paid; refunding the last units refunds exactly what is
    left so rounding never leaves a few paisa behind.
    """
    order = Order.objects.select_for_update().get(pk=order_id)
    payment = Payment.objects.select_for_update().get(order=order)
    if order.status == Order.Status.CANCELLED:
        raise ValidationError("Cancelled orders cannot be refunded.")
    if not payment.is_settled:
        raise ValidationError("Only paid orders can be refunded. Cancel unpaid orders instead.")
    if payment.credit_due:
        raise ValidationError(
            "This order was put on customer credit. Adjust the customer's credit account instead of refunding."
        )
    if method not in Refund.Method.values:
        raise ValidationError("Choose how the money was returned.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Give a reason for the refund.")

    already = refunded_quantities(order)
    items = {item.pk: item for item in OrderItem.objects.filter(order=order)}
    lines = []
    for raw_id, raw_qty in (quantities or {}).items():
        try:
            item_id, qty = int(raw_id), int(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValidationError("Refund quantities must be whole numbers.") from exc
        if qty == 0:
            continue
        item = items.get(item_id)
        if item is None:
            raise ValidationError("That item is not part of this order.")
        remaining = item.quantity - already.get(item_id, 0)
        if qty < 0 or qty > remaining:
            raise ValidationError(f"You can refund at most {remaining} × {item.display_name}.")
        lines.append((item, qty))
    if not lines:
        raise ValidationError("Choose at least one item to refund.")

    previously_refunded = refunded_amount(order)
    line_amounts = [(item, qty, (_unit_value(order, item) * qty).quantize(CENT)) for item, qty in lines]
    amount = sum((value for _, _, value in line_amounts), Decimal("0"))
    everything_refunded = all(
        already.get(item.pk, 0) + dict((i.pk, q) for i, q in lines).get(item.pk, 0) >= item.quantity
        for item in items.values()
    )
    remaining_money = order.total - previously_refunded
    if everything_refunded or amount > remaining_money:
        amount = remaining_money
    if amount <= 0:
        raise ValidationError("Nothing is left to refund on this order.")

    refund = Refund.objects.create(order=order, amount=amount, method=method, reason=reason[:255], created_by=staff)
    RefundItem.objects.bulk_create(
        [
            RefundItem(restaurant_id=order.restaurant_id, refund=refund, order_item=item, quantity=qty, amount=value)
            for item, qty, value in line_amounts
        ]
    )
    refund.loyalty_result = loyalty.reverse_for_refund(refund, staff=staff)
    return refund


def cash_refunds_for_date(business_date):
    return Refund.objects.filter(method=Refund.Method.CASH, created_at__date=business_date).aggregate(
        total=Sum("amount")
    )["total"] or Decimal("0")


def refunds_between(start, end):
    return Refund.objects.filter(created_at__date__gte=start, created_at__date__lte=end).aggregate(
        total=Sum("amount")
    )["total"] or Decimal("0")
