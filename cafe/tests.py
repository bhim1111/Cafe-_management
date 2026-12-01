import json
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import (
    CafeSettings,
    CafeTable,
    Category,
    Customer,
    CreditTransaction,
    DailyCashClosing,
    Ingredient,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductAddon,
    Recipe,
    StaffProfile,
    StockMovement,
)
from .services import (
    change_order_status,
    collect_order_payment,
    create_order_for_later_payment,
    create_paid_order,
)


class POSWorkflowTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(username="cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.staff, role=StaffProfile.Role.CASHIER)
        self.category = Category.objects.create(name="Coffee")
        self.product = Product.objects.create(category=self.category, name="Flat white", price=Decimal("5.00"))
        self.ingredient = Ingredient.objects.create(
            name="Coffee beans",
            unit="g",
            stock=Decimal("100.000"),
            reorder_level=Decimal("10.000"),
        )
        Recipe.objects.create(product=self.product, ingredient=self.ingredient, quantity=Decimal("18.000"))
        CafeSettings.objects.create(name="Bean House", tax_rate=Decimal("10.00"))

    def checkout(self, **overrides):
        data = {
            "cart": [{"product_id": self.product.pk, "quantity": 2}],
            "order_type": Order.Type.TAKEAWAY,
            "payment_method": Payment.Method.CASH,
            "amount_received": "20.00",
            "discount": "1.00",
            "notes": "Oat milk",
            "staff": self.staff,
        }
        data.update(overrides)
        return create_paid_order(**data)

    def test_checkout_snapshots_price_deducts_recipe_and_records_change(self):
        order = self.checkout()
        self.product.price = Decimal("8.00")
        self.product.save()
        self.assertEqual(order.subtotal, Decimal("10.00"))
        self.assertEqual(order.tax, Decimal("0.90"))
        self.assertEqual(order.total, Decimal("9.90"))
        self.assertEqual(order.items.get().unit_price, Decimal("5.00"))
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.stock, Decimal("64.000"))
        self.assertEqual(order.payment.amount_received, Decimal("20.00"))
        self.assertEqual(order.payment.change, Decimal("10.10"))
        self.assertEqual(StockMovement.objects.filter(order=order, kind=StockMovement.Kind.SALE).count(), 1)

    def test_insufficient_inventory_rolls_back_order_and_payment(self):
        self.ingredient.stock = Decimal("10.000")
        self.ingredient.save()
        with self.assertRaises(ValidationError):
            self.checkout()
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_cash_received_must_cover_total(self):
        with self.assertRaisesMessage(ValidationError, "Amount received must cover the total due."):
            self.checkout(amount_received="1.00")
        self.assertFalse(Order.objects.exists())

    def test_disabled_payment_method_is_rejected(self):
        settings = CafeSettings.objects.get()
        settings.accept_card = False
        settings.save()
        with self.assertRaisesMessage(ValidationError, "This payment method is currently disabled"):
            self.checkout(payment_method=Payment.Method.CARD, amount_received="0")
        self.assertFalse(Order.objects.exists())

    def test_credit_sale_requires_customer_and_updates_receivable(self):
        customer = Customer.objects.create(
            name="Regular Creditor",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        order = self.checkout(
            payment_method=Payment.Method.CREDIT,
            amount_received="0",
            customer_id=customer.pk,
        )
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("9.90"))
        self.assertEqual(order.payment.method, Payment.Method.CREDIT)
        self.assertEqual(order.payment.amount_received, Decimal("0"))
        self.assertEqual(order.payment.paid_amount, Decimal("0"))
        self.assertEqual(order.payment.credit_due, Decimal("9.90"))
        self.assertEqual(customer.available_credit, Decimal("10.10"))
        self.assertEqual(
            CreditTransaction.objects.filter(customer=customer, order=order, kind="charge").count(),
            1,
        )

    def test_credit_sale_requires_registered_customer_and_credit_limit(self):
        with self.assertRaisesMessage(ValidationError, "Select a customer"):
            self.checkout(payment_method=Payment.Method.CREDIT, amount_received="0")
        customer = Customer.objects.create(
            name="Limited Creditor",
            allows_credit=True,
            credit_limit=Decimal("5.00"),
        )
        with self.assertRaisesMessage(ValidationError, "of credit available"):
            self.checkout(
                payment_method=Payment.Method.CREDIT,
                amount_received="0",
                customer_id=customer.pk,
            )

    def test_partial_payment_adds_only_remaining_balance_to_customer_credit(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("10.00"),
        )
        order = self.checkout(
            payment_method=Payment.Method.CASH,
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
        )
        customer.refresh_from_db()
        self.assertEqual(order.total, Decimal("9.90"))
        self.assertEqual(order.payment.amount, Decimal("9.90"))
        self.assertEqual(order.payment.paid_amount, Decimal("4.00"))
        self.assertEqual(order.payment.credit_due, Decimal("5.90"))
        self.assertEqual(order.payment.change, Decimal("0"))
        self.assertEqual(customer.credit_balance, Decimal("5.90"))
        charge = CreditTransaction.objects.get(customer=customer, order=order)
        self.assertEqual(charge.amount, Decimal("5.90"))

    def test_partial_payment_requires_customer_but_bypasses_credit_limit(self):
        with self.assertRaisesMessage(ValidationError, "Select a customer"):
            self.checkout(amount_received="4.00", allow_partial_credit=True)

        customer = Customer.objects.create(
            name="No-credit Customer",
            credit_limit=Decimal("0"),
        )
        order = self.checkout(
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
        )
        customer.refresh_from_db()
        self.assertTrue(customer.allows_credit)
        self.assertEqual(customer.credit_limit, Decimal("0"))
        self.assertEqual(customer.credit_balance, Decimal("5.90"))
        self.assertEqual(order.payment.credit_due, Decimal("5.90"))

    def test_partial_payment_rejects_zero_or_full_tender(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        for amount in ("0", "9.90", "20.00"):
            with self.subTest(amount=amount):
                with self.assertRaisesMessage(ValidationError, "greater than zero and less than the total"):
                    self.checkout(
                        amount_received=amount,
                        customer_id=customer.pk,
                        allow_partial_credit=True,
                    )

    def test_partial_payment_checkout_endpoint_preserves_settlement_split(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("checkout"),
            data=json.dumps(
                {
                    "items": [{"product_id": self.product.pk, "quantity": 2}],
                    "order_type": "takeaway",
                    "payment_method": "card",
                    "amount_received": "4.00",
                    "customer_id": customer.pk,
                    "allow_partial_credit": True,
                    "discount": "1.00",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        payment = Payment.objects.get()
        self.assertEqual(payment.paid_amount, Decimal("4.00"))
        self.assertEqual(payment.credit_due, Decimal("5.90"))

    def test_partial_payment_report_counts_collected_amount(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        self.checkout(
            payment_method=Payment.Method.CARD,
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse("reports"))
        card_total = next(payment["total"] for payment in response.context["payments"] if payment["method"] == Payment.Method.CARD)
        self.assertEqual(card_total, Decimal("4.00"))

    def test_partial_payment_due_is_shown_on_order_and_receipt(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        order = self.checkout(
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
        )
        self.client.force_login(self.staff)
        for route in ("order-detail", "receipt"):
            response = self.client.get(reverse(route, args=[order.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Added to customer credit")
            self.assertContains(response, "5.90")

    def test_order_payment_shows_credit_controls_for_enabled_customers(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
            customer_id=customer.pk,
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(response, 'name="allow_partial_credit"')
        self.assertContains(response, 'name="customer_id"')
        self.assertContains(response, customer.name)

    def test_cancelling_partial_payment_reverses_only_credit_due(self):
        customer = Customer.objects.create(
            name="Part-payment Customer",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        order = self.checkout(
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
        )
        change_order_status(order, Order.Status.PREPARING)
        change_order_status(order, Order.Status.CANCELLED)
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("0"))
        reversal = CreditTransaction.objects.get(
            customer=customer,
            order=order,
            kind=CreditTransaction.Kind.CANCELLATION,
        )
        self.assertEqual(reversal.amount, Decimal("-5.90"))

    def test_credit_sale_cancellation_reverses_customer_receivable(self):
        customer = Customer.objects.create(
            name="Creditor",
            allows_credit=True,
            credit_limit=Decimal("20.00"),
        )
        order = self.checkout(
            payment_method=Payment.Method.CREDIT,
            amount_received="0",
            customer_id=customer.pk,
        )
        change_order_status(order, Order.Status.PREPARING)
        change_order_status(order, Order.Status.CANCELLED)
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("0"))
        self.assertEqual(
            CreditTransaction.objects.filter(
                customer=customer,
                order=order,
                kind=CreditTransaction.Kind.CANCELLATION,
            ).count(),
            1,
        )

    def test_checkout_records_addons_and_historical_prices(self):
        addon = ProductAddon.objects.create(product=self.product, name="Oat milk", price=Decimal("0.75"))
        order = self.checkout(
            cart=[{"product_id": self.product.pk, "quantity": 1, "addon_ids": [addon.pk]}]
        )
        item = order.items.get()
        self.assertEqual(item.unit_price, Decimal("5.75"))
        self.assertEqual(item.addons.get().addon_name, "Oat milk")
        addon.price = Decimal("2.00")
        addon.save()
        self.assertEqual(order.items.get().addons.get().unit_price, Decimal("0.75"))

    def test_dine_in_requires_available_table(self):
        table = CafeTable.objects.create(number=1, seats=2)
        order = self.checkout(order_type=Order.Type.DINE_IN, table_id=table.pk)
        with self.assertRaisesMessage(ValidationError, "That table already has an active order."):
            self.checkout(order_type=Order.Type.DINE_IN, table_id=table.pk)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(order.table, table)

    def test_reserved_table_opens_dine_in_pos_and_clears_on_order(self):
        table = CafeTable.objects.create(number=3, seats=4, is_reserved=True)
        self.client.force_login(self.staff)
        tables = self.client.get(reverse("tables"))
        self.assertContains(tables, "Reserved")
        self.assertContains(tables, f'{reverse("pos")}?table={table.pk}')
        pos = self.client.get(reverse("pos"), {"table": table.pk})
        self.assertContains(pos, 'initialOrderType:"dine_in"')
        self.assertContains(pos, f'value="{table.pk}" selected')
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            discount="0",
            notes="",
            staff=self.staff,
            table_id=table.pk,
        )
        table.refresh_from_db()
        self.assertFalse(table.is_reserved)
        self.assertEqual(table.active_order, order)

    def test_cashier_can_reserve_and_release_available_table(self):
        table = CafeTable.objects.create(number=4, seats=2)
        self.client.force_login(self.staff)
        reserve = self.client.post(
            reverse("table-reservation", args=[table.pk]),
            {"action": "reserve"},
        )
        self.assertRedirects(reserve, reverse("tables"))
        table.refresh_from_db()
        self.assertTrue(table.is_reserved)
        release = self.client.post(
            reverse("table-reservation", args=[table.pk]),
            {"action": "release"},
        )
        self.assertRedirects(release, reverse("tables"))
        table.refresh_from_db()
        self.assertFalse(table.is_reserved)

    def test_pending_unpaid_order_can_edit_service_details(self):
        table = CafeTable.objects.create(number=5, seats=2)
        customer = Customer.objects.create(name="Edited Customer")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="Before edit",
            staff=self.staff,
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("order-edit", args=[order.pk]),
            {
                "order_type": Order.Type.DINE_IN,
                "table": table.pk,
                "customer": customer.pk,
                "notes": "Updated order note",
            },
        )
        self.assertRedirects(response, reverse("order-detail", args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.order_type, Order.Type.DINE_IN)
        self.assertEqual(order.table, table)
        self.assertEqual(order.customer, customer)
        self.assertEqual(order.notes, "Updated order note")

    def test_cancellation_restores_recipe_stock_once(self):
        order = self.checkout()
        self.assertEqual(order.ingredient_usages.get().quantity, Decimal("36.000"))
        change_order_status(order, Order.Status.PREPARING)
        Recipe.objects.filter(product=self.product, ingredient=self.ingredient).update(quantity=Decimal("3.000"))
        change_order_status(order, Order.Status.CANCELLED)
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.stock, Decimal("100.000"))
        self.assertEqual(
            StockMovement.objects.filter(order=order, kind=StockMovement.Kind.ADJUSTMENT).count(),
            1,
        )
        with self.assertRaises(ValidationError):
            change_order_status(order, Order.Status.CANCELLED)
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.stock, Decimal("100.000"))

    def test_checkout_endpoint_creates_a_single_paid_order(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("checkout"),
            data=json.dumps(
                {
                    "items": [{"product_id": self.product.pk, "quantity": 1}],
                    "order_type": "takeaway",
                    "payment_method": "card",
                    "discount": "0",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["order_number"].startswith("CB"))
        order = Order.objects.get()
        self.assertEqual(order.items.get().quantity, 1)
        self.assertEqual(order.payment.method, Payment.Method.CARD)
        self.assertEqual(Payment.objects.count(), 1)

    def test_confirming_order_saves_unpaid_order_for_later_payment(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("order-create"),
            data=json.dumps(
                {
                    "items": [{"product_id": self.product.pk, "quantity": 1}],
                    "order_type": "takeaway",
                    "discount": "0",
                    "notes": "Pay after lunch",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        order = Order.objects.get()
        self.assertFalse(order.payment.is_settled)
        self.assertEqual(order.payment.method, "")
        self.assertEqual(order.payment.amount, order.total)
        self.assertEqual(order.payment.paid_amount, Decimal("0"))
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.stock, Decimal("82.000"))

        detail = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(detail, "Unpaid")
        self.assertContains(detail, "Record payment")
        kitchen = self.client.get(reverse("kitchen"))
        self.assertContains(kitchen, order.number)
        self.assertContains(kitchen, "Payment due after order")
        orders = self.client.get(reverse("orders"))
        self.assertContains(orders, "Pay")
        self.assertContains(orders, "Edit details")

    def test_later_payment_settles_unpaid_order_once(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="1.00",
            notes="",
            staff=self.staff,
        )
        with self.assertRaisesMessage(ValidationError, "Cash received must cover the amount due."):
            collect_order_payment(
                order_id=order.pk,
                payment_method=Payment.Method.CASH,
                amount_received="1.00",
                staff=self.staff,
            )
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("order-pay", args=[order.pk]),
            {"payment_method": Payment.Method.CASH, "amount_received": "20.00"},
        )
        self.assertRedirects(response, reverse("order-detail", args=[order.pk]))
        order.payment.refresh_from_db()
        self.assertTrue(order.payment.is_settled)
        self.assertEqual(order.payment.method, Payment.Method.CASH)
        self.assertEqual(order.payment.paid_amount, Decimal("9.90"))
        self.assertEqual(order.payment.change, Decimal("10.10"))
        with self.assertRaisesMessage(ValidationError, "already been paid"):
            collect_order_payment(
                order_id=order.pk,
                payment_method=Payment.Method.CASH,
                amount_received="20.00",
                staff=self.staff,
            )

    def test_later_partial_payment_adds_remainder_to_customer_credit(self):
        customer = Customer.objects.create(name="Pay Later Customer")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="1.00",
            notes="",
            staff=self.staff,
            customer_id=customer.pk,
        )
        collect_order_payment(
            order_id=order.pk,
            payment_method=Payment.Method.CASH,
            amount_received="4.00",
            customer_id=customer.pk,
            allow_partial_credit=True,
            staff=self.staff,
        )
        customer.refresh_from_db()
        order.payment.refresh_from_db()
        self.assertEqual(order.payment.paid_amount, Decimal("4.00"))
        self.assertEqual(order.payment.credit_due, Decimal("5.90"))
        self.assertEqual(customer.credit_balance, Decimal("5.90"))
        self.assertTrue(customer.allows_credit)

    def test_unpaid_order_is_not_counted_as_revenue(self):
        create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
        )
        self.client.force_login(self.staff)
        dashboard = self.client.get(reverse("dashboard"))
        reports = self.client.get(reverse("reports"))
        self.assertEqual(dashboard.context["today_orders"], 1)
        self.assertEqual(dashboard.context["today_sales"], Decimal("0"))
        self.assertEqual(reports.context["order_count"], 1)
        self.assertEqual(reports.context["revenue"], Decimal("0"))

    def test_pos_requires_authentication_and_renders_for_staff(self):
        self.assertEqual(self.client.get(reverse("pos")).status_code, 302)
        self.client.force_login(self.staff)
        response = self.client.get(reverse("pos"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Flat white")
        self.assertContains(response, 'id="reviewOrderButton"')
        self.assertContains(response, 'id="confirmOrderButton"')
        self.assertContains(response, "Confirm &amp; save order")
        self.assertContains(response, reverse("order-create"))

    def test_pos_shows_uploaded_product_image(self):
        self.product.name = "MOMO"
        self.product.image = "products/momo.avif"
        self.product.save(update_fields=["name", "image"])
        self.client.force_login(self.staff)

        response = self.client.get(reverse("pos"))

        self.assertContains(response, 'src="/media/products/momo.avif"')
        self.assertContains(response, 'alt="MOMO"')

    def test_cashier_cannot_manage_products(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("product-add")).status_code, 403)

    def test_manager_can_archive_product_without_deleting_sales_history(self):
        manager = get_user_model().objects.create_user(username="manager", password="long-safe-password")
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        order = self.checkout()
        self.client.force_login(manager)
        response = self.client.post(reverse("product-archive", args=[self.product.pk]))
        self.assertRedirects(response, reverse("products"))
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_available)
        self.assertEqual(order.items.get().product_name, "Flat white")

    def test_kitchen_role_cannot_checkout(self):
        kitchen = get_user_model().objects.create_user(username="kitchen", password="long-safe-password")
        StaffProfile.objects.create(user=kitchen, role=StaffProfile.Role.KITCHEN)
        self.client.force_login(kitchen)
        response = self.client.post(
            reverse("checkout"),
            data=json.dumps({"items": []}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)


class PageSmokeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="manager",
            email="manager@example.test",
            password="long-safe-password",
        )
        self.client.force_login(self.user)

    def test_dashboard_and_operational_pages_render(self):
        for route in (
            "dashboard",
            "orders",
            "tables",
            "kitchen",
            "inventory",
            "expenses",
            "customers",
            "reports",
            "cash-closing",
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)

    def test_settings_logo_upload_is_saved_and_previewed(self):
        image_buffer = BytesIO()
        Image.new("RGB", (2, 2), color="brown").save(image_buffer, format="PNG")

        response = self.client.post(
            reverse("settings"),
            {
                "name": "Bean House",
                "logo": SimpleUploadedFile(
                    "cafe-logo.png",
                    image_buffer.getvalue(),
                    content_type="image/png",
                ),
                "phone": "",
                "address": "",
                "currency": "NPR",
                "tax_rate": "0.00",
                "receipt_footer": "Thank you for visiting!",
                "accept_cash": "on",
            },
        )

        self.assertRedirects(response, reverse("settings"))
        settings = CafeSettings.objects.get()
        self.addCleanup(settings.logo.delete, save=False)
        settings_page = self.client.get(reverse("settings"))
        self.assertContains(settings_page, f'src="{settings.logo.url}"')
        self.assertContains(settings_page, f'alt="{settings.name} logo"')

    def test_low_stock_alert_and_inventory_status_update_from_current_stock(self):
        Ingredient.objects.create(
            name="Coffee beans",
            unit="g",
            stock=Decimal("100.000"),
            reorder_level=Decimal("10.000"),
        )
        ingredient = Ingredient.objects.create(
            name="Oat milk",
            unit="L",
            stock=Decimal("3.000"),
            reorder_level=Decimal("3.000"),
        )
        dashboard = self.client.get(reverse("dashboard"))
        inventory = self.client.get(reverse("inventory"))
        self.assertEqual(dashboard.context["low_stock_count"], 1)
        self.assertContains(dashboard, "Low stock")
        self.assertContains(dashboard, "Oat milk")
        self.assertContains(dashboard, "Coffee beans")
        self.assertContains(dashboard, "In stock")
        self.assertContains(inventory, "Low stock alert")
        self.assertContains(inventory, "Low stock")
        self.assertContains(inventory, "Show low stock")

        low_stock = self.client.get(reverse("inventory"), {"stock_status": "low_stock"})
        self.assertEqual(
            list(low_stock.context["ingredients"].values_list("name", flat=True)),
            ["Oat milk"],
        )
        in_stock = self.client.get(reverse("inventory"), {"stock_status": "in_stock"})
        self.assertEqual(
            list(in_stock.context["ingredients"].values_list("name", flat=True)),
            ["Coffee beans"],
        )

        ingredient.stock = Decimal("0.000")
        ingredient.save(update_fields=["stock"])
        out_of_stock = self.client.get(reverse("inventory"))
        self.assertContains(out_of_stock, "Out of stock")
        self.assertEqual(out_of_stock.context["low_stock_count"], 1)
        filtered_low = self.client.get(reverse("inventory"), {"stock_status": "low_stock"})
        self.assertEqual(
            list(filtered_low.context["ingredients"].values_list("name", flat=True)),
            ["Oat milk"],
        )
        filtered_out = self.client.get(reverse("inventory"), {"stock_status": "out_of_stock"})
        self.assertEqual(
            list(filtered_out.context["ingredients"].values_list("name", flat=True)),
            ["Oat milk"],
        )

        ingredient.stock = Decimal("4.000")
        ingredient.save(update_fields=["stock"])
        replenished = self.client.get(reverse("inventory"))
        self.assertEqual(replenished.context["low_stock_count"], 0)
        self.assertNotContains(replenished, "Low stock alert")
        self.assertContains(replenished, "In stock")

    def test_dashboard_rolls_daily_totals_forward_without_deleting_order_history(self):
        today_order = Order.objects.create(
            total=Decimal("100.00"),
            created_at=timezone.now(),
        )
        Payment.objects.create(
            order=today_order,
            method=Payment.Method.CASH,
            amount=Decimal("100.00"),
            paid_amount=Decimal("100.00"),
        )
        yesterday_order = Order.objects.create(
            total=Decimal("50.00"),
            created_at=timezone.now() - timedelta(days=1),
        )

        dashboard = self.client.get(reverse("dashboard"))
        self.assertEqual(dashboard.context["today_sales"], Decimal("100.00"))
        self.assertEqual(dashboard.context["today_orders"], 1)
        self.assertEqual(list(dashboard.context["recent_orders"]), [today_order])

        history = self.client.get(reverse("orders"))
        self.assertContains(history, today_order.number)
        self.assertContains(history, yesterday_order.number)

    def test_daily_cash_closing_reconciles_cash_inflows_and_saves_history(self):
        cash_order = Order.objects.create(total=Decimal("100.00"))
        Payment.objects.create(
            order=cash_order,
            method=Payment.Method.CASH,
            amount=Decimal("100.00"),
            paid_amount=Decimal("90.00"),
            amount_received=Decimal("100.00"),
            change=Decimal("10.00"),
        )
        card_order = Order.objects.create(total=Decimal("50.00"))
        Payment.objects.create(
            order=card_order,
            method=Payment.Method.CARD,
            amount=Decimal("50.00"),
            paid_amount=Decimal("50.00"),
        )
        cancelled_order = Order.objects.create(
            total=Decimal("25.00"),
            status=Order.Status.CANCELLED,
        )
        Payment.objects.create(
            order=cancelled_order,
            method=Payment.Method.CASH,
            amount=Decimal("25.00"),
            paid_amount=Decimal("25.00"),
        )
        customer = Customer.objects.create(name="Cash repayment customer")
        CreditTransaction.objects.create(
            customer=customer,
            kind=CreditTransaction.Kind.PAYMENT,
            amount=Decimal("-5.00"),
            balance_after=Decimal("0"),
            method=Payment.Method.CASH,
        )

        response = self.client.post(
            reverse("cash-closing"),
            {
                "opening_cash": "20.00",
                "cash_paid_out": "10.00",
                "actual_cash": "105.00",
                "note": "Till counted",
            },
        )
        self.assertRedirects(response, reverse("cash-closing"))
        closing = DailyCashClosing.objects.get(business_date=timezone.localdate())
        self.assertEqual(closing.cash_sales, Decimal("90.00"))
        self.assertEqual(closing.cash_credit_repayments, Decimal("5.00"))
        self.assertEqual(closing.expected_cash, Decimal("105.00"))
        self.assertEqual(closing.actual_cash, Decimal("105.00"))
        self.assertEqual(closing.variance, Decimal("0.00"))
        self.assertEqual(closing.closed_by, self.user)
        history = self.client.get(reverse("cash-closing"))
        self.assertContains(history, "Till counted")

    def test_daily_cash_closing_updates_same_day_record_and_rejects_impossible_payout(self):
        url = reverse("cash-closing")
        payload = {
            "opening_cash": "10.00",
            "cash_paid_out": "0.00",
            "actual_cash": "10.00",
            "note": "",
        }
        self.assertRedirects(self.client.post(url, payload), url)
        payload["actual_cash"] = "9.00"
        self.assertRedirects(self.client.post(url, payload), url)
        self.assertEqual(DailyCashClosing.objects.count(), 1)
        self.assertEqual(
            DailyCashClosing.objects.get().variance,
            Decimal("-1.00"),
        )

        invalid = self.client.post(
            url,
            {
                "opening_cash": "0",
                "cash_paid_out": "1",
                "actual_cash": "0",
                "note": "",
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(DailyCashClosing.objects.count(), 1)
        self.assertEqual(
            DailyCashClosing.objects.get().cash_paid_out,
            Decimal("0.00"),
        )

    def test_receipt_is_printable_and_authenticated(self):
        category = Category.objects.create(name="Tea")
        product = Product.objects.create(category=category, name="Masala chai", price=Decimal("3.50"))
        order = create_paid_order(
            cart=[{"product_id": product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            payment_method=Payment.Method.CASH,
            amount_received="5.00",
            discount="0",
            notes="",
            staff=self.user,
        )
        response = self.client.get(reverse("receipt", args=[order.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Masala chai")
        self.assertContains(response, "Print receipt")

    def test_public_signup_is_disabled(self):
        response = self.client.get("/signup/")
        self.assertEqual(response.status_code, 404)
        login_page = self.client.get(reverse("login"))
        self.assertNotContains(login_page, "Create an account")

    def test_admin_can_render_completion_pages(self):
        for route in ("staff", "addons", "table-add", "ingredient-add", "supplier-add", "recipe-add", "addon-add"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)

    def test_admin_can_create_edit_and_archive_table(self):
        create = self.client.post(
            reverse("table-add"),
            {"number": 7, "seats": 4, "is_active": "on"},
        )
        self.assertEqual(create.status_code, 302)
        table = CafeTable.objects.get(number=7)
        self.assertEqual(table.seats, 4)
        update = self.client.post(
            reverse("table-edit", args=[table.pk]),
            {"number": 8, "seats": 6, "is_active": "on"},
        )
        self.assertEqual(update.status_code, 302)
        table.refresh_from_db()
        self.assertEqual((table.number, table.seats), (8, 6))
        archive = self.client.post(reverse("table-archive", args=[table.pk]))
        self.assertEqual(archive.status_code, 302)
        table.refresh_from_db()
        self.assertFalse(table.is_active)

    def test_credit_repayment_reduces_customer_balance(self):
        customer = Customer.objects.create(
            name="Creditor",
            allows_credit=True,
            credit_limit=Decimal("100.00"),
            credit_balance=Decimal("25.00"),
        )
        response = self.client.post(
            reverse("credit-repayment", args=[customer.pk]),
            {"amount": "10.00", "method": "cash"},
        )
        self.assertEqual(response.status_code, 302)
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("15.00"))
        transaction = CreditTransaction.objects.get(customer=customer)
        self.assertEqual(transaction.kind, CreditTransaction.Kind.PAYMENT)
        self.assertEqual(transaction.balance_after, Decimal("15.00"))

    def test_credit_management_page_and_balance_adjustment_render(self):
        customer = Customer.objects.create(
            name="Managed Creditor",
            allows_credit=True,
            credit_limit=Decimal("100.00"),
            credit_balance=Decimal("20.00"),
        )
        response = self.client.get(reverse("credits"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Managed Creditor")
        response = self.client.post(
            reverse("credit-adjustment", args=[customer.pk]),
            {"amount": "-5.00", "note": "Approved write-down"},
        )
        self.assertEqual(response.status_code, 302)
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("15.00"))
        self.assertEqual(
            CreditTransaction.objects.get(customer=customer).kind,
            CreditTransaction.Kind.ADJUSTMENT,
        )
