from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Sum
from django.utils import timezone

from . import loyalty
from .models import (
    CafeSettings,
    CafeTable,
    Customer,
    CreditTransaction,
    DailyCashClosing,
    Ingredient,
    Order,
    OrderIngredient,
    OrderItem,
    OrderItemAddon,
    Payment,
    PaymentPart,
    Product,
    ProductAddon,
    ProductVariant,
    StockMovement,
)

CENT = Decimal("0.01")
MAX_MONEY = Decimal("99999999.99")


def money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def parse_identifier(value, label):
    if isinstance(value, bool) or not str(value).isdigit():
        raise ValidationError(f"Choose a valid {label}.")
    return int(value)


def cash_sales_for_date(business_date):
    """Cash taken for sales on the day, less cash handed back as refunds that day."""
    from .refunds import cash_refunds_for_date

    total = (
        Payment.objects.filter(
            method=Payment.Method.CASH,
            paid_at__date=business_date,
        )
        .exclude(order__status=Order.Status.CANCELLED)
        .aggregate(total=Sum("paid_amount"))["total"]
        or Decimal("0")
    )
    split_cash = (
        PaymentPart.objects.filter(
            method=Payment.Method.CASH,
            payment__method=Payment.Method.SPLIT,
            payment__paid_at__date=business_date,
        )
        .exclude(payment__order__status=Order.Status.CANCELLED)
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )
    return money(total + split_cash - cash_refunds_for_date(business_date))


def payment_method_totals(payments):
    """Money taken by each method; a split bill counts each share under its own method.

    Returns a list of {"method", "label", "total", "count"} ordered by total, credit left out
    (credit is money still owed, shown separately).
    """
    labels = dict(Payment.Method.choices)
    totals = {}

    def add(method, amount, count):
        if not amount:
            return
        row = totals.setdefault(method, {"method": method, "label": labels.get(method, method), "total": Decimal("0"), "count": 0})
        row["total"] += amount
        row["count"] += count

    for row in (
        payments.filter(paid_amount__gt=0).exclude(method=Payment.Method.SPLIT)
        .values("method").annotate(total=Sum("paid_amount"), count=Count("id"))
    ):
        add(row["method"], row["total"], row["count"])
    for row in (
        PaymentPart.objects.filter(payment__in=payments.filter(method=Payment.Method.SPLIT))
        .exclude(method=Payment.Method.CREDIT)
        .values("method").annotate(total=Sum("amount"), count=Count("payment", distinct=True))
    ):
        add(row["method"], row["total"], row["count"])
    return sorted(totals.values(), key=lambda row: -row["total"])


def parse_split_parts(methods, amounts):
    """Turn the split-bill rows from a form into [(method, amount)], skipping empty rows."""
    parts = []
    for method, raw in zip(methods, amounts):
        raw = (raw or "").strip()
        if not raw:
            continue
        try:
            amount = money(Decimal(raw))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValidationError("Each share of the bill must be a valid amount.") from exc
        if not amount.is_finite() or amount <= 0 or amount > MAX_MONEY:
            raise ValidationError("Each share of the bill must be more than zero.")
        if method not in Payment.Method.values or method == Payment.Method.SPLIT:
            raise ValidationError("Choose how each person is paying.")
        parts.append((method, amount))
    return parts


def cash_credit_repayments_for_date(business_date):
    total = (
        CreditTransaction.objects.filter(
            kind=CreditTransaction.Kind.PAYMENT,
            method=Payment.Method.CASH,
            created_at__date=business_date,
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )
    return money(-total)


@transaction.atomic
def record_daily_cash_closing(
    *,
    business_date,
    opening_cash,
    cash_paid_out,
    actual_cash,
    note,
    staff,
):
    try:
        opening_cash = money(Decimal(str(opening_cash)))
        cash_paid_out = money(Decimal(str(cash_paid_out)))
        actual_cash = money(Decimal(str(actual_cash)))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError("Cash closing amounts must be valid numbers.") from exc
    if not isinstance(note, str):
        raise ValidationError("Cash closing note must be text.")
    amounts = (opening_cash, cash_paid_out, actual_cash)
    if any(not amount.is_finite() or amount < 0 or amount > MAX_MONEY for amount in amounts):
        raise ValidationError("Cash closing amounts must be between zero and the supported maximum.")

    cash_sales = cash_sales_for_date(business_date)
    cash_credit_repayments = cash_credit_repayments_for_date(business_date)
    expected_cash = money(opening_cash + cash_sales + cash_credit_repayments - cash_paid_out)
    if expected_cash < 0:
        raise ValidationError("Cash paid out cannot exceed opening cash plus recorded cash sales (after refunds).")
    if expected_cash > MAX_MONEY:
        raise ValidationError("Expected cash exceeds the supported amount.")
    return DailyCashClosing.objects.update_or_create(
        business_date=business_date,
        defaults={
            "opening_cash": opening_cash,
            "cash_sales": cash_sales,
            "cash_credit_repayments": cash_credit_repayments,
            "cash_paid_out": cash_paid_out,
            "expected_cash": expected_cash,
            "actual_cash": actual_cash,
            "variance": money(actual_cash - expected_cash),
            "note": note.strip()[:255],
            "closed_by": staff,
            "closed_at": timezone.now(),
        },
    )[0]


def _prepare_cart_lines(cart):
    """Check a POS cart and price each line. Locks the products it uses.

    Returns (lines, products, product_quantities, sizes_by_product).
    """
    # The cart is a list of lines: product + optional size + add-ons + quantity.
    # The same product may appear on several lines (1 Medium + 1 Large pizza).
    requested_lines = []
    seen_keys = set()
    for row in cart:
        try:
            product_id = parse_identifier(row["product_id"], "product")
            raw_quantity = row["quantity"]
            if isinstance(raw_quantity, bool) or not str(raw_quantity).isdigit():
                raise ValueError
            quantity = int(raw_quantity)
            raw_variant = row.get("variant_id")
            variant_id = parse_identifier(raw_variant, "size") if raw_variant not in (None, "", 0, "0") else None
            addon_ids = row.get("addon_ids", [])
            if not isinstance(addon_ids, list) or len(addon_ids) > 20:
                raise ValidationError("A cart item contains too many add-ons.")
            parsed_addon_ids = [
                parse_identifier(addon_id, "product option")
                for addon_id in addon_ids
            ]
            if len(set(parsed_addon_ids)) != len(parsed_addon_ids):
                raise ValidationError("Duplicate product options are not allowed.")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValidationError("Cart contains an invalid product or quantity.") from exc
        if quantity < 1 or quantity > 99:
            raise ValidationError("Each product quantity must be between 1 and 99.")
        key = (product_id, variant_id, tuple(sorted(parsed_addon_ids)))
        if key in seen_keys:
            raise ValidationError("Cart contains duplicate product rows. Combine quantities or remove duplicates.")
        seen_keys.add(key)
        requested_lines.append(
            {"product_id": product_id, "variant_id": variant_id, "addon_ids": parsed_addon_ids, "quantity": quantity}
        )

    product_quantities = {}
    for line in requested_lines:
        product_quantities[line["product_id"]] = product_quantities.get(line["product_id"], 0) + line["quantity"]

    products = list(
        Product.objects.filter(pk__in=product_quantities, is_available=True)
        .select_related("category")
        .select_for_update()
        .order_by("pk")
    )
    if len(products) != len(product_quantities):
        raise ValidationError("One or more products are unavailable. Refresh the POS and try again.")
    products_by_id = {product.pk: product for product in products}
    for product in products:
        quantity = product_quantities[product.pk]
        if product.stock_quantity is not None and product.stock_quantity < quantity:
            raise ValidationError(
                f"Not enough {product.name} in stock "
                f"({product.stock_quantity} available)."
            )

    sizes_by_product = {}
    for variant in ProductVariant.objects.filter(product_id__in=product_quantities, is_available=True):
        sizes_by_product.setdefault(variant.product_id, {})[variant.pk] = variant

    lines = []
    for line in requested_lines:
        product = products_by_id[line["product_id"]]
        sizes = sizes_by_product.get(product.pk, {})
        variant = None
        if line["variant_id"] is not None:
            variant = sizes.get(line["variant_id"])
            if variant is None:
                raise ValidationError(f"The chosen size of {product.name} is not available. Refresh and try again.")
        elif sizes:
            raise ValidationError(f"Choose a size for {product.name}.")
        addons = list(
            ProductAddon.objects.filter(
                pk__in=line["addon_ids"],
                product_id=product.pk,
                is_available=True,
            )
        )
        if len(addons) != len(line["addon_ids"]):
            raise ValidationError("One or more product options are unavailable.")
        base_price = variant.price if variant else product.price
        unit_price = money(base_price + sum((addon.price for addon in addons), Decimal("0")))
        lines.append(
            {
                "product": product,
                "variant": variant,
                "addons": addons,
                "quantity": line["quantity"],
                "base_price": base_price,
                "unit_price": unit_price,
                "stock_multiplier": variant.stock_multiplier if variant else Decimal("1"),
            }
        )
    return lines, products, product_quantities, sizes_by_product


@transaction.atomic
def create_paid_order(
    *,
    cart,
    order_type,
    payment_method,
    amount_received,
    discount,
    notes,
    staff,
    table_id=None,
    customer_id=None,
    loyalty_points_to_redeem=0,
    allow_partial_credit=False,
    deferred_payment=False,
    allow_active_table_orders=False,
    stamp_reward=None,
):
    if not isinstance(cart, list) or not cart:
        raise ValidationError("Add at least one item before checkout.")
    if order_type not in Order.Type.values:
        raise ValidationError("Choose a valid order type.")
    if not isinstance(deferred_payment, bool):
        raise ValidationError("Deferred payment setting must be true or false.")
    if deferred_payment and payment_method:
        raise ValidationError("A deferred order cannot include a payment method.")
    if not deferred_payment and (payment_method not in Payment.Method.values or payment_method == Payment.Method.SPLIT):
        raise ValidationError("Choose a valid payment method.")
    if not isinstance(allow_partial_credit, bool):
        raise ValidationError("Partial credit setting must be true or false.")
    if not isinstance(allow_active_table_orders, bool):
        raise ValidationError("Additional table orders setting must be true or false.")
    if deferred_payment and allow_partial_credit:
        raise ValidationError("Deferred orders cannot include a partial payment.")
    if allow_partial_credit and payment_method == Payment.Method.CREDIT:
        raise ValidationError("Choose cash, card, or digital to record a part payment.")
    if len(cart) > 80:
        raise ValidationError("An order cannot contain more than 80 distinct items.")
    if not isinstance(notes, str):
        raise ValidationError("Order notes must be text.")

    table = None
    if order_type == Order.Type.DINE_IN:
        if not table_id:
            raise ValidationError("Choose a table for dine-in orders.")
        try:
            table = CafeTable.objects.select_for_update().get(
                pk=parse_identifier(table_id, "table"),
                is_active=True,
            )
        except CafeTable.DoesNotExist as exc:
            raise ValidationError("The selected table is not available.") from exc
        if not allow_active_table_orders and table.orders.filter(status__in=Order.OPEN_STATUSES).exists():
            raise ValidationError("That table already has an active order.")
    elif table_id:
        raise ValidationError("Tables can only be assigned to dine-in orders.")

    customer = None
    if customer_id:
        try:
            customer = Customer.objects.select_for_update().get(pk=parse_identifier(customer_id, "customer"))
        except Customer.DoesNotExist as exc:
            raise ValidationError("The selected customer does not exist.") from exc

    try:
        points_to_redeem = parse_identifier(loyalty_points_to_redeem, "loyalty points")
    except ValidationError as exc:
        raise ValidationError("Enter a whole number of loyalty points to redeem.") from exc
    if points_to_redeem < 0:
        raise ValidationError("Loyalty points to redeem cannot be negative.")
    if points_to_redeem and not customer:
        raise ValidationError("Select a customer before redeeming loyalty points.")
    if customer and points_to_redeem > customer.available_loyalty_points:
        raise ValidationError(f"{customer.name} does not have enough loyalty points.")
    loyalty_rules = loyalty.get_settings()

    lines, products, product_quantities, sizes_by_product = _prepare_cart_lines(cart)

    subtotal = money(sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0")))
    if subtotal > MAX_MONEY:
        raise ValidationError("Order subtotal exceeds the supported amount.")
    try:
        discount_amount = money(Decimal(str(discount or "0")))
        received = money(Decimal(str(amount_received or "0")))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError("Discount and payment amounts must be valid numbers.") from exc
    if not discount_amount.is_finite() or not received.is_finite():
        raise ValidationError("Discount and payment amounts must be finite numbers.")
    if discount_amount < 0 or discount_amount > subtotal:
        raise ValidationError("Discount must be between zero and the order subtotal.")
    if received < 0:
        raise ValidationError("Amount received cannot be negative.")
    if received > MAX_MONEY:
        raise ValidationError("Amount received exceeds the supported amount.")
    cafe_settings = CafeSettings.objects.first()
    tax_rate = cafe_settings.tax_rate if cafe_settings else Decimal("0")
    payment_enabled = {
        Payment.Method.CASH: cafe_settings.accept_cash if cafe_settings else True,
        Payment.Method.CARD: cafe_settings.accept_card if cafe_settings else True,
        Payment.Method.DIGITAL: cafe_settings.accept_digital if cafe_settings else True,
        Payment.Method.CREDIT: cafe_settings.accept_credit if cafe_settings else True,
    }
    if not deferred_payment and not payment_enabled[payment_method]:
        raise ValidationError("This payment method is currently disabled in cafe settings.")
    # A stamp reward makes one item free: the cheapest size of it in this order,
    # and never more than the product's smallest size on the menu.
    reward_values = {}
    for line in lines:
        product = line["product"]
        sizes = sizes_by_product.get(product.pk)
        cap = min(size.price for size in sizes.values()) if sizes else line["base_price"]
        value = min(line["base_price"], cap)
        reward_values[product.pk] = min(reward_values.get(product.pk, value), value)
    reward_data = loyalty.prepare_stamp_reward(
        customer,
        stamp_reward,
        reward_values,
        loyalty_rules,
    )
    reward_discount = reward_data["value"] if reward_data else Decimal("0")
    if discount_amount + reward_discount > subtotal:
        raise ValidationError("Discounts cannot be more than the order subtotal.")
    loyalty_discount = loyalty.validate_points_redemption(
        customer,
        points_to_redeem,
        subtotal - discount_amount - reward_discount,
        loyalty_rules,
    )
    total_discount = money(discount_amount + reward_discount + loyalty_discount)
    taxable = subtotal - total_discount
    tax = money(taxable * tax_rate / Decimal("100"))
    total = money(taxable + tax)
    if total > MAX_MONEY:
        raise ValidationError("Order total exceeds the supported amount.")
    credit_due = Decimal("0")
    paid_amount = total
    change = Decimal("0")
    if deferred_payment:
        received = Decimal("0")
        paid_amount = Decimal("0")
    elif payment_method == Payment.Method.CREDIT:
        if not customer:
            raise ValidationError("Select a customer before charging the account on credit.")
        if not customer.allows_credit:
            raise ValidationError(f"{customer.name} is not enabled for customer credit.")
        if received != 0:
            raise ValidationError("Customer credit payments must not record a cash amount.")
        received = Decimal("0")
        paid_amount = Decimal("0")
        credit_due = total
    elif allow_partial_credit:
        if not customer:
            raise ValidationError("Select a customer before putting the remaining amount on credit.")
        if not customer.allows_credit:
            raise ValidationError(f"{customer.name} is not enabled for customer credit.")
        if received <= 0 or received >= total:
            raise ValidationError("Amount paid now must be greater than zero and less than the total.")
        paid_amount = received
        credit_due = money(total - paid_amount)
    elif payment_method != Payment.Method.CASH and received == 0:
        received = total
    elif received < total:
        raise ValidationError("Amount received must cover the total due.")
    if customer and credit_due:
        available_credit = max(
            Decimal("0"),
            money(customer.credit_limit - customer.credit_balance),
        )
        if credit_due > available_credit:
            raise ValidationError(f"{customer.name} has {available_credit} of credit available.")
    if payment_method == Payment.Method.CASH and not allow_partial_credit:
        change = money(received - total)

    ingredient_totals = {}
    recipes = {}
    for line in lines:
        product = line["product"]
        if product.pk not in recipes:
            recipes[product.pk] = list(product.recipe.select_related("ingredient").all())
        for recipe in recipes[product.pk]:
            used = recipe.quantity * line["stock_multiplier"] * line["quantity"]
            ingredient_totals[recipe.ingredient_id] = ingredient_totals.get(recipe.ingredient_id, Decimal("0")) + used
    ingredients = {
        ingredient.pk: ingredient
        for ingredient in Ingredient.objects.filter(pk__in=ingredient_totals).select_for_update()
    }
    for ingredient_id, amount in ingredient_totals.items():
        if ingredients[ingredient_id].stock < amount:
            raise ValidationError(
                f"Not enough {ingredients[ingredient_id].name} in stock "
                f"({ingredients[ingredient_id].stock} {ingredients[ingredient_id].unit} available)."
            )

    order = Order.objects.create(
        order_type=order_type,
        table=table,
        customer=customer,
        staff=staff,
        notes=notes.strip()[:500],
        subtotal=subtotal,
        discount=total_discount,
        loyalty_discount=loyalty_discount,
        loyalty_points_redeemed=points_to_redeem,
        reward_discount=reward_discount,
        tax=tax,
        total=total,
    )
    if points_to_redeem or reward_data:
        loyalty.redeem_for_new_order(
            order,
            customer,
            points=points_to_redeem,
            redemption_data=reward_data,
            staff=staff,
        )
    if table and table.is_reserved:
        table.is_reserved = False
        table.save(update_fields=["is_reserved"])
    created_lines = []
    for line in lines:
        product = line["product"]
        variant = line["variant"]
        order_item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            variant=variant,
            variant_name=variant.name if variant else "",
            quantity=line["quantity"],
            unit_price=line["unit_price"],
            line_total=money(line["unit_price"] * line["quantity"]),
            stock_deducted=product.stock_quantity is not None,
        )
        created_lines.append((order_item, line))
    for product in products:
        if product.stock_quantity is not None:
            product.stock_quantity -= product_quantities[product.pk]
            product.save(update_fields=["stock_quantity"])
    OrderItemAddon.objects.bulk_create(
        [
            OrderItemAddon(
                restaurant_id=order.restaurant_id,
                order_item=order_item,
                addon_name=addon.name,
                unit_price=addon.price,
            )
            for order_item, line in created_lines
            for addon in line["addons"]
        ]
    )
    OrderIngredient.objects.bulk_create(
        [
            OrderIngredient(
                restaurant_id=order.restaurant_id,
                order=order,
                ingredient=ingredients[ingredient_id],
                quantity=amount,
            )
            for ingredient_id, amount in ingredient_totals.items()
        ]
    )
    for ingredient_id, amount in ingredient_totals.items():
        ingredient = ingredients[ingredient_id]
        ingredient.stock -= amount
        ingredient.save(update_fields=["stock"])
        StockMovement.objects.create(
            ingredient=ingredient,
            kind=StockMovement.Kind.SALE,
            quantity=-amount,
            note=f"Order {order.number}",
            order=order,
            created_by=staff,
        )
    Payment.objects.create(
        order=order,
        method=payment_method,
        amount=total,
        paid_amount=paid_amount,
        credit_due=credit_due,
        amount_received=received,
        change=change,
        is_settled=not deferred_payment,
        paid_at=timezone.now(),
    )
    if credit_due:
        customer.credit_balance = money(customer.credit_balance + credit_due)
        customer.save(update_fields=["credit_balance"])
        CreditTransaction.objects.create(
            customer=customer,
            kind=CreditTransaction.Kind.CHARGE,
            amount=credit_due,
            balance_after=customer.credit_balance,
            order=order,
            note=f"Credit sale {order.number}" if paid_amount == 0 else f"Partial payment {order.number}",
            created_by=staff,
        )
    if not deferred_payment:
        loyalty.award_for_payment(order, customer, paid_amount, staff)
        order.refresh_from_db()
    return order


def create_order_for_later_payment(
    *,
    cart,
    order_type,
    discount,
    notes,
    staff,
    table_id=None,
    customer_id=None,
    loyalty_points_to_redeem=0,
    allow_active_table_orders=False,
    stamp_reward=None,
):
    return create_paid_order(
        cart=cart,
        order_type=order_type,
        payment_method="",
        amount_received="0",
        discount=discount,
        notes=notes,
        staff=staff,
        table_id=table_id,
        customer_id=customer_id,
        loyalty_points_to_redeem=loyalty_points_to_redeem,
        deferred_payment=True,
        allow_active_table_orders=allow_active_table_orders,
        stamp_reward=stamp_reward,
    )


@transaction.atomic
def collect_order_payment(
    *,
    order_id,
    payment_method,
    amount_received,
    staff,
    customer_id=None,
    allow_partial_credit=False,
    splits=None,
):
    try:
        order = Order.objects.select_for_update().get(pk=order_id)
        payment = Payment.objects.select_for_update().get(order=order)
    except (Order.DoesNotExist, Payment.DoesNotExist) as exc:
        raise ValidationError("This order is not available for payment.") from exc
    if order.status == Order.Status.CANCELLED:
        raise ValidationError("Cancelled orders cannot be paid.")
    if payment.is_settled:
        raise ValidationError("This order has already been paid.")
    unserved = [f"{item.quantity}× {item.display_name}" for item in order.items.filter(served=False)]
    if unserved:
        names = ", ".join(unserved[:5]) + (f" and {len(unserved) - 5} more" if len(unserved) > 5 else "")
        raise ValidationError(
            f"Not served yet: {names}. Tick each item as Served, or cancel it, before taking payment."
        )
    if payment_method not in Payment.Method.values:
        raise ValidationError("Choose a valid payment method.")
    if not isinstance(allow_partial_credit, bool):
        raise ValidationError("Partial credit setting must be true or false.")
    if allow_partial_credit and payment_method == Payment.Method.CREDIT:
        raise ValidationError("Choose cash, card, or digital to record a part payment.")
    cafe_settings = CafeSettings.objects.first()
    payment_enabled = {
        Payment.Method.CASH: cafe_settings.accept_cash if cafe_settings else True,
        Payment.Method.CARD: cafe_settings.accept_card if cafe_settings else True,
        Payment.Method.DIGITAL: cafe_settings.accept_digital if cafe_settings else True,
        Payment.Method.CREDIT: cafe_settings.accept_credit if cafe_settings else True,
    }
    is_split = payment_method == Payment.Method.SPLIT
    if is_split:
        splits = list(splits or [])
        if allow_partial_credit:
            raise ValidationError("A split bill already lets one person pay on credit.")
        if len(splits) < 2:
            raise ValidationError("Add at least two people to split the bill.")
        if any(not payment_enabled.get(method) for method, _ in splits):
            raise ValidationError("One of the chosen payment methods is disabled in cafe settings.")
        split_total = money(sum((amount for _, amount in splits), Decimal("0")))
        if split_total != payment.amount:
            difference = money(payment.amount - split_total)
            if difference > 0:
                raise ValidationError(f"The shares add up to {split_total}: {difference} of the bill is still unpaid.")
            raise ValidationError(f"The shares add up to {split_total}, which is {-difference} more than the bill.")
    elif not payment_enabled[payment_method]:
        raise ValidationError("This payment method is currently disabled in cafe settings.")
    split_credit = money(sum((amount for method, amount in splits if method == Payment.Method.CREDIT), Decimal("0"))) if is_split else Decimal("0")
    customer = None
    if customer_id:
        try:
            customer = Customer.objects.select_for_update().get(
                pk=parse_identifier(customer_id, "customer")
            )
        except Customer.DoesNotExist as exc:
            raise ValidationError("The selected customer does not exist.") from exc
    elif order.customer_id:
        customer = Customer.objects.select_for_update().get(pk=order.customer_id)
    if (order.loyalty_points_redeemed or order.reward_discount) and customer and customer.pk != order.customer_id:
        raise ValidationError(
            "This order used another customer's loyalty points, so its customer cannot be changed."
        )
    if (payment_method == Payment.Method.CREDIT or allow_partial_credit or split_credit) and not customer:
        raise ValidationError("Select a customer before adding the balance to customer credit.")
    try:
        received = money(Decimal(str(amount_received or "0")))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError("Payment amount must be a valid number.") from exc
    if not received.is_finite() or received < 0 or received > MAX_MONEY:
        raise ValidationError("Payment amount is outside the supported range.")
    credit_due = Decimal("0")
    paid_amount = payment.amount
    change = Decimal("0")
    if is_split:
        if split_credit:
            if not customer.allows_credit:
                raise ValidationError(f"{customer.name} is not enabled for customer credit.")
            available_credit = max(Decimal("0"), money(customer.credit_limit - customer.credit_balance))
            if split_credit > available_credit:
                raise ValidationError(f"{customer.name} has {available_credit} of credit available.")
        credit_due = split_credit
        paid_amount = money(payment.amount - split_credit)
        received = paid_amount
    elif payment_method == Payment.Method.CREDIT:
        if not customer.allows_credit:
            raise ValidationError(f"{customer.name} is not enabled for customer credit.")
        available_credit = max(Decimal("0"), money(customer.credit_limit - customer.credit_balance))
        if payment.amount > available_credit:
            raise ValidationError(f"{customer.name} has {available_credit} of credit available.")
        received = Decimal("0")
        paid_amount = Decimal("0")
        credit_due = payment.amount
    elif allow_partial_credit:
        if not customer.allows_credit:
            raise ValidationError(f"{customer.name} is not enabled for customer credit.")
        if received <= 0 or received >= payment.amount:
            raise ValidationError("Amount paid now must be greater than zero and less than the total.")
        paid_amount = received
        credit_due = money(payment.amount - paid_amount)
        available_credit = max(Decimal("0"), money(customer.credit_limit - customer.credit_balance))
        if credit_due > available_credit:
            raise ValidationError(f"{customer.name} has {available_credit} of credit available.")
    elif payment_method == Payment.Method.CASH and received < payment.amount:
        raise ValidationError("Cash received must cover the amount due.")
    elif payment_method != Payment.Method.CASH:
        received = payment.amount
    if payment_method == Payment.Method.CASH and not allow_partial_credit:
        change = money(received - payment.amount)

    payment.method = payment_method
    payment.paid_amount = paid_amount
    payment.credit_due = credit_due
    payment.amount_received = received
    payment.change = change
    payment.is_settled = True
    payment.paid_at = timezone.now()
    payment.save(
        update_fields=[
            "method",
            "paid_amount",
            "credit_due",
            "amount_received",
            "change",
            "is_settled",
            "paid_at",
        ]
    )
    if is_split:
        PaymentPart.objects.bulk_create(
            [
                PaymentPart(restaurant_id=payment.restaurant_id, payment=payment, method=method, amount=amount)
                for method, amount in splits
            ]
        )
    if customer and (customer_id or credit_due):
        if order.customer_id != customer.pk:
            order.customer = customer
            order.save(update_fields=["customer"])
    if credit_due:
        customer.credit_balance = money(customer.credit_balance + credit_due)
        customer.save(update_fields=["credit_balance"])
        CreditTransaction.objects.create(
            customer=customer,
            kind=CreditTransaction.Kind.CHARGE,
            amount=credit_due,
            balance_after=customer.credit_balance,
            order=order,
            note=(
                f"Split bill {order.number}" if is_split
                else f"Credit sale {order.number}" if paid_amount == 0
                else f"Partial payment {order.number}"
            ),
            created_by=staff,
        )
    order.loyalty_points_awarded_now, order.stamps_awarded_now = loyalty.award_for_payment(
        order, customer, paid_amount, staff
    )
    return order


@transaction.atomic
def change_order_status(order, new_status):
    transitions = {
        Order.Status.PENDING: {Order.Status.PREPARING, Order.Status.CANCELLED},
        Order.Status.PREPARING: {Order.Status.READY, Order.Status.CANCELLED},
        Order.Status.READY: {Order.Status.COMPLETED, Order.Status.CANCELLED},
    }
    order = Order.objects.select_for_update().get(pk=order.pk)
    credit_refund_due = Decimal("0")
    if new_status not in transitions.get(order.status, set()):
        raise ValidationError(f"Cannot change {order.get_status_display()} to that status.")
    if new_status == Order.Status.CANCELLED:
        stock_items = list(
            order.items.filter(stock_deducted=True).values("product_id", "quantity")
        )
        products = {
            product.pk: product
            for product in Product.objects.filter(
                pk__in=[item["product_id"] for item in stock_items]
            ).select_for_update()
        }
        for item in stock_items:
            product = products[item["product_id"]]
            if product.stock_quantity is not None:
                product.stock_quantity += item["quantity"]
                product.save(update_fields=["stock_quantity"])
        usages = list(order.ingredient_usages.select_related("ingredient"))
        ingredients = {
            ingredient.pk: ingredient
            for ingredient in Ingredient.objects.filter(
                pk__in=[usage.ingredient_id for usage in usages]
            ).select_for_update()
        }
        for usage in usages:
            ingredient = ingredients[usage.ingredient_id]
            amount = usage.quantity
            ingredient.stock += amount
            ingredient.save(update_fields=["stock"])
            StockMovement.objects.create(
                ingredient=ingredient,
                kind=StockMovement.Kind.ADJUSTMENT,
                quantity=amount,
                note=f"Cancelled order {order.number}",
                order=order,
            )
        if order.customer_id:
            loyalty.reverse_for_cancellation(order)
        if order.customer_id and order.payment.credit_due > 0:
            customer = Customer.objects.select_for_update().get(pk=order.customer_id)
            updated_fields = []
            if order.payment.credit_due > 0:
                # Only reverse what the customer still owes. If they already
                # repaid some of this order's credit, that money must be
                # refunded rather than turned into a negative balance.
                reversal = min(order.payment.credit_due, max(customer.credit_balance, Decimal("0")))
                credit_refund_due = money(order.payment.credit_due - reversal)
                if reversal > 0:
                    customer.credit_balance = money(customer.credit_balance - reversal)
                    updated_fields.append("credit_balance")
                    CreditTransaction.objects.create(
                        customer=customer,
                        kind=CreditTransaction.Kind.CANCELLATION,
                        amount=-reversal,
                        balance_after=customer.credit_balance,
                        order=order,
                        note=f"Reversed cancelled credit balance {order.number}",
                    )
            if updated_fields:
                customer.save(update_fields=updated_fields)
    order.status = new_status
    order.save(update_fields=["status"])
    order.credit_refund_due = credit_refund_due
    return order


@transaction.atomic
def set_order_item_served(item_id, served):
    """Tick (or untick) one item of an order as served to the table."""
    try:
        item = OrderItem.objects.select_for_update().select_related("order").get(pk=item_id)
    except OrderItem.DoesNotExist as exc:
        raise ValidationError("This item is no longer on the order.") from exc
    if item.order.status == Order.Status.CANCELLED:
        raise ValidationError("This order was cancelled.")
    item.served = bool(served)
    item.served_at = timezone.now() if item.served else None
    item.save(update_fields=["served", "served_at"])
    return item


@transaction.atomic
def cancel_order_item(item_id, staff):
    """Take an item that was not served off an unpaid order.

    Lowers the bill (keeping the order's discount and tax rate) and puts the
    item's stock and ingredients back. Returns the updated order and a label
    for the item that was removed.
    """
    try:
        order_id = OrderItem.objects.values_list("order_id", flat=True).get(pk=item_id)
        order = Order.objects.select_for_update().get(pk=order_id)
        item = OrderItem.objects.select_for_update().get(pk=item_id)
        payment = Payment.objects.select_for_update().get(order=order)
    except (OrderItem.DoesNotExist, Payment.DoesNotExist) as exc:
        raise ValidationError("This item is no longer on the order.") from exc
    # A completed order that is still unpaid is allowed: an item that never arrived
    # must come off the bill before payment can be taken.
    if order.status == Order.Status.CANCELLED:
        raise ValidationError("This order was already cancelled.")
    if payment.is_settled:
        raise ValidationError("This order is already paid. Use Refund instead.")
    if item.served:
        raise ValidationError(f"{item.display_name} was already served, so it cannot be cancelled.")
    if order.loyalty_points_redeemed or order.reward_discount:
        raise ValidationError("This order used loyalty points or a reward. Cancel the whole order instead.")
    if order.items.count() <= 1:
        raise ValidationError("This is the only item on the order. Cancel the whole order instead.")

    label = f"{item.quantity}× {item.display_name}"
    # Put the stock back.
    if item.stock_deducted:
        product = Product.objects.select_for_update().get(pk=item.product_id)
        if product.stock_quantity is not None:
            product.stock_quantity += item.quantity
            product.save(update_fields=["stock_quantity"])
    multiplier = item.variant.stock_multiplier if item.variant else Decimal("1")
    usages = {
        usage.ingredient_id: usage
        for usage in OrderIngredient.objects.select_for_update().filter(order=order)
    }
    for recipe in item.product.recipe.all():
        usage = usages.get(recipe.ingredient_id)
        if usage is None:
            continue
        amount = min(recipe.quantity * multiplier * item.quantity, usage.quantity)
        if amount <= 0:
            continue
        ingredient = Ingredient.objects.select_for_update().get(pk=recipe.ingredient_id)
        ingredient.stock += amount
        ingredient.save(update_fields=["stock"])
        StockMovement.objects.create(
            ingredient=ingredient,
            kind=StockMovement.Kind.ADJUSTMENT,
            quantity=amount,
            note=f"Cancelled {label} on order {order.number}",
            order=order,
            created_by=staff,
        )
        usage.quantity -= amount
        if usage.quantity > 0:
            usage.save(update_fields=["quantity"])
        else:
            usage.delete()

    # Work out the new bill, keeping the discount (up to the new subtotal) and the tax rate.
    old_taxable = order.subtotal - order.discount
    subtotal = money(order.subtotal - item.line_total)
    discount = min(order.discount, subtotal)
    taxable = subtotal - discount
    tax = money(order.tax * taxable / old_taxable) if old_taxable > 0 else Decimal("0")
    item.delete()
    order.subtotal = subtotal
    order.discount = discount
    order.tax = tax
    order.total = money(taxable + tax)
    order.save(update_fields=["subtotal", "discount", "tax", "total"])
    payment.amount = order.total
    payment.save(update_fields=["amount"])
    return order, label


@transaction.atomic
def set_order_discount(order_id, discount="0", percent=None):
    """Set the staff discount on an unpaid order, for example when the bill is being paid.

    Give an amount, or one of Order.DISCOUNT_PERCENTS (0 removes it) as percent. Replaces any earlier
    staff discount; points and stamp rewards stay on the bill.
    Tax and the amount due are worked out again. Returns the updated order.
    """
    try:
        amount = Decimal(str(discount or "0").strip() or "0")
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError("Discount must be a valid number.") from exc
    if not amount.is_finite() or amount < 0 or amount > MAX_MONEY:
        raise ValidationError("Discount must be zero or more, and not more than the bill.")
    amount = money(amount)
    try:
        order = Order.objects.select_for_update().get(pk=order_id)
        payment = Payment.objects.select_for_update().get(order=order)
    except (Order.DoesNotExist, Payment.DoesNotExist) as exc:
        raise ValidationError("This order is not available.") from exc
    if order.status == Order.Status.CANCELLED:
        raise ValidationError("This order was cancelled.")
    if payment.is_settled:
        raise ValidationError("This order is already paid, so its discount cannot be changed.")
    if percent:
        if str(percent) not in {str(choice) for choice in (0, *Order.DISCOUNT_PERCENTS)}:
            raise ValidationError("Choose one of the discount percentages shown.")
        amount = order.percent_discount(int(percent))
    rewards = order.loyalty_discount + order.reward_discount
    most = money(order.subtotal - rewards)
    if amount > most:
        raise ValidationError(f"Discount cannot be more than {most}.")

    cafe_settings = CafeSettings.objects.first()
    tax_rate = cafe_settings.tax_rate if cafe_settings else Decimal("0")
    old_taxable = order.subtotal - order.discount
    taxable = money(most - amount)
    if old_taxable > 0 and money(old_taxable * tax_rate / Decimal("100")) != order.tax:
        # The cafe's tax rate changed after this order was made: keep the order's own rate.
        tax = money(order.tax * taxable / old_taxable)
    else:
        tax = money(taxable * tax_rate / Decimal("100"))
    order.discount = money(rewards + amount)
    order.tax = tax
    order.total = money(taxable + tax)
    order.save(update_fields=["discount", "tax", "total"])
    payment.amount = order.total
    payment.save(update_fields=["amount"])
    return order


@transaction.atomic
def add_items_to_order(*, order_id, cart, staff, notes=""):
    """Add more items to an open, unpaid order (a table ordering another round).

    The new items get the next round number so the kitchen ticket and screens can
    show only what is new. Stock is taken, and the bill is worked out again with
    the order's discount kept and the cafe's tax rate. Returns (order, round).
    """
    if not isinstance(cart, list) or not cart:
        raise ValidationError("Add at least one item.")
    if len(cart) > 80:
        raise ValidationError("You cannot add more than 80 different items at once.")
    if not isinstance(notes, str):
        raise ValidationError("Order notes must be text.")
    try:
        order = Order.objects.select_for_update().get(pk=order_id)
        payment = Payment.objects.select_for_update().get(order=order)
    except (Order.DoesNotExist, Payment.DoesNotExist) as exc:
        raise ValidationError("This order is not available.") from exc
    if order.status == Order.Status.CANCELLED:
        raise ValidationError("This order was cancelled. Start a new order instead.")
    if payment.is_settled:
        raise ValidationError("This order is already paid. Start a new order instead.")

    lines, products, product_quantities, _sizes = _prepare_cart_lines(cart)
    added = money(sum((line["unit_price"] * line["quantity"] for line in lines), Decimal("0")))

    ingredient_totals = {}
    for line in lines:
        for recipe in line["product"].recipe.select_related("ingredient").all():
            used = recipe.quantity * line["stock_multiplier"] * line["quantity"]
            ingredient_totals[recipe.ingredient_id] = ingredient_totals.get(recipe.ingredient_id, Decimal("0")) + used
    ingredients = {
        ingredient.pk: ingredient
        for ingredient in Ingredient.objects.filter(pk__in=ingredient_totals).select_for_update()
    }
    for ingredient_id, amount in ingredient_totals.items():
        if ingredients[ingredient_id].stock < amount:
            raise ValidationError(
                f"Not enough {ingredients[ingredient_id].name} in stock "
                f"({ingredients[ingredient_id].stock} {ingredients[ingredient_id].unit} available)."
            )

    subtotal = money(order.subtotal + added)
    if subtotal > MAX_MONEY:
        raise ValidationError("Order subtotal exceeds the supported amount.")
    next_round = (order.items.aggregate(top=Max("round"))["top"] or 0) + 1
    for line in lines:
        product = line["product"]
        variant = line["variant"]
        order_item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            variant=variant,
            variant_name=variant.name if variant else "",
            quantity=line["quantity"],
            unit_price=line["unit_price"],
            line_total=money(line["unit_price"] * line["quantity"]),
            stock_deducted=product.stock_quantity is not None,
            round=next_round,
        )
        OrderItemAddon.objects.bulk_create(
            [
                OrderItemAddon(
                    restaurant_id=order.restaurant_id,
                    order_item=order_item,
                    addon_name=addon.name,
                    unit_price=addon.price,
                )
                for addon in line["addons"]
            ]
        )
    for product in products:
        if product.stock_quantity is not None:
            product.stock_quantity -= product_quantities[product.pk]
            product.save(update_fields=["stock_quantity"])
    for ingredient_id, amount in ingredient_totals.items():
        ingredient = ingredients[ingredient_id]
        ingredient.stock -= amount
        ingredient.save(update_fields=["stock"])
        usage, created = OrderIngredient.objects.get_or_create(
            order=order, ingredient=ingredient, defaults={"quantity": amount}
        )
        if not created:
            usage.quantity += amount
            usage.save(update_fields=["quantity"])
        StockMovement.objects.create(
            ingredient=ingredient,
            kind=StockMovement.Kind.SALE,
            quantity=-amount,
            note=f"Order {order.number} (added items)",
            order=order,
            created_by=staff,
        )

    cafe_settings = CafeSettings.objects.first()
    tax_rate = cafe_settings.tax_rate if cafe_settings else Decimal("0")
    taxable = subtotal - order.discount
    order.subtotal = subtotal
    order.tax = money(taxable * tax_rate / Decimal("100"))
    order.total = money(taxable + order.tax)
    update_fields = ["subtotal", "tax", "total"]
    notes = notes.strip()
    if notes:
        order.notes = (f"{order.notes} · {notes}" if order.notes else notes)[:500]
        update_fields.append("notes")
    # The kitchen has new food to make.
    if order.status in (Order.Status.READY, Order.Status.COMPLETED):
        order.status = Order.Status.PREPARING
        update_fields.append("status")
    order.save(update_fields=update_fields)
    payment.amount = order.total
    payment.save(update_fields=["amount"])
    return order, next_round
