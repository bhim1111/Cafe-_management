import base64
import json
import re
import smtplib
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from urllib.error import HTTPError
from unittest import mock
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail
from django.core.mail import EmailMessage
from django.db.models import Sum
from django.conf import settings
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from PIL import Image

from .models import (
    LoyaltySettings,
    OTPVerification,
    PointsTransaction,
    Refund,
    Reward,
    RewardRedemption,
    Employee,
    Payslip,
    CafeSettings,
    CafeTable,
    Category,
    Customer,
    CreditTransaction,
    DailyCashClosing,
    Expense,
    Ingredient,
    Order,
    OrderItem,
    Payment,
    Product,
    ProductAddon,
    ProductVariant,
    Recipe,
    Restaurant,
    RestaurantSubscription,
    StaffAttendance,
    StaffProfile,
    Supplier,
    StockMovement,
    SubscriptionEvent,
    RewardClaim,
)
from .email_backends import ResendEmailBackend
from .services import (
    cash_sales_for_date,
    change_order_status,
    collect_order_payment,
    create_order_for_later_payment,
    cancel_order_item,
    create_paid_order,
)
from .tenant_context import restaurant_context



def serve_items(order):
    """Tick every item as served, which payment requires."""
    OrderItem.objects.filter(order=order).update(served=True)


class POSWorkflowTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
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
        CafeSettings.objects.update(name="Bean House", tax_rate=Decimal("10.00"))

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

    def login_as_manager(self):
        manager = get_user_model().objects.create_user(
            username="workflow-manager",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        self.client.force_login(manager)

    def test_qr_menu_is_available_without_staff_login_and_hides_unavailable_products(self):
        table = CafeTable.objects.create(number=12)
        unavailable = Product.objects.create(
            category=self.category,
            name="Unavailable drink",
            price=Decimal("3.00"),
            is_available=False,
        )
        out_of_stock = Product.objects.create(
            category=self.category,
            name="Sold out drink",
            price=Decimal("3.00"),
            stock_quantity=0,
        )

        response = self.client.get(reverse("qr-menu", kwargs={"token": table.qr_token}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.product.name)
        self.assertNotContains(response, unavailable.name)
        self.assertNotContains(response, out_of_stock.name)
        self.assertContains(response, table.display_name)
        self.assertContains(response, 'id="guestMenuSearch"')
        self.assertContains(response, 'aria-controls="guestMenuItems"')

    def test_item_hidden_from_qr_menu_still_sells_in_the_pos(self):
        table = CafeTable.objects.create(number=21)
        hidden = Product.objects.create(
            category=self.category, name="Staff-only special", price=Decimal("4.00"), show_on_qr_menu=False
        )

        menu = self.client.get(reverse("qr-menu", kwargs={"token": table.qr_token}))
        self.assertContains(menu, self.product.name)
        self.assertNotContains(menu, hidden.name)

        order = self.checkout(cart=[{"product_id": hidden.pk, "quantity": 1}])
        self.assertEqual(order.items.get().product, hidden)

    def test_category_with_only_hidden_items_is_left_off_the_qr_menu(self):
        table = CafeTable.objects.create(number=22)
        secret = Category.objects.create(name="Back bar")
        Product.objects.create(category=secret, name="Off-menu tonic", price=Decimal("2.00"), show_on_qr_menu=False)

        menu = self.client.get(reverse("qr-menu", kwargs={"token": table.qr_token}))

        self.assertNotContains(menu, "Back bar")

    def test_qr_order_refuses_a_hidden_item_and_keeps_the_rest_of_the_basket(self):
        table = CafeTable.objects.create(number=23)
        hidden = Product.objects.create(
            category=self.category, name="Staff-only special", price=Decimal("4.00"), show_on_qr_menu=False
        )

        response = self.client.post(
            reverse("qr-menu", kwargs={"token": table.qr_token}),
            {
                "items": json.dumps(
                    [{"product_id": self.product.pk, "quantity": 1}, {"product_id": hidden.pk, "quantity": 1}]
                ),
                "notes": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Staff-only special can&#x27;t be ordered from the QR menu")
        self.assertFalse(Order.objects.filter(table=table).exists())
        self.assertEqual(response.context["initial_cart"], [{"product_id": self.product.pk, "quantity": 1}])

    def test_manager_can_hide_and_show_an_item_on_the_qr_menu(self):
        self.login_as_manager()
        toggle_url = reverse("product-qr-toggle", kwargs={"pk": self.product.pk})

        products_page = self.client.get(reverse("products"))
        self.assertContains(products_page, toggle_url)

        self.client.post(toggle_url, {"show": "0"})
        self.product.refresh_from_db()
        self.assertFalse(self.product.show_on_qr_menu)
        self.assertTrue(self.product.is_available)

        self.client.post(toggle_url, {"show": "1"})
        self.product.refresh_from_db()
        self.assertTrue(self.product.show_on_qr_menu)

    def test_cashier_cannot_change_the_qr_menu(self):
        self.client.force_login(self.staff)

        response = self.client.post(reverse("product-qr-toggle", kwargs={"pk": self.product.pk}), {"show": "0"})

        self.assertIn(response.status_code, (302, 403))
        self.product.refresh_from_db()
        self.assertTrue(self.product.show_on_qr_menu)

    def test_customer_menu_has_a_table_scoped_install_manifest(self):
        table = CafeTable.objects.create(number=17)
        menu_url = reverse("qr-menu", kwargs={"token": table.qr_token})

        page = self.client.get(menu_url)
        manifest_response = self.client.get(reverse("qr-manifest", kwargs={"token": table.qr_token}))

        self.assertContains(page, f'<link rel="manifest" href="{reverse("qr-manifest", kwargs={"token": table.qr_token})}">')
        self.assertEqual(manifest_response.status_code, 200)
        self.assertEqual(manifest_response["Content-Type"], "application/manifest+json")
        self.assertEqual(manifest_response.json()["name"], "Bean House")
        self.assertEqual(manifest_response.json()["start_url"], menu_url)
        self.assertEqual(manifest_response.json()["scope"], menu_url)
        self.assertEqual(manifest_response.json()["icons"][0]["type"], "image/svg+xml")
        self.assertIn("192x192", [icon["sizes"] for icon in manifest_response.json()["icons"]])
        self.assertIn("512x512", [icon["sizes"] for icon in manifest_response.json()["icons"]])
        self.assertContains(page, reverse("qr-service-worker", kwargs={"token": table.qr_token}))
        self.assertContains(page, 'id="guestInstallGuide"')
        self.assertContains(page, "beforeinstallprompt")
        self.assertContains(page, "In Safari, tap Share, then choose Add to Home Screen.")
        # The customer menu carries the cafe's own brand, never the platform's.
        self.assertNotContains(page, "bmestro")
        self.assertNotContains(page, "Bmestro")
        self.assertNotContains(page, "bm-mark")
        self.assertNotIn("bmestro", manifest_response.content.decode().lower())

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_customer_service_worker_has_a_safe_offline_fallback(self):
        table = CafeTable.objects.create(number=18)

        response = self.client.get(reverse("qr-service-worker", kwargs={"token": table.qr_token}))
        script = b"".join(response.streaming_content).decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/javascript")
        self.assertIn("ask staff to check whether it reached the kitchen", script)
        self.assertIn('request.method !== "GET" && request.method !== "POST"', script)
        self.assertIn('status: 503', script)

    def test_qr_guest_order_is_unpaid_and_sent_to_the_kitchen(self):
        table = CafeTable.objects.create(number=13)

        response = self.client.post(
            reverse("qr-menu", kwargs={"token": table.qr_token}),
            {
                "items": json.dumps([{"product_id": self.product.pk, "quantity": 2}]),
                "notes": "No sugar",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "has been sent to the kitchen")
        order = Order.objects.get(table=table)
        self.assertIsNone(order.staff)
        self.assertEqual(order.notes, "QR guest order: No sugar")
        self.assertEqual(order.order_type, Order.Type.DINE_IN)
        self.assertFalse(order.payment.is_settled)
        self.assertEqual(order.payment.paid_amount, Decimal("0"))
        self.ingredient.refresh_from_db()
        self.assertEqual(self.ingredient.stock, Decimal("64.000"))

    def test_qr_guest_can_send_an_additional_order_to_an_occupied_table(self):
        table = CafeTable.objects.create(number=14)
        create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            discount="0",
            notes="",
            staff=self.staff,
            table_id=table.pk,
        )

        response = self.client.post(
            reverse("qr-menu", kwargs={"token": table.qr_token}),
            {"items": json.dumps([{"product_id": self.product.pk, "quantity": 1}])},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Order.objects.filter(table=table).count(), 2)

    def test_qr_menu_is_disabled_for_inactive_tables(self):
        table = CafeTable.objects.create(number=15, is_active=False)

        response = self.client.get(reverse("qr-menu", kwargs={"token": table.qr_token}))
        manifest_response = self.client.get(reverse("qr-manifest", kwargs={"token": table.qr_token}))
        worker_response = self.client.get(reverse("qr-service-worker", kwargs={"token": table.qr_token}))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(manifest_response.status_code, 404)
        self.assertEqual(worker_response.status_code, 404)

    def test_table_qr_image_requires_login_and_renders_svg_for_staff(self):
        table = CafeTable.objects.create(number=16)
        url = reverse("table-qr", kwargs={"token": table.qr_token})

        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.staff)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/svg+xml")
        self.assertIn(b"<svg", response.content)

    def test_orders_screen_payment_filters_select_matching_orders(self):
        unpaid_order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
        )
        paid_order = self.checkout()
        self.client.force_login(self.staff)

        unpaid_response = self.client.get(reverse("orders"), {"payment": "unpaid"})
        paid_response = self.client.get(reverse("orders"), {"payment": "paid"})
        searched_response = self.client.get(
            reverse("orders"),
            {"payment": "unpaid", "q": unpaid_order.number},
        )

        self.assertContains(unpaid_response, unpaid_order.number)
        self.assertNotContains(unpaid_response, paid_order.number)
        self.assertEqual(unpaid_response.context["selected_order"].pk, unpaid_order.pk)
        self.assertContains(unpaid_response, f"?payment=unpaid&amp;order={unpaid_order.pk}")
        self.assertContains(unpaid_response, "Amount due")
        self.assertContains(unpaid_response, "Save payment")
        self.assertContains(unpaid_response, "Status")
        self.assertContains(paid_response, paid_order.number)
        self.assertNotContains(paid_response, unpaid_order.number)
        self.assertEqual(paid_response.context["selected_order"].pk, paid_order.pk)
        self.assertEqual(unpaid_response.context["unpaid_total"], unpaid_order.total)
        self.assertEqual(searched_response.context["page_obj"].paginator.count, 1)
        self.assertEqual(searched_response.context["selected_order"].pk, unpaid_order.pk)
        self.assertContains(searched_response, 'aria-label="Search orders by number, customer, phone, or table"')
        self.assertContains(
            searched_response,
            f"?payment=unpaid&amp;q={unpaid_order.number}&amp;order={unpaid_order.pk}",
        )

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

    def test_checkout_deducts_finished_product_stock_and_cancellation_restores_it(self):
        self.product.stock_quantity = 3
        self.product.save(update_fields=["stock_quantity"])

        order = self.checkout()

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 1)
        self.assertTrue(order.items.get().stock_deducted)
        change_order_status(order, Order.Status.PREPARING)
        change_order_status(order, Order.Status.CANCELLED)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 3)

    def test_checkout_rejects_more_finished_product_units_than_stock(self):
        self.product.stock_quantity = 1
        self.product.save(update_fields=["stock_quantity"])

        with self.assertRaisesMessage(ValidationError, "Not enough Flat white in stock (1 available)."):
            self.checkout()

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 1)
        self.assertFalse(Order.objects.exists())

    def test_pos_starts_on_dine_in_when_the_cafe_has_tables(self):
        self.client.force_login(self.staff)
        CafeTable.objects.update(is_active=False)
        self.assertContains(self.client.get(reverse("pos")), 'initialOrderType:"takeaway"')
        CafeTable.objects.create(number=61, name="Window", seats=2)
        page = self.client.get(reverse("pos"))
        self.assertContains(page, 'initialOrderType:"dine_in"')
        self.assertContains(page, 'class="order-type active" data-type="dine_in"')
        self.assertContains(page, 'aria-describedby="tableError" class="form-select "')

    def test_touch_layer_is_loaded_for_staff_and_customers(self):
        table = CafeTable.objects.create(number=71, name="Garden", seats=2)
        self.client.force_login(self.staff)
        for url in (reverse("pos"), reverse("orders"), reverse("qr-menu", kwargs={"token": table.qr_token})):
            page = self.client.get(url)
            self.assertContains(page, "cafe/touch")
            self.assertContains(page, "viewport-fit=cover")

    def test_qr_menu_has_category_row_and_hides_the_empty_order_box(self):
        table = CafeTable.objects.create(number=72)
        other = Category.objects.create(name="Bakery corner")
        Product.objects.create(category=other, name="Plain bun", price=Decimal("2.00"))

        menu = self.client.get(reverse("qr-menu", kwargs={"token": table.qr_token}))

        self.assertContains(menu, f'href="#menu-{other.pk}"')
        self.assertContains(menu, f'id="menu-{other.pk}"')
        self.assertContains(menu, 'class="guest-cart is-empty"')
        self.assertNotContains(menu, "Bmestro")

    def test_kitchen_ticket_leads_with_the_table_name(self):
        table = CafeTable.objects.create(number=73, name="Window seat", seats=2)
        order = self.checkout(cart=[{"product_id": self.product.pk, "quantity": 1}])
        Order.objects.filter(pk=order.pk).update(
            order_type=Order.Type.DINE_IN, table=table, status=Order.Status.PENDING
        )
        self.login_as_manager()
        kitchen = self.client.get(reverse("kitchen"))
        self.assertContains(kitchen, '<span class="ticket-number">Window seat</span>', html=True)
        self.assertContains(kitchen, f"#{order.short_number}")

    def test_page_fade_in_does_not_trap_the_phone_order_sheet(self):
        # A fade that keeps its end state puts the sheet behind its backdrop, so Send order cannot be tapped.
        css = (settings.BASE_DIR / "static/cafe/theme.css").read_text()
        rule = re.search(r"animation: ds-rise ([^;]+);", css).group(1)
        self.assertNotRegex(rule, "both|forwards")

    def test_pos_hides_out_of_stock_finished_products(self):
        out_of_stock = Product.objects.create(
            category=self.category,
            name="Sold out drink",
            price=Decimal("3.00"),
            stock_quantity=0,
        )
        self.client.force_login(self.staff)

        response = self.client.get(reverse("pos"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.product.name)
        self.assertNotContains(response, out_of_stock.name)
        self.login_as_manager()
        products_response = self.client.get(reverse("products"))
        self.assertContains(products_response, "Stock on hand")
        self.assertContains(products_response, "Out of stock")

    def test_recipe_form_shows_products_and_ingredients_for_current_restaurant(self):
        self.login_as_manager()

        response = self.client.get(reverse("recipe-add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'value="{self.product.pk}">{self.product.name}</option>')
        self.assertContains(
            response,
            f'value="{self.ingredient.pk}">{self.ingredient.name} ({self.ingredient.stock} {self.ingredient.unit})</option>',
        )

    def test_ingredient_active_checkbox_renders_checked_and_unchecked_states(self):
        self.login_as_manager()
        edit_url = reverse("ingredient-edit", kwargs={"pk": self.ingredient.pk})

        response = self.client.get(edit_url)
        content = response.content.decode()
        self.assertRegex(
            content,
            r'<input[^>]*type="checkbox"[^>]*name="is_active"[^>]*class="form-check-input"[^>]*checked',
        )

        self.ingredient.is_active = False
        self.ingredient.save(update_fields=["is_active"])
        response = self.client.get(edit_url)
        content = response.content.decode()
        self.assertRegex(
            content,
            r'<input[^>]*type="checkbox"[^>]*name="is_active"[^>]*class="form-check-input"',
        )
        self.assertNotRegex(
            content,
            r'<input[^>]*type="checkbox"[^>]*name="is_active"[^>]*class="form-check-input"[^>]*checked',
        )

    def test_paid_customer_order_awards_loyalty_points(self):
        customer = Customer.objects.create(name="Loyal Customer")

        order = self.checkout(customer_id=customer.pk)

        customer.refresh_from_db()
        self.assertEqual(order.loyalty_points_earned, 9)
        self.assertEqual(customer.loyalty_points, 9)

    def test_redeemed_points_discount_order_and_are_restored_on_cancellation(self):
        customer = Customer.objects.create(name="Rewards Customer", loyalty_points=100)

        order = self.checkout(customer_id=customer.pk, loyalty_points_to_redeem=100)

        customer.refresh_from_db()
        self.assertEqual(order.discount, Decimal("2.00"))
        self.assertEqual(order.loyalty_discount, Decimal("1.00"))
        self.assertEqual(order.total, Decimal("8.80"))
        self.assertEqual(order.loyalty_points_redeemed, 100)
        self.assertEqual(order.loyalty_points_earned, 8)
        self.assertEqual(customer.loyalty_points, 8)

        change_order_status(order, Order.Status.CANCELLED)

        customer.refresh_from_db()
        self.assertEqual(customer.loyalty_points, 100)

    def test_cancelling_related_orders_does_not_restore_spent_points_twice(self):
        customer = Customer.objects.create(name="Cancelled Rewards Customer")
        earned_order = self.checkout(customer_id=customer.pk)
        redeemed_order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
            customer_id=customer.pk,
            loyalty_points_to_redeem=earned_order.loyalty_points_earned,
        )

        change_order_status(earned_order, Order.Status.CANCELLED)
        self.assertEqual(Customer.objects.get(pk=customer.pk).available_loyalty_points, 0)
        change_order_status(redeemed_order, Order.Status.CANCELLED)

        customer.refresh_from_db()
        self.assertEqual(customer.loyalty_points, 0)

    def test_deferred_order_awards_points_when_payment_is_collected(self):
        customer = Customer.objects.create(name="Pay Later Rewards Customer")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
            customer_id=customer.pk,
        )
        self.assertEqual(customer.loyalty_points, 0)

        serve_items(order)
        collect_order_payment(
            order_id=order.pk,
            payment_method=Payment.Method.CARD,
            amount_received="0",
            staff=self.staff,
        )

        customer.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.loyalty_points_earned, 5)
        self.assertEqual(customer.loyalty_points, 5)

    def test_redeeming_points_requires_a_customer_with_sufficient_balance(self):
        with self.assertRaisesMessage(ValidationError, "Select a customer before redeeming loyalty points."):
            self.checkout(loyalty_points_to_redeem=1)

        customer = Customer.objects.create(name="No Rewards")
        with self.assertRaisesMessage(ValidationError, "does not have enough loyalty points"):
            self.checkout(customer_id=customer.pk, loyalty_points_to_redeem=1)
        self.assertFalse(Order.objects.exists())

    def test_pos_order_endpoint_redeems_selected_customer_points(self):
        customer = Customer.objects.create(name="POS Rewards Customer", loyalty_points=100)
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse("order-create"),
            data=json.dumps(
                {
                    "items": [{"product_id": self.product.pk, "quantity": 1}],
                    "order_type": "takeaway",
                    "discount": "0",
                    "customer_id": customer.pk,
                    "loyalty_points_to_redeem": 100,
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        order = Order.objects.get()
        customer.refresh_from_db()
        self.assertEqual(order.total, Decimal("4.40"))
        self.assertEqual(order.loyalty_points_redeemed, 100)
        self.assertEqual(customer.loyalty_points, 0)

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

    def test_partial_payment_requires_credit_customer_within_limit(self):
        with self.assertRaisesMessage(ValidationError, "Select a customer"):
            self.checkout(amount_received="4.00", allow_partial_credit=True)

        no_credit = Customer.objects.create(name="No-credit Customer", credit_limit=Decimal("100"))
        with self.assertRaisesMessage(ValidationError, "not enabled for customer credit"):
            self.checkout(amount_received="4.00", customer_id=no_credit.pk, allow_partial_credit=True)
        no_credit.refresh_from_db()
        self.assertFalse(no_credit.allows_credit)
        self.assertEqual(no_credit.credit_balance, Decimal("0"))

        low_limit = Customer.objects.create(
            name="Low-limit Customer", allows_credit=True, credit_limit=Decimal("5.00")
        )
        with self.assertRaisesMessage(ValidationError, "5.00 of credit available"):
            self.checkout(amount_received="4.00", customer_id=low_limit.pk, allow_partial_credit=True)
        low_limit.refresh_from_db()
        self.assertEqual(low_limit.credit_balance, Decimal("0"))

        order = self.checkout(amount_received="5.00", customer_id=low_limit.pk, allow_partial_credit=True)
        low_limit.refresh_from_db()
        self.assertEqual(low_limit.credit_balance, Decimal("4.90"))
        self.assertEqual(order.payment.credit_due, Decimal("4.90"))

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
        self.login_as_manager()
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
        self.assertContains(response, "Amount due")
        self.assertContains(response, "Save payment")
        self.assertContains(response, "Split payment or use customer credit")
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
        self.login_as_manager()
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

        self.login_as_manager()
        detail = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(detail, "Unpaid")
        self.assertContains(detail, "Collect payment")
        kitchen = self.client.get(reverse("kitchen"))
        self.assertContains(kitchen, order.number)
        self.assertContains(kitchen, "Payment due after order")
        orders = self.client.get(reverse("orders"))
        self.assertContains(orders, "Save payment")
        self.assertContains(orders, "Edit details")

    def test_later_payment_settles_unpaid_order_once(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="1.00",
            notes="",
            staff=self.staff,
        )
        serve_items(order)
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

    def test_later_card_payment_uses_full_balance_without_amount_field(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
        )
        self.client.force_login(self.staff)
        serve_items(order)
        response = self.client.post(
            reverse("order-pay", args=[order.pk]),
            {"payment_method": Payment.Method.CARD},
        )

        self.assertRedirects(response, reverse("order-detail", args=[order.pk]))
        order.payment.refresh_from_db()
        self.assertTrue(order.payment.is_settled)
        self.assertEqual(order.payment.method, Payment.Method.CARD)
        self.assertEqual(order.payment.paid_amount, order.total)

    def test_later_partial_payment_adds_remainder_to_customer_credit(self):
        customer = Customer.objects.create(
            name="Pay Later Customer", allows_credit=True, credit_limit=Decimal("50.00")
        )
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="1.00",
            notes="",
            staff=self.staff,
            customer_id=customer.pk,
        )
        serve_items(order)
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

    def test_later_partial_payment_respects_credit_switch_and_limit(self):
        def later_order():
            return create_order_for_later_payment(
                cart=[{"product_id": self.product.pk, "quantity": 2}],
                order_type=Order.Type.TAKEAWAY,
                discount="1.00",
                notes="",
                staff=self.staff,
            )

        no_credit = Customer.objects.create(name="Cash Only", credit_limit=Decimal("100"))
        limited = Customer.objects.create(
            name="Limited", allows_credit=True, credit_limit=Decimal("10.00"), credit_balance=Decimal("6.00")
        )
        for customer, message in ((no_credit, "not enabled for customer credit"), (limited, "4.00 of credit available")):
            with self.subTest(customer=customer.name):
                order = later_order()
                serve_items(order)
                with self.assertRaisesMessage(ValidationError, message):
                    collect_order_payment(
                        order_id=order.pk,
                        payment_method=Payment.Method.CASH,
                        amount_received="4.00",
                        customer_id=customer.pk,
                        allow_partial_credit=True,
                        staff=self.staff,
                    )
                order.payment.refresh_from_db()
                self.assertFalse(order.payment.is_settled)
        no_credit.refresh_from_db()
        limited.refresh_from_db()
        self.assertFalse(no_credit.allows_credit)
        self.assertEqual(limited.credit_balance, Decimal("6.00"))

    def test_unpaid_order_is_not_counted_as_revenue(self):
        create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
        )
        self.login_as_manager()
        dashboard = self.client.get(reverse("dashboard"))
        reports = self.client.get(reverse("reports"))
        self.assertEqual(dashboard.context["today_orders"], 1)
        self.assertEqual(dashboard.context["today_sales"], Decimal("0"))
        self.assertEqual(reports.context["order_count"], 1)
        self.assertEqual(reports.context["revenue"], Decimal("0"))

    def test_pos_requires_authentication_and_renders_for_staff(self):
        self.assertEqual(self.client.get(reverse("pos")).status_code, 302)
        CafeTable.objects.create(number=6, name="Garden", seats=4)
        Customer.objects.create(name="POS Loyalty Guest", loyalty_points=37)
        self.client.force_login(self.staff)
        response = self.client.get(reverse("pos"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Flat white")
        self.assertContains(response, 'id="posLoyaltyRules"')
        self.assertContains(response, 'id="customerSearch"')
        search = self.client.get(reverse("pos-customer-search"), {"q": "POS Loyalty"})
        self.assertEqual(search.json()["results"][0]["points"], 37)
        self.assertContains(response, 'type="search"')
        self.assertContains(response, 'aria-label="Search menu by item or category"')
        self.assertContains(response, 'data-category-name="Coffee"')
        self.assertContains(response, 'id="clearProductSearch"')
        self.assertContains(response, "Garden · #6 · 4 seats")
        self.assertContains(response, 'id="confirmOrderButton"')
        self.assertContains(response, "Send order to kitchen")
        self.assertContains(response, 'aria-label="Add Flat white"')
        self.assertContains(response, 'id="posMobileCartBar"')
        self.assertNotContains(response, 'id="reviewOrderButton"')
        self.assertContains(response, reverse("order-create"))

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_pos_shows_uploaded_product_image(self):
        self.product.name = "MOMO"
        self.product.image = "products/momo.avif"
        self.product.save(update_fields=["name", "image"])
        self.client.force_login(self.staff)

        response = self.client.get(reverse("pos"))

        self.assertContains(response, 'src="/media/products/momo.avif"')
        self.assertContains(response, 'alt="MOMO"')

    def test_pos_and_order_details_are_scoped_to_staff_restaurant(self):
        other_restaurant = Restaurant.objects.create(name="Other Cafe", slug="other-cafe")
        with restaurant_context(other_restaurant.pk):
            RestaurantSubscription.all_objects.create(
                restaurant=other_restaurant,
                status=RestaurantSubscription.Status.TRIAL,
                trial_ends_at=timezone.now() + timedelta(days=14),
            )
            CafeSettings.objects.create(restaurant=other_restaurant, name="Other Cafe")
            other_category = Category.objects.create(name="Tea")
            other_product = Product.objects.create(
                category=other_category,
                name="Masala chai",
                price=Decimal("3.50"),
            )
            other_staff = get_user_model().objects.create_user(
                username="other-cashier",
                password="long-safe-password",
            )
            StaffProfile.all_objects.create(
                user=other_staff,
                role=StaffProfile.Role.CASHIER,
            )
            other_order = create_order_for_later_payment(
                cart=[{"product_id": other_product.pk, "quantity": 1}],
                order_type=Order.Type.TAKEAWAY,
                discount="0",
                notes="",
                staff=other_staff,
            )

        self.client.force_login(self.staff)
        pos = self.client.get(reverse("pos"))
        self.assertContains(pos, "Flat white")
        self.assertNotContains(pos, "Masala chai")
        self.assertEqual(self.client.get(reverse("order-detail", args=[other_order.pk])).status_code, 404)
        cross_tenant_order = self.client.post(
            reverse("order-create"),
            data=json.dumps(
                {
                    "items": [{"product_id": other_product.pk, "quantity": 1}],
                    "order_type": Order.Type.TAKEAWAY,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(cross_tenant_order.status_code, 400)

        self.client.force_login(other_staff)
        other_pos = self.client.get(reverse("pos"))
        self.assertContains(other_pos, "Masala chai")
        self.assertNotContains(other_pos, "Flat white")

    def test_tenant_queries_fail_closed_without_a_restaurant_context(self):
        with restaurant_context(None):
            self.assertEqual(Category.objects.count(), 0)

    def test_cashier_cannot_manage_products(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("product-add")).status_code, 403)

    def test_staff_roles_are_limited_to_their_approved_workflows(self):
        manager = get_user_model().objects.create_user(username="role-manager", password="long-safe-password")
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        kitchen = get_user_model().objects.create_user(username="role-kitchen", password="long-safe-password")
        StaffProfile.objects.create(user=kitchen, role=StaffProfile.Role.KITCHEN)
        admin = get_user_model().objects.create_user(username="role-admin", password="long-safe-password")
        StaffProfile.objects.create(user=admin, role=StaffProfile.Role.ADMIN)
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.staff,
        )

        self.client.force_login(self.staff)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("pos"), fetch_redirect_response=False)
        for route in ("pos", "orders", "tables", "cash-closing", "attendance"):
            with self.subTest(role="cashier", route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 200)
        for route in (
            "kitchen",
            "products",
            "inventory",
            "expenses",
            "customers",
            "credits",
            "reports",
            "settings",
            "staff",
        ):
            with self.subTest(role="cashier", denied_route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 403)
        self.assertEqual(self.client.get(reverse("order-detail", args=[order.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("order-edit", args=[order.pk])).status_code, 403)
        cashier_orders = self.client.get(reverse("orders"))
        self.assertContains(cashier_orders, "Collect payment")
        self.assertNotContains(cashier_orders, "Edit details")
        self.assertNotContains(cashier_orders, "Start preparing")
        self.assertEqual(
            self.client.post(reverse("order-status", args=[order.pk]), {"status": "preparing"}).status_code,
            403,
        )
        cashier_pos = self.client.get(reverse("pos"))
        self.assertContains(cashier_pos, "Orders &amp; Billing")
        self.assertNotContains(cashier_pos, "Inventory</a>")

        self.client.force_login(manager)
        for route in ("dashboard", "products", "orders", "tables", "kitchen", "inventory", "expenses", "customers", "credits", "reports", "settings"):
            with self.subTest(role="manager", route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 200)
        with self.subTest(role="manager", denied_route="staff"):
            self.assertEqual(self.client.get(reverse("staff")).status_code, 403)

        self.client.force_login(kitchen)
        self.assertRedirects(
            self.client.get(reverse("dashboard")),
            reverse("kitchen"),
            fetch_redirect_response=False,
        )
        for route in ("kitchen", "attendance"):
            with self.subTest(role="kitchen", route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 200)
        for route in ("pos", "orders", "tables", "cash-closing", "products", "inventory", "expenses", "customers", "credits", "reports", "settings", "staff"):
            with self.subTest(role="kitchen", denied_route=route):
                self.assertEqual(self.client.get(reverse(route)).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("order-status", args=[order.pk]), {"status": "preparing"}).status_code,
            302,
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PREPARING)
        self.assertEqual(
            self.client.post(reverse("order-status", args=[order.pk]), {"status": "completed"}).status_code,
            403,
        )

        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("staff")).status_code, 200)
        # The cafe is switched on, so the "switched off" page just sends staff back to work.
        self.assertRedirects(self.client.get(reverse("subscription")), reverse("dashboard"), fetch_redirect_response=False)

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

    def test_waiter_can_create_orders_but_cannot_collect_payments(self):
        waiter = get_user_model().objects.create_user(username="floor-waiter", password="long-safe-password")
        StaffProfile.objects.create(user=waiter, role=StaffProfile.Role.WAITER)
        table = CafeTable.objects.create(number=31, name="Waiter table")
        reservation_table = CafeTable.objects.create(number=32, name="Waiter reservation")
        customer = Customer.objects.create(name="Private Customer", phone="555-0101")
        self.client.force_login(waiter)

        self.assertRedirects(
            self.client.get(reverse("dashboard")),
            reverse("pos"),
            fetch_redirect_response=False,
        )
        pos = self.client.get(reverse("pos"))
        self.assertEqual(pos.status_code, 200)
        self.assertTrue(pos.context["is_waiter"])
        self.assertNotContains(pos, 'id="customerSearch"')
        self.assertNotContains(pos, customer.name)
        self.assertEqual(self.client.get(reverse("pos-customer-search"), {"q": customer.name}).status_code, 403)
        self.assertNotContains(pos, "Cash closing")
        self.assertContains(pos, 'id="discountInput" type="hidden"')

        create_response = self.client.post(
            reverse("order-create"),
            data=json.dumps(
                {
                    "items": [{"product_id": self.product.pk, "quantity": 1}],
                    "order_type": Order.Type.DINE_IN,
                    "table_id": table.pk,
                    "discount": "0",
                    "notes": "No onions",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_response.status_code, 201)
        order = Order.objects.get(pk=create_response.json()["order_id"])
        self.assertEqual(order.staff, waiter)
        self.assertEqual(order.table, table)
        self.assertFalse(order.payment.is_settled)
        orders_page = self.client.get(reverse("orders"))
        self.assertFalse(orders_page.context["can_record_payment"])
        self.assertIn(order, orders_page.context["orders"])
        self.assertContains(pos, 'id="tableError"')
        cook = get_user_model().objects.create_user(username="floor-cook", password="long-safe-password")
        StaffProfile.objects.create(user=cook, role=StaffProfile.Role.KITCHEN)
        self.client.force_login(cook)
        self.assertIn(order, self.client.get(reverse("kitchen")).context["orders"])
        self.client.force_login(waiter)
        self.assertEqual(self.client.get(reverse("order-detail", args=[order.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("tables")).status_code, 200)
        self.assertEqual(self.client.get(reverse("attendance")).status_code, 200)
        self.assertEqual(self.client.get(reverse("cash-closing")).status_code, 403)
        self.assertEqual(self.client.get(reverse("kitchen")).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("checkout"),
                data=json.dumps(
                    {
                        "items": [{"product_id": self.product.pk, "quantity": 1}],
                        "order_type": Order.Type.TAKEAWAY,
                        "payment_method": Payment.Method.CASH,
                    }
                ),
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("order-pay", args=[order.pk]),
                {"payment_method": "cash", "amount_received": "10.00"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("order-status", args=[order.pk]),
                {"status": Order.Status.PREPARING},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("table-reservation", args=[reservation_table.pk]),
                {"action": "reserve"},
            ).status_code,
            302,
        )
        reservation_table.refresh_from_db()
        self.assertTrue(reservation_table.is_reserved)

        for restricted_data in (
            {"customer_id": customer.pk, "discount": "0"},
            {"discount": "1.00"},
        ):
            payload = {
                "items": [{"product_id": self.product.pk, "quantity": 1}],
                "order_type": Order.Type.TAKEAWAY,
                **restricted_data,
            }
            with self.subTest(payload=restricted_data):
                self.assertEqual(
                    self.client.post(
                        reverse("order-create"),
                        data=json.dumps(payload),
                        content_type="application/json",
                    ).status_code,
                    403,
                )

    def test_staff_can_clock_in_and_out_once_per_shift(self):
        self.client.force_login(self.staff)

        clock_in_response = self.client.post(reverse("attendance"), {"action": "clock_in"})
        self.assertRedirects(clock_in_response, reverse("attendance"))
        shift = StaffAttendance.objects.get(user=self.staff)
        self.assertIsNone(shift.clock_out)

        duplicate_response = self.client.post(reverse("attendance"), {"action": "clock_in"})
        self.assertRedirects(duplicate_response, reverse("attendance"))
        self.assertEqual(StaffAttendance.objects.filter(user=self.staff).count(), 1)

        clock_out_response = self.client.post(reverse("attendance"), {"action": "clock_out"})
        self.assertRedirects(clock_out_response, reverse("attendance"))
        shift.refresh_from_db()
        self.assertIsNotNone(shift.clock_out)
        self.assertGreaterEqual(shift.worked_duration.total_seconds(), 0)

    def test_staff_attendance_history_is_limited_to_their_own_records(self):
        other_staff = get_user_model().objects.create_user(
            username="other-cashier",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=other_staff, role=StaffProfile.Role.CASHIER)
        own_shift = StaffAttendance.objects.create(user=self.staff)
        StaffAttendance.objects.create(user=other_staff)
        self.client.force_login(self.staff)

        response = self.client.get(reverse("attendance"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["recent_records"]), [own_shift])
        self.assertEqual(response.context["today_shift_count"], 1)
        self.assertNotContains(response, "other-cashier")

    def test_manager_can_view_restaurant_attendance(self):
        manager = get_user_model().objects.create_user(
            username="attendance-manager",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        own_shift = StaffAttendance.objects.create(user=self.staff)
        manager_shift = StaffAttendance.objects.create(user=manager)
        other_restaurant = Restaurant.objects.create(name="Other Cafe", slug="attendance-other-cafe")
        other_staff = get_user_model().objects.create_user(
            username="other-restaurant-staff",
            password="long-safe-password",
        )
        with restaurant_context(other_restaurant.pk):
            StaffProfile.objects.create(user=other_staff, role=StaffProfile.Role.CASHIER)
            StaffAttendance.objects.create(user=other_staff)
        self.client.force_login(manager)

        response = self.client.get(reverse("attendance"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["can_view_team"])
        self.assertEqual(set(response.context["recent_records"]), {own_shift, manager_shift})
        self.assertContains(response, "cashier")
        self.assertContains(response, "attendance-manager")
        self.assertNotContains(response, "other-restaurant-staff")

    def test_manager_can_transfer_an_active_dine_in_order(self):
        source_table = CafeTable.objects.create(number=21, name="Patio")
        destination_table = CafeTable.objects.create(number=22, name="Window")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            discount="0",
            notes="",
            staff=self.staff,
            table_id=source_table.pk,
        )
        manager = get_user_model().objects.create_user(
            username="table-manager",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        self.client.force_login(manager)

        response = self.client.post(
            reverse("table-transfer", args=[order.pk]),
            {"table_id": destination_table.pk},
        )

        self.assertRedirects(response, reverse("tables"))
        order.refresh_from_db()
        self.assertEqual(order.table, destination_table)

    def test_tables_page_shows_real_counts_chairs_and_areas(self):
        CafeTable.objects.update(is_active=False)
        busy = CafeTable.objects.create(number=41, name="Busy", seats=6, area="Garden")
        CafeTable.objects.create(number=42, name="Held", seats=1, is_reserved=True)
        CafeTable.objects.create(number=43, name="Party", seats=40)
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}], order_type=Order.Type.DINE_IN,
            discount="0", notes="", staff=self.staff, table_id=busy.pk,
        )
        self.client.force_login(self.staff)
        page = self.client.get(reverse("tables"))
        self.assertEqual([state[2] for state in page.context["table_states"]], [1, 1, 1])
        self.assertEqual(page.context["orders_today"], 1)
        self.assertEqual(page.context["table_areas"], ["Garden"])
        self.assertContains(page, f'{reverse("orders")}?order={order.pk}')
        drawn = {t.name: sum(len(side) for side in t.chairs.values()) for t in page.context["tables"]}
        self.assertEqual(drawn, {"Busy": 6, "Held": 1, "Party": 12})

        # Typing a known area in another letter case does not create a second area.
        self.client.post(
            reverse("table-add"), {"name": "New", "number": 44, "seats": 2, "area": " garden ", "is_active": "on"}
        )
        self.assertEqual(CafeTable.objects.get(number=44).area, "Garden")

    def test_waiter_can_add_a_table_and_transfer_an_order_but_not_edit_tables(self):
        source_table = CafeTable.objects.create(number=31, name="Corner")
        destination_table = CafeTable.objects.create(number=32, name="Garden")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            discount="0",
            notes="",
            staff=self.staff,
            table_id=source_table.pk,
        )
        waiter = get_user_model().objects.create_user(username="table-waiter", password="long-safe-password")
        StaffProfile.objects.create(user=waiter, role=StaffProfile.Role.WAITER)
        self.client.force_login(waiter)

        page = self.client.get(reverse("tables"))
        self.assertContains(page, reverse("table-add"))
        self.assertContains(page, reverse("table-transfer", args=[order.pk]))
        self.assertNotContains(page, reverse("table-edit", args=[source_table.pk]))

        created = self.client.post(reverse("table-add"), {"name": "Terrace", "number": 33, "seats": 2, "is_active": "on"})
        self.assertRedirects(created, reverse("tables"), fetch_redirect_response=False)
        self.assertTrue(CafeTable.objects.filter(number=33, name="Terrace").exists())

        moved = self.client.post(reverse("table-transfer", args=[order.pk]), {"table_id": destination_table.pk})
        self.assertRedirects(moved, reverse("tables"))
        order.refresh_from_db()
        self.assertEqual(order.table, destination_table)

        self.assertEqual(self.client.get(reverse("table-edit", args=[source_table.pk])).status_code, 403)

        kitchen = get_user_model().objects.create_user(username="table-kitchen", password="long-safe-password")
        StaffProfile.objects.create(user=kitchen, role=StaffProfile.Role.KITCHEN)
        self.client.force_login(kitchen)
        self.assertEqual(self.client.get(reverse("table-add")).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("table-transfer", args=[order.pk]), {"table_id": source_table.pk}).status_code, 403
        )


class PageSmokeTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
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
            "attendance",
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)

    def test_shared_layout_has_responsive_mobile_navigation(self):
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">')
        self.assertContains(response, '<nav class="tabbar" aria-label="Quick navigation">')
        self.assertContains(response, 'id="tabbarMore"')
        self.assertContains(response, "cafe/mobile.")
        self.assertContains(response, 'id="sidebarBackdrop"')
        self.assertContains(response, 'aria-controls="sidebar" aria-expanded="false"')

    def test_login_csrf_rejects_missing_token_and_accepts_rendered_token(self):
        client = Client(enforce_csrf_checks=True)
        login_page = client.get(reverse("login"))
        match = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', login_page.content)
        self.assertIsNotNone(match)
        self.assertIn("csrftoken", client.cookies)

        rejected = client.post(reverse("login"), {"username": "", "password": ""})
        self.assertEqual(rejected.status_code, 403)

        accepted = client.post(
            reverse("login"),
            {
                "csrfmiddlewaretoken": match.group(1).decode(),
                "username": "",
                "password": "",
            },
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertNotContains(accepted, "CSRF verification failed")

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_pos_pwa_covers_authenticated_and_login_pages(self):
        manifest_url = reverse("pos-manifest")
        page = self.client.get(reverse("dashboard"))
        manifest = self.client.get(manifest_url)
        worker = self.client.get(reverse("pos-service-worker"))
        worker_script = b"".join(worker.streaming_content).decode()

        self.assertContains(page, f'<link rel="manifest" href="{manifest_url}">')
        self.assertContains(page, 'id="posInstallGuide"')
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest["Content-Type"], "application/manifest+json")
        self.assertEqual(manifest.json()["start_url"], reverse("dashboard"))
        self.assertEqual(manifest.json()["scope"], "/")
        self.assertEqual(worker.status_code, 200)
        self.assertEqual(worker["Service-Worker-Allowed"], "/")
        self.assertIn("check whether it completed before trying again", worker_script)

        self.client.logout()
        login_page = self.client.get(reverse("login"))
        self.assertContains(login_page, f'<link rel="manifest" href="{manifest_url}">')
        self.assertContains(login_page, 'id="posInstallGuide"')
        self.assertContains(login_page, 'id="loginForm"')
        self.assertContains(login_page, 'id="loginSubmit"')

    def test_menu_import_requires_review_then_adds_products_and_categories(self):
        response = self.client.post(
            reverse("menu-import"),
            {
                "menu_file": SimpleUploadedFile(
                    "menu.csv",
                    (
                        "item,price,category\n"
                        "Milk tea,120,Drinks\n"
                        "Lemon soda,180.50,Drinks\n"
                        "Chicken momo,250,Momo\n"
                    ).encode("utf-8"),
                    content_type="text/csv",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check your menu")
        self.assertContains(response, "Lemon soda")
        self.assertEqual(Product.objects.count(), 0)
        self.assertEqual(Category.objects.count(), 0)

        response = self.client.post(
            reverse("menu-import"),
            {"action": "confirm", "token": response.context["token"]},
        )
        self.assertRedirects(response, reverse("products"))
        self.assertEqual(Product.objects.count(), 3)
        self.assertEqual(Category.objects.count(), 2)
        self.assertEqual(Product.objects.get(name="Lemon soda").price, Decimal("180.50"))

    def test_products_list_links_to_every_page(self):
        rows = "".join(f"Paged item {number:03},50,Paged\n" for number in range(65))
        token = self._import_rows("Item,Price,Category\n" + rows).context["token"]
        self.client.post(reverse("menu-import"), {"action": "confirm", "token": token})

        seen = []
        for page_number in (1, 2, 3):
            page = self.client.get(reverse("products"), {"q": "Paged item", "page": page_number})
            seen += [product.name for product in page.context["products"]]
            self.assertContains(page, "of 65 products")
            for other in {1, 2, 3} - {page_number}:
                self.assertContains(page, f"?q=Paged+item&amp;page={other}")
        self.assertEqual(len(seen), 65)
        self.assertEqual(len(set(seen)), 65)

    def _import_rows(self, text):
        upload = SimpleUploadedFile("menu.csv", text.encode("utf-8"), content_type="text/csv")
        return self.client.post(reverse("menu-import"), {"menu_file": upload})

    def test_menu_import_accepts_currency_in_price_heading_and_variants(self):
        response = self._import_rows(
            "\ufeffCategory,Item Name,Variant,Size,Price (NPR),Unit\n"
            "Momo,Maida Momo,Steam - Veg,,120.0,\n"
            "Momo,Maida Momo,Fried - Veg,,150.0,\n"
            "Bread,White Bread,,Small,50,\n"
            "Snacks,Fries,,,150,\n"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [
                (item["name"], item["price"], [(size["name"], size["price"]) for size in item.get("sizes", [])])
                for item in response.context["items"]
            ],
            [
                ("Maida Momo", "120.00", [("Steam - Veg", "120.00"), ("Fried - Veg", "150.00")]),
                ("White Bread (Small)", "50.00", []),
                ("Fries", "150.00", []),
            ],
        )

    def _confirm_import(self, text):
        token = self._import_rows(text).context["token"]
        return self.client.post(reverse("menu-import"), {"action": "confirm", "token": token}, follow=True)

    def test_menu_import_makes_one_product_with_sizes(self):
        self._confirm_import("Item,Size,Price,Category\nBrown Bread,Small,60,Bread\nBrown Bread,Big,120,Bread\n")
        bread = Product.objects.get()
        self.assertEqual(bread.name, "Brown Bread")
        self.assertEqual(bread.price, Decimal("60"))
        self.assertEqual(
            list(bread.variants.values_list("name", "price", "is_default")),
            [("Small", Decimal("60"), True), ("Big", Decimal("120"), False)],
        )
        # Importing again, in either style, adds only the size that is new.
        self._confirm_import(
            "Item,Price,Category\nBrown Bread (Small),60,Bread\nBrown Bread (Big),120,Bread\nBrown Bread (Family),200,Bread\n"
        )
        self._confirm_import("Item,Price,Category\nBrown Bread (Big),120,Bread\n")
        self.assertEqual(Product.objects.count(), 1)
        self.assertEqual(list(bread.variants.values_list("name", flat=True)), ["Small", "Big", "Family"])
        self.assertEqual(bread.variants.filter(is_default=True).count(), 1)

    def test_combine_sizes_merges_separate_products_and_keeps_sales(self):
        category = Category.objects.create(name="Bread")
        make = lambda name, price, **extra: Product.objects.create(category=category, name=name, price=price, **extra)
        small, big = make("Brown Bread (Small)", 60), make("Brown Bread (Big)", 120)
        make("White Bread (Small)", 50)
        make("White Bread (Big)", 100, stock_quantity=5)
        make("Milkshake (Banana / Mango)", 100)
        order = Order.objects.create(number="SIZE-1", total=60)
        sold = OrderItem.objects.create(
            order=order, product=small, product_name=small.name, unit_price=60, quantity=1, line_total=60
        )

        # Importing the grouped style first must not add a duplicate product.
        self._confirm_import("Item,Size,Price,Category\nBrown Bread,Small,60,Bread\nBrown Bread,Big,120,Bread\n")
        self.assertFalse(Product.objects.filter(name="Brown Bread").exists())

        self.assertContains(self.client.get(reverse("products")), "Combine sizes (1)")
        page = self.client.get(reverse("combine-sizes"))
        self.assertEqual([group["name"] for group in page.context["groups"]], ["Brown Bread"])
        self.client.post(reverse("combine-sizes"), {"group": [page.context["groups"][0]["key"]]})

        bread = Product.objects.get(name="Brown Bread")
        self.assertEqual(
            list(bread.variants.values_list("name", "price")), [("Small", Decimal("60")), ("Big", Decimal("120"))]
        )
        small.refresh_from_db()
        sold.refresh_from_db()
        self.assertFalse(small.is_available)
        self.assertEqual((sold.product_id, sold.product_name), (small.pk, "Brown Bread (Small)"))
        self.assertFalse(Product.objects.filter(pk=big.pk).exists())
        self.assertEqual(Product.objects.filter(name__startswith="White Bread").count(), 2)
        self.assertNotContains(self.client.get(reverse("products")), "Combine sizes (")

    def test_combine_sizes_is_for_managers_and_needs_a_choice(self):
        category = Category.objects.create(name="Bread")
        for size in ("Small", "Big"):
            Product.objects.create(category=category, name=f"Brown Bread ({size})", price=60)
        self.client.post(reverse("combine-sizes"), {})
        self.assertEqual(Product.objects.count(), 2)
        key = self.client.get(reverse("combine-sizes")).context["groups"][0]["key"]
        cashier = get_user_model().objects.create_user("sizes-cashier", password="x")
        StaffProfile.objects.create(user=cashier, role=StaffProfile.Role.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(reverse("combine-sizes")).status_code, 403)
        self.assertEqual(self.client.post(reverse("combine-sizes"), {"group": [key]}).status_code, 403)
        self.assertEqual(Product.objects.count(), 2)

    def test_menu_import_prefers_price_over_rate(self):
        response = self._import_rows("Item,Rate,Price\nTea,10,40\n")
        self.assertEqual(response.context["items"][0]["price"], "40.00")
        response = self._import_rows("Menu Item,Rate (Rs.)\nTea,10\n")
        self.assertEqual(response.context["items"][0]["price"], "10.00")

    def test_menu_import_does_not_guess_between_half_and_full_prices(self):
        response = self._import_rows("Item,Price (Half),Price (Full)\nMomo,80,150\n")
        self.assertContains(
            response, "The first row of this file has: Item, Price (Half), Price (Full).", status_code=400
        )

    def test_menu_import_accepts_excel_workbooks(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Name", "Price", "Category"])
        sheet.append(["Veg momo", 220, "Momo"])
        sheet.append(["Black tea", 70, "Drinks"])
        buffer = BytesIO()
        workbook.save(buffer)

        response = self.client.post(
            reverse("menu-import"),
            {
                "menu_file": SimpleUploadedFile(
                    "menu.xlsx",
                    buffer.getvalue(),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Veg momo")
        self.assertContains(response, "Black tea")
        self.assertEqual(Product.objects.count(), 0)

    def test_menu_import_skips_existing_products_and_rejects_bad_lines(self):
        category = Category.objects.create(name="Drinks")
        Product.objects.create(category=category, name="Milk tea", price=Decimal("100.00"))

        preview = self.client.post(
            reverse("menu-import"),
            {
                "menu_file": SimpleUploadedFile(
                    "menu.csv",
                    b"item,price,category\nMilk tea,120,Drinks\nLemon soda,180,Drinks\n",
                    content_type="text/csv",
                )
            },
        )
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Already exists")
        self.client.post(
            reverse("menu-import"),
            {"action": "confirm", "token": preview.context["token"]},
        )
        self.assertEqual(Product.objects.count(), 2)
        self.assertEqual(Product.objects.get(name="Milk tea").price, Decimal("100.00"))

        invalid = self.client.post(
            reverse("menu-import"),
            {
                "menu_file": SimpleUploadedFile(
                    "bad-menu.csv",
                    b"item,price,category\nMissing price,,Drinks\n",
                    content_type="text/csv",
                )
            },
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(invalid, "valid numeric price", status_code=400)
        self.assertEqual(Product.objects.count(), 2)

    def export_menu_items(self):
        bakery = Category.objects.create(name="Bakery")
        bread = Product.objects.create(category=bakery, name="Brown bread", price=Decimal("60"))
        for position, (size, price) in enumerate((("Small", "60"), ("Big", "120"))):
            ProductVariant.objects.create(product=bread, name=size, price=Decimal(price), sort_order=position)
        Product.objects.create(category=bakery, name="=1+1", price=Decimal("99.50"), description="Line one\nline two")
        Product.objects.create(category=bakery, name="मःम", price=Decimal("150"))
        Product.objects.create(category=bakery, name="Old cake", price=Decimal("10"), is_available=False)

    def test_menu_exports_to_excel_and_imports_again(self):
        self.export_menu_items()
        response = self.client.get(reverse("menu-export-excel"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(".xlsx", response["Content-Disposition"])
        sheet = load_workbook(BytesIO(response.content)).active
        rows = [row[:4] for row in sheet.iter_rows(values_only=True)]
        self.assertEqual(rows[0], ("Category", "Item", "Size", "Price"))
        self.assertCountEqual(
            rows[1:],
            [
                ("Bakery", "=1+1", None, 99.5),
                ("Bakery", "Brown bread", "Small", 60),
                ("Bakery", "Brown bread", "Big", 120),
                ("Bakery", "मःम", None, 150),
            ],
        )
        self.assertNotIn("f", {cell.data_type for row in sheet for cell in row})

        # The same file goes back through the import: all there, then the full menu in an empty cafe.
        upload = lambda: self.client.post(
            reverse("menu-import"), {"menu_file": SimpleUploadedFile("menu.xlsx", response.content)}
        )
        self.assertTrue(all(item["already_exists"] for item in upload().context["items"]))
        Product.objects.all().delete()
        self.client.post(reverse("menu-import"), {"action": "confirm", "token": upload().context["token"]})
        self.assertEqual(Product.objects.count(), 3)
        bread = Product.objects.get(name="Brown bread")
        self.assertEqual([(v.name, v.price) for v in bread.variants.all()], [("Small", Decimal("60")), ("Big", Decimal("120"))])

    def test_menu_exports_to_pdf(self):
        self.export_menu_items()
        response = self.client.get(reverse("menu-export-pdf"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        page = self.client.get(reverse("products"))
        self.assertContains(page, reverse("menu-export-excel"))
        self.assertContains(page, reverse("menu-export-pdf"))

    def test_menu_export_needs_items_and_a_manager(self):
        self.assertRedirects(self.client.get(reverse("menu-export-pdf")), reverse("products"))
        self.client.force_login(get_user_model().objects.create_user(username="export-cashier", password="long-safe-password"))
        for name in ("menu-export-excel", "menu-export-pdf"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)

    def test_cashier_cannot_import_menu(self):
        self.client.force_login(
            get_user_model().objects.create_user(
                username="menu-cashier",
                password="long-safe-password",
            )
        )
        self.assertEqual(self.client.get(reverse("menu-import")).status_code, 403)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_restaurant_signup_verifies_email_before_starting_isolated_workspace(self):
        cache.clear()
        self.client.logout()
        response = self.client.post(
            reverse("signup"),
            {
                "restaurant_name": "New Cafe",
                "username": "new-owner",
                "email": "owner@example.test",
                "password1": "A-very-safe-password-938!",
                "password2": "A-very-safe-password-938!",
            },
        )

        self.assertRedirects(response, reverse("signup-pending"))
        restaurant = Restaurant.objects.get(slug="new-cafe")
        profile = StaffProfile.all_objects.get(user__username="new-owner")
        user = get_user_model().objects.get(username="new-owner")
        self.assertEqual(profile.restaurant_id, restaurant.pk)
        self.assertEqual(CafeSettings.all_objects.get(restaurant=restaurant).name, "New Cafe")
        self.assertFalse(user.is_active)
        self.assertFalse(restaurant.is_active)
        self.assertFalse(RestaurantSubscription.all_objects.filter(restaurant=restaurant).exists())
        verification_link = next(
            line for line in mail.outbox[0].body.splitlines()
            if "/verify-email/" in line
        )
        verified = self.client.get(urlparse(verification_link).path)
        self.assertRedirects(verified, reverse("dashboard"))
        user.refresh_from_db()
        restaurant.refresh_from_db()
        subscription = RestaurantSubscription.all_objects.get(restaurant=restaurant)
        self.assertTrue(user.is_active)
        self.assertTrue(restaurant.is_active)
        self.assertEqual(subscription.status, RestaurantSubscription.Status.ACTIVE)
        self.assertTrue(subscription.has_access)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_signup_ip_rate_limit_returns_http_429(self):
        cache.clear()
        self.client.logout()
        for _ in range(5):
            response = self.client.post(reverse("signup"), {})
            self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse("signup"), {})
        self.assertEqual(response.status_code, 429)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
    def test_workspace_signup_survives_smtp_failure_and_offers_retry(self):
        cache.clear()
        self.client.logout()
        with mock.patch("cafe.views.send_mail", side_effect=smtplib.SMTPException("mail unavailable")):
            response = self.client.post(
                reverse("signup"),
                {
                    "restaurant_name": "Mail Failure Cafe",
                    "username": "mail-failure-owner",
                    "email": "mail-failure@example.test",
                    "password1": "A-very-safe-password-938!",
                    "password2": "A-very-safe-password-938!",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("signup-pending"), fetch_redirect_response=False)
        user = get_user_model().objects.get(username="mail-failure-owner")
        restaurant = Restaurant.objects.get(slug="mail-failure-cafe")
        self.assertFalse(user.is_active)
        self.assertFalse(restaurant.is_active)
        pending = self.client.get(reverse("signup-pending"))
        self.assertContains(pending, "verification email could not be sent")
        self.assertContains(pending, reverse("resend-verification"))

    def test_invalid_verification_link_is_rejected(self):
        response = self.client.get(reverse("verify-email", kwargs={"token": "invalid-token"}))
        self.assertEqual(response.status_code, 400)

    def test_verification_resend_is_rate_limited_per_email(self):
        cache.clear()
        self.client.logout()
        for _ in range(3):
            response = self.client.post(
                reverse("resend-verification"),
                {"email": "not-registered@example.test"},
            )
            self.assertRedirects(response, reverse("signup-pending"))
        response = self.client.post(
            reverse("resend-verification"),
            {"email": "not-registered@example.test"},
        )
        self.assertEqual(response.status_code, 429)

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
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
        try:
            settings_page = self.client.get(reverse("settings"))
            self.assertContains(settings_page, f'src="{settings.logo.url}"')
            self.assertContains(settings_page, f'alt="{settings.name} logo"')
        finally:
            settings.logo.delete(save=False)

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_settings_payment_qr_upload_is_saved_and_previewed(self):
        image_buffer = BytesIO()
        Image.new("RGB", (2, 2), color="black").save(image_buffer, format="PNG")
        data = {
            "name": "Bean House",
            "currency": "NPR",
            "tax_rate": "0.00",
            "receipt_footer": "Thank you!",
            "accept_digital": "on",
        }
        upload = SimpleUploadedFile("fonepay.png", image_buffer.getvalue(), content_type="image/png")
        self.assertRedirects(self.client.post(reverse("settings"), {**data, "payment_qr": upload}), reverse("settings"))
        settings = CafeSettings.objects.get()
        self.assertTrue(settings.payment_qr)
        self.assertContains(self.client.get(reverse("settings")), f'src="{settings.payment_qr.url}"')

        # Saving other settings keeps the QR; a file that is not an image is refused.
        self.client.post(reverse("settings"), data)
        settings.refresh_from_db()
        self.assertTrue(settings.payment_qr)
        bad = SimpleUploadedFile("qr.png", b"not an image", content_type="image/png")
        response = self.client.post(reverse("settings"), {**data, "payment_qr": bad})
        self.assertEqual(response.status_code, 200)
        self.assertIn("payment_qr", response.context["form"].errors)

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
        searched = self.client.get(reverse("inventory"), {"stock_status": "low_stock", "q": "mi<lk"})
        self.assertContains(searched, 'id="stockSearch"')
        self.assertContains(searched, 'value="mi&lt;lk"')
        self.assertContains(searched, "data-stock-name=")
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
        self.assertContains(response, "Print bill")

    def test_public_signup_is_available(self):
        self.client.logout()
        response = self.client.get(reverse("signup"))
        self.assertEqual(response.status_code, 200)
        login_page = self.client.get(reverse("login"))
        self.assertContains(login_page, "Create a workspace")

    def test_pending_signup_explains_console_email_mode(self):
        self.client.logout()
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"):
            response = self.client.get(reverse("signup-pending"))
        self.assertContains(response, "written to the application logs")
        self.assertNotContains(response, "check your inbox and spam folder")

    def test_admin_can_render_completion_pages(self):
        for route in ("staff", "addons", "table-add", "ingredient-add", "supplier-add", "recipe-add", "addon-add"):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)

    def test_admin_can_create_edit_and_archive_table(self):
        create = self.client.post(
            reverse("table-add"),
            {"name": "Window", "number": 7, "seats": 4, "is_active": "on"},
        )
        self.assertEqual(create.status_code, 302)
        table = CafeTable.objects.get(number=7)
        self.assertEqual(table.seats, 4)
        self.assertEqual(table.display_name, "Window")
        update = self.client.post(
            reverse("table-edit", args=[table.pk]),
            {"name": "Patio", "number": 8, "seats": 6, "is_active": "on"},
        )
        self.assertEqual(update.status_code, 302)
        table.refresh_from_db()
        self.assertEqual((table.number, table.seats), (8, 6))
        self.assertEqual(str(table), "Patio")
        self.assertContains(self.client.get(reverse("tables")), "Patio")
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


class StaffInvitationTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.admin = get_user_model().objects.create_user(
            username="invitation-admin",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.Role.ADMIN)
        self.client.force_login(self.admin)

    def invitation_data(self):
        return {
            "username": "rita-cook",
            "first_name": "Rita",
            "last_name": "Cook",
            "email": "rita.cook@example.test",
            "send_invitation": "on",
            "role": StaffProfile.Role.KITCHEN,
        }

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_admin_can_invite_staff_and_invitee_sets_password(self):
        self.assertContains(self.client.get(reverse("staff")), "Add staff")
        self.assertEqual(self.client.get(reverse("staff-invite")).status_code, 200)
        response = self.client.post(reverse("staff-invite"), self.invitation_data())
        self.assertRedirects(response, reverse("staff"), fetch_redirect_response=False)

        user = get_user_model().objects.get(email="rita.cook@example.test")
        profile = StaffProfile.all_objects.get(user=user)
        self.assertEqual(user.username, "rita-cook")
        self.assertEqual(user.get_full_name(), "Rita Cook")
        self.assertEqual(profile.restaurant_id, self.restaurant.pk)
        self.assertEqual(profile.role, StaffProfile.Role.KITCHEN)
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(mail.outbox[0].to, ["rita.cook@example.test"])
        self.assertIn(user.username, mail.outbox[0].body)

        invitation_link = next(
            line for line in mail.outbox[0].body.splitlines()
            if "/staff/invitations/accept/" in line
        )
        invitation_url = urlparse(invitation_link).path
        with mock.patch("cafe.views.STAFF_INVITATION_MAX_AGE", -1):
            self.assertEqual(self.client.get(invitation_url).status_code, 410)
        self.client.logout()
        self.assertContains(self.client.get(invitation_url), "Set your password")

        invalid_password = self.client.post(
            invitation_url,
            {"new_password1": "first-safe-password-124!", "new_password2": "different-safe-password-125!"},
        )
        self.assertEqual(invalid_password.status_code, 400)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

        accepted = self.client.post(
            invitation_url,
            {
                "new_password1": "A-very-safe-password-938!",
                "new_password2": "A-very-safe-password-938!",
            },
        )
        self.assertRedirects(accepted, reverse("dashboard"), fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password("A-very-safe-password-938!"))
        self.assertEqual(self.client.get(reverse("dashboard"))["Location"], reverse("kitchen"))
        self.assertEqual(self.client.get(invitation_url).status_code, 400)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
    def test_admin_can_create_staff_with_password_without_sending_email(self):
        data = {
            "username": "walk-in-cashier",
            "first_name": "Sam",
            "email": "",
            "password1": "A-very-safe-password-938!",
            "password2": "A-very-safe-password-938!",
            "role": StaffProfile.Role.CASHIER,
        }
        with mock.patch("cafe.views.send_mail") as send_mail_mock:
            response = self.client.post(reverse("staff-invite"), data)

        self.assertRedirects(response, reverse("staff"), fetch_redirect_response=False)
        send_mail_mock.assert_not_called()
        user = get_user_model().objects.get(username="walk-in-cashier")
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password(data["password1"]))
        self.assertEqual(user.email, "")
        self.assertEqual(
            StaffProfile.all_objects.get(user=user).role,
            StaffProfile.Role.CASHIER,
        )

    def test_non_admin_cannot_create_staff_invites(self):
        manager = get_user_model().objects.create_user(
            username="invitation-manager",
            password="long-safe-password",
        )
        StaffProfile.objects.create(user=manager, role=StaffProfile.Role.MANAGER)
        self.client.force_login(manager)

        self.assertEqual(self.client.get(reverse("staff-invite")).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("staff-invite"), self.invitation_data()).status_code,
            403,
        )
        self.assertFalse(get_user_model().objects.filter(email="rita.cook@example.test").exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
    def test_failed_invitation_email_is_reported_and_pending_invite_can_be_resent(self):
        with mock.patch("cafe.views.send_mail", side_effect=smtplib.SMTPException("mail unavailable")):
            response = self.client.post(reverse("staff-invite"), self.invitation_data())
        self.assertRedirects(response, reverse("staff"), fetch_redirect_response=False)

        user = get_user_model().objects.get(email="rita.cook@example.test")
        profile = StaffProfile.all_objects.get(user=user)
        staff_page = self.client.get(reverse("staff"))
        self.assertContains(staff_page, "could not be sent")
        self.assertContains(staff_page, "Resend invite")

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            resent = self.client.post(reverse("staff-resend-invitation", args=[profile.pk]))
        self.assertRedirects(resent, reverse("staff"), fetch_redirect_response=False)
        self.assertEqual(mail.outbox[0].to, [user.email])


class SubscriptionFlowTests(TestCase):
    """No payment or trial limit: a cafe works until the platform owner switches it off."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.owner = get_user_model().objects.create_user(
            username="billing-owner",
            password="long-safe-password",
            email="billing-owner@example.test",
        )
        StaffProfile.objects.create(user=self.owner, role=StaffProfile.Role.ADMIN)
        self.waiter = get_user_model().objects.create_user(username="switch-waiter", password="long-safe-password")
        StaffProfile.objects.create(user=self.waiter, role=StaffProfile.Role.WAITER)
        self.subscription = RestaurantSubscription.objects.get(restaurant=self.restaurant)
        self.client.force_login(self.owner)

    def test_an_old_trial_end_date_no_longer_locks_the_cafe(self):
        self.subscription.status = RestaurantSubscription.Status.TRIAL
        self.subscription.trial_ends_at = timezone.now() - timedelta(days=30)
        self.subscription.save(update_fields=["status", "trial_ends_at", "updated_at"])
        self.assertTrue(self.subscription.has_access)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        self.client.force_login(self.waiter)
        self.assertEqual(self.client.get(reverse("pos")).status_code, 200)

    def test_a_cafe_with_no_subscription_row_still_works(self):
        RestaurantSubscription.all_objects.filter(restaurant=self.restaurant).delete()
        self.client.force_login(self.waiter)
        self.assertEqual(self.client.get(reverse("pos")).status_code, 200)

    def test_deactivated_cafe_shows_every_role_the_switched_off_page(self):
        self.subscription.suspended_at = timezone.now()
        self.subscription.suspension_reason = "Closed for renovation"
        self.subscription.save(update_fields=["suspended_at", "suspension_reason", "updated_at"])
        for user in (self.owner, self.waiter):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertRedirects(self.client.get(reverse("pos")), reverse("subscription"))
                page = self.client.get(reverse("subscription"))
                self.assertContains(page, "is switched off")
                self.assertContains(page, "Closed for renovation")
                self.assertNotContains(page, "eSewa")
        self.assertEqual(self.client.get(reverse("pos-manifest")).status_code, 200)
        self.assertEqual(self.client.get(reverse("pos-service-worker")).status_code, 200)

    def test_sidebar_has_no_subscription_or_payment_link(self):
        page = self.client.get(reverse("dashboard"))
        self.assertNotContains(page, "fa-credit-card")
        self.assertNotContains(page, ">Subscription<")


class ResendEmailBackendTests(TestCase):
    @override_settings(RESEND_API_KEY="re_test_key", EMAIL_TIMEOUT=12)
    def test_sends_email_using_resend_https_api(self):
        message = EmailMessage(
            subject="Verify your account",
            body="Open the verification link.",
            from_email="Cafe POS <verify@example.test>",
            to=["owner@example.test"],
        )
        response_body = BytesIO(b'{"id":"email_123"}')

        with mock.patch("cafe.email_backends.urlopen", return_value=response_body) as send_request:
            sent = ResendEmailBackend().send_messages([message])

        request = send_request.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent, 1)
        self.assertEqual(request.full_url, "https://api.resend.com/emails")
        self.assertEqual(request.get_header("Authorization"), "Bearer re_test_key")
        # Resend blocks urllib's default User-Agent, so one must always be set.
        self.assertEqual(request.get_header("User-agent"), "django-email-backend/1.0")
        self.assertEqual(payload["from"], "Cafe POS <verify@example.test>")
        self.assertEqual(payload["to"], ["owner@example.test"])
        self.assertEqual(payload["text"], "Open the verification link.")

    @override_settings(RESEND_API_KEY="re_test_key", EMAIL_TIMEOUT=12)
    def test_resend_api_errors_are_reported_to_signup_handler(self):
        message = EmailMessage(
            subject="Verify your account",
            body="Open the verification link.",
            from_email="Cafe POS <verify@example.test>",
            to=["owner@example.test"],
        )
        error = HTTPError(
            "https://api.resend.com/emails",
            401,
            "Unauthorized",
            {},
            BytesIO(b'{"message":"invalid API key"}'),
        )

        with mock.patch("cafe.email_backends.urlopen", side_effect=error):
            with self.assertRaisesRegex(OSError, "HTTP 401"):
                ResendEmailBackend().send_messages([message])


class BugRegressionTests(TestCase):
    """Regression tests for the December 2026 bug audit (bugs 1-4 and 6-8)."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.user = get_user_model().objects.create_user(username="audit-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.user, role=StaffProfile.Role.MANAGER)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        self.client.force_login(self.user)
        self.category = Category.objects.create(name="Coffee")

    def sell(self, product, quantity=1, **overrides):
        data = {
            "cart": [{"product_id": product.pk, "quantity": quantity}],
            "order_type": Order.Type.TAKEAWAY,
            "payment_method": Payment.Method.CARD,
            "amount_received": "0",
            "discount": "0",
            "notes": "",
            "staff": self.user,
        }
        data.update(overrides)
        return create_paid_order(**data)

    def test_duplicate_tenant_names_show_form_errors_instead_of_crashing(self):
        CafeTable.objects.create(number=1)
        Ingredient.objects.create(name="Milk")
        cases = (
            ("category-add", {"name": "Coffee", "description": "", "is_active": "on"}, "name"),
            ("table-add", {"name": "", "number": 1, "seats": 2, "is_active": "on"}, "number"),
            (
                "ingredient-add",
                {"name": "Milk", "unit": "ml", "stock": 0, "reorder_level": 0, "unit_cost": 0, "is_active": "on"},
                "name",
            ),
        )
        for route, data, field in cases:
            with self.subTest(route=route):
                response = self.client.post(reverse(route), data)
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["form"].errors)
                self.assertIn("already exists", response.context["form"].errors[field][0])

    def test_duplicate_name_in_another_restaurant_is_allowed(self):
        other = Restaurant.objects.create(name="Other", slug="other-audit")
        with restaurant_context(other.pk):
            Category.objects.create(name="Tea")
        response = self.client.post(reverse("category-add"), {"name": "Tea", "description": "", "is_active": "on"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Category.objects.filter(name="Tea").exists())

    def test_editing_a_record_keeps_its_own_name(self):
        response = self.client.post(
            reverse("category-edit", args=[self.category.pk]),
            {"name": "Coffee", "description": "Updated", "is_active": "on"},
        )
        self.assertEqual(response.status_code, 302)

    def test_non_numeric_selected_order_is_ignored(self):
        response = self.client.get(reverse("orders") + "?order=abc")
        self.assertEqual(response.status_code, 200)

    def test_menu_import_rejects_non_finite_prices(self):
        for price in ("NaN", "sNaN", "Infinity"):
            with self.subTest(price=price):
                upload = SimpleUploadedFile("menu.csv", f"Item,Price\nTea,{price}\n".encode(), content_type="text/csv")
                response = self.client.post(reverse("menu-import"), {"menu_file": upload})
                self.assertEqual(response.status_code, 400)

    def test_credit_adjustment_can_reduce_balance_above_limit(self):
        customer = Customer.objects.create(
            name="Over limit", allows_credit=True, credit_limit=Decimal("0"), credit_balance=Decimal("200.00")
        )
        self.client.post(reverse("credit-adjustment", args=[customer.pk]), {"amount": "-50", "note": "write-off"})
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("150.00"))

        self.client.post(reverse("credit-adjustment", args=[customer.pk]), {"amount": "10", "note": "increase"})
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("150.00"))

    def test_cancelling_repaid_credit_order_does_not_create_negative_balance(self):
        product = Product.objects.create(category=self.category, name="Latte", price=Decimal("10.00"))
        customer = Customer.objects.create(name="Repaid", allows_credit=True, credit_limit=Decimal("100"))
        order = self.sell(product, payment_method=Payment.Method.CREDIT, customer_id=customer.pk)
        self.client.post(reverse("credit-repayment", args=[customer.pk]), {"amount": "4", "method": "cash"})

        response = self.client.post(reverse("order-status", args=[order.pk]), {"status": "cancelled"}, follow=True)

        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("0.00"))
        reversal = CreditTransaction.objects.get(order=order, kind=CreditTransaction.Kind.CANCELLATION)
        self.assertEqual(reversal.amount, Decimal("-6.00"))
        self.assertTrue(any("4.00" in str(message) for message in response.context["messages"]))

    def test_cancelling_unpaid_credit_order_reverses_full_amount(self):
        product = Product.objects.create(category=self.category, name="Mocha", price=Decimal("10.00"))
        customer = Customer.objects.create(name="Owing", allows_credit=True, credit_limit=Decimal("100"))
        order = self.sell(product, payment_method=Payment.Method.CREDIT, customer_id=customer.pk)
        order = change_order_status(order, Order.Status.CANCELLED)
        customer.refresh_from_db()
        self.assertEqual(customer.credit_balance, Decimal("0.00"))
        self.assertEqual(order.credit_refund_due, Decimal("0"))

    def test_orders_page_today_sales_excludes_cancelled_orders(self):
        product = Product.objects.create(category=self.category, name="Espresso", price=Decimal("10.00"))
        self.sell(product)
        cancelled = self.sell(product)
        change_order_status(cancelled, Order.Status.CANCELLED)
        response = self.client.get(reverse("orders"))
        self.assertEqual(response.context["today_sales"], Decimal("10.00"))

    def test_popular_products_lists_best_sellers_first_and_skips_unsold(self):
        Product.objects.create(category=self.category, name="Aaa never sold", price=Decimal("5.00"))
        best = Product.objects.create(category=self.category, name="Best", price=Decimal("5.00"))
        second = Product.objects.create(category=self.category, name="Second", price=Decimal("5.00"))
        self.sell(best, quantity=3)
        self.sell(second, quantity=1)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual([product.name for product in response.context["popular_products"]], ["Best", "Second"])


class SecondAuditFixTests(TestCase):
    """Regression tests for audit bugs 10, 11 and 13 (bug 5 lives in POSWorkflowTests)."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.admin = get_user_model().objects.create_user(username="audit-admin", password="long-safe-password")
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.Role.ADMIN)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        self.client.force_login(self.admin)
        category = Category.objects.create(name="Bakery")
        self.product = Product.objects.create(category=category, name="Croissant", price=Decimal("150.00"))

    def test_pending_invitation_cannot_be_activated(self):
        invited = get_user_model().objects.create_user(username="invited", email="i@example.com", is_active=False)
        invited.set_unusable_password()
        invited.save()
        profile = StaffProfile.objects.create(user=invited, role=StaffProfile.Role.CASHIER)

        response = self.client.post(reverse("staff-active", args=[profile.pk]), follow=True)

        invited.refresh_from_db()
        self.assertFalse(invited.is_active)
        self.assertContains(response, "has not been accepted yet")

    def test_inactive_staff_with_password_can_still_be_reactivated(self):
        user = get_user_model().objects.create_user(username="paused", password="long-safe-password", is_active=False)
        profile = StaffProfile.objects.create(user=user, role=StaffProfile.Role.CASHIER)
        self.client.post(reverse("staff-active", args=[profile.pk]))
        user.refresh_from_db()
        self.assertTrue(user.is_active)

    def unpaid_order_with_redeemed_points(self, customer):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.admin,
            customer_id=customer.pk,
        )
        Order.objects.filter(pk=order.pk).update(loyalty_points_redeemed=50)
        return Order.objects.get(pk=order.pk)

    def test_order_with_redeemed_points_keeps_its_customer_on_edit(self):
        owner = Customer.objects.create(name="Points Owner")
        other = Customer.objects.create(name="Someone Else")
        order = self.unpaid_order_with_redeemed_points(owner)

        response = self.client.post(
            reverse("order-edit", args=[order.pk]),
            {"order_type": Order.Type.TAKEAWAY, "customer": other.pk, "notes": ""},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("customer", response.context["form"].errors)
        order.refresh_from_db()
        self.assertEqual(order.customer_id, owner.pk)

        response = self.client.post(
            reverse("order-edit", args=[order.pk]),
            {"order_type": Order.Type.TAKEAWAY, "customer": owner.pk, "notes": "No sugar"},
        )
        self.assertEqual(response.status_code, 302)

    def test_order_without_redeemed_points_can_change_customer(self):
        owner = Customer.objects.create(name="First")
        other = Customer.objects.create(name="Second")
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.admin,
            customer_id=owner.pk,
        )
        response = self.client.post(
            reverse("order-edit", args=[order.pk]),
            {"order_type": Order.Type.TAKEAWAY, "customer": other.pk, "notes": ""},
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.customer_id, other.pk)

    def test_payment_cannot_move_redeemed_points_order_to_another_customer(self):
        owner = Customer.objects.create(name="Points Owner")
        other = Customer.objects.create(name="Someone Else", allows_credit=True, credit_limit=Decimal("1000"))
        order = self.unpaid_order_with_redeemed_points(owner)

        serve_items(order)
        with self.assertRaisesMessage(ValidationError, "customer cannot be changed"):
            collect_order_payment(
                order_id=order.pk,
                payment_method=Payment.Method.CREDIT,
                amount_received="0",
                customer_id=other.pk,
                staff=self.admin,
            )
        order.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(order.customer_id, owner.pk)
        self.assertEqual(other.credit_balance, Decimal("0"))

    def test_signup_slug_collision_from_concurrent_signup_retries(self):
        from . import views

        Restaurant.objects.create(name="Race Cafe", slug="race-cafe")
        real_filter = Restaurant.objects.filter
        calls = {"n": 0}

        def racing_filter(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # The other signup has not committed yet when we look.
                return Restaurant.objects.none()
            return real_filter(*args, **kwargs)

        with mock.patch.object(Restaurant.objects, "filter", side_effect=racing_filter):
            restaurant = views._create_restaurant_with_unique_slug("Race Cafe")

        self.assertEqual(restaurant.slug, "race-cafe-2")
        self.assertFalse(restaurant.is_active)


class CSRFProtectionTests(TestCase):
    """Every state-changing endpoint must reject POSTs that lack a CSRF token."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.user = get_user_model().objects.create_superuser(
            username="csrf-admin", email="csrf-admin@example.test", password="long-safe-password"
        )

    def all_cafe_urls(self):
        import uuid
        from django.urls import URLPattern, get_resolver
        from cafe import urls as cafe_urls

        sample = {"int": 1, "uuid": uuid.uuid4(), "str": "token"}
        for pattern in cafe_urls.urlpatterns:
            assert isinstance(pattern, URLPattern)
            converters = pattern.pattern.converters
            kwargs = {
                name: sample[{"IntConverter": "int", "UUIDConverter": "uuid"}.get(type(conv).__name__, "str")]
                for name, conv in converters.items()
            }
            yield pattern.name, reverse(pattern.name, kwargs=kwargs)

    def test_every_url_rejects_post_without_csrf_token(self):
        anonymous = Client(enforce_csrf_checks=True)
        signed_in = Client(enforce_csrf_checks=True)
        signed_in.force_login(self.user)
        for name, url in self.all_cafe_urls():
            for label, client in (("anonymous", anonymous), ("signed in", signed_in)):
                with self.subTest(url=name, client=label):
                    response = client.post(url, {"status": "cancelled", "action": "reserve"})
                    self.assertEqual(response.status_code, 403)

    def test_csrf_failure_page_is_friendly_and_does_not_leak_details(self):
        response = Client(enforce_csrf_checks=True).post(reverse("login"), {"username": "x", "password": "y"})
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "Your session needs refreshing", status_code=403)
        self.assertNotContains(response, "CSRF cookie not set", status_code=403)

    def test_pos_json_order_accepts_header_token_from_rendered_page(self):
        category = Category.objects.create(name="Tea")
        product = Product.objects.create(category=category, name="Chai", price=Decimal("3.00"))
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        page = client.get(reverse("pos"))
        match = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', page.content)
        self.assertIsNotNone(match)
        payload = json.dumps(
            {"items": [{"product_id": product.pk, "quantity": 1}], "order_type": "takeaway", "discount": "0", "notes": ""}
        )

        rejected = client.post(reverse("order-create"), payload, content_type="application/json")
        self.assertEqual(rejected.status_code, 403)

        accepted = client.post(
            reverse("order-create"),
            payload,
            content_type="application/json",
            headers={"X-CSRFToken": match.group(1).decode()},
        )
        self.assertEqual(accepted.status_code, 201)


class ClientIPTests(TestCase):
    def request(self, **meta):
        from django.test import RequestFactory

        return RequestFactory().get("/", REMOTE_ADDR="10.0.0.1", **meta)

    def test_defaults_to_remote_addr(self):
        from cafe.ratelimit import client_ip

        with override_settings(CLIENT_IP_HEADER="", TRUSTED_PROXY_COUNT=0):
            self.assertEqual(client_ip(self.request(HTTP_X_FORWARDED_FOR="1.2.3.4")), "10.0.0.1")

    def test_uses_configured_trusted_header(self):
        from cafe.ratelimit import client_ip

        with override_settings(CLIENT_IP_HEADER="True-Client-IP", TRUSTED_PROXY_COUNT=0):
            self.assertEqual(client_ip(self.request(HTTP_TRUE_CLIENT_IP="203.0.113.7")), "203.0.113.7")
            self.assertEqual(client_ip(self.request(HTTP_TRUE_CLIENT_IP="2001:db8::1")), "2001:db8::1")
            # Garbage or a missing header falls back to REMOTE_ADDR.
            self.assertEqual(client_ip(self.request(HTTP_TRUE_CLIENT_IP="not-an-ip")), "10.0.0.1")
            self.assertEqual(client_ip(self.request()), "10.0.0.1")

    def test_forwarded_for_counts_trusted_proxies_from_the_right(self):
        from cafe.ratelimit import client_ip

        with override_settings(CLIENT_IP_HEADER="", TRUSTED_PROXY_COUNT=1):
            # The client prepended a fake address; our one proxy appended the real one.
            request = self.request(HTTP_X_FORWARDED_FOR="6.6.6.6, 198.51.100.9")
            self.assertEqual(client_ip(request), "198.51.100.9")
        with override_settings(CLIENT_IP_HEADER="", TRUSTED_PROXY_COUNT=2):
            request = self.request(HTTP_X_FORWARDED_FOR="6.6.6.6, 198.51.100.9, 10.1.1.1")
            self.assertEqual(client_ip(request), "198.51.100.9")
            self.assertEqual(client_ip(self.request(HTTP_X_FORWARDED_FOR="198.51.100.9")), "10.0.0.1")

    @override_settings(CLIENT_IP_HEADER="True-Client-IP", TRUSTED_PROXY_COUNT=0)
    def test_visitors_behind_the_same_proxy_have_separate_signup_limits(self):
        cache.clear()
        for _ in range(6):
            self.client.post(reverse("signup"), {}, REMOTE_ADDR="10.0.0.1", HTTP_TRUE_CLIENT_IP="203.0.113.1")
        blocked = self.client.post(reverse("signup"), {}, REMOTE_ADDR="10.0.0.1", HTTP_TRUE_CLIENT_IP="203.0.113.1")
        other = self.client.post(reverse("signup"), {}, REMOTE_ADDR="10.0.0.1", HTTP_TRUE_CLIENT_IP="203.0.113.2")
        self.assertEqual(blocked.status_code, 429)
        self.assertNotEqual(other.status_code, 429)


@override_settings(
    CLIENT_IP_HEADER="",
    TRUSTED_PROXY_COUNT=0,
    LOGIN_FAILURE_LIMIT_PER_IP=8,
    LOGIN_FAILURE_LIMIT_PER_USERNAME=3,
)
class LoginRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_user(username="barista", password="long-safe-password")

    def login(self, username="barista", password="wrong-password", ip="203.0.113.5"):
        return self.client.post(
            reverse("login"), {"username": username, "password": password}, REMOTE_ADDR=ip
        )

    def test_username_is_blocked_after_repeated_failures_even_from_new_ips(self):
        for attempt in range(3):
            self.assertEqual(self.login(ip=f"203.0.113.{attempt + 10}").status_code, 200)
        blocked = self.login(ip="198.51.100.1")
        self.assertEqual(blocked.status_code, 429)
        self.assertContains(blocked, "Too many failed sign-in attempts", status_code=429)

    def test_correct_password_is_refused_while_blocked(self):
        for _ in range(3):
            self.login()
        response = self.login(password="long-safe-password")
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_ip_is_blocked_after_trying_many_usernames(self):
        for index in range(8):
            self.login(username=f"guess-{index}")
        self.assertEqual(self.login(username="someone-new").status_code, 429)
        self.assertEqual(self.login(username="someone-new", ip="198.51.100.2").status_code, 200)

    def test_successful_login_clears_username_failures(self):
        self.login()
        self.login()
        response = self.login(password="long-safe-password")
        self.assertEqual(response.status_code, 302)
        self.client.logout()
        for _ in range(2):
            self.login()
        self.assertEqual(self.login(password="long-safe-password").status_code, 302)

    def test_username_limit_ignores_case_and_spaces(self):
        for username in ("Barista", " barista ", "BARISTA"):
            self.login(username=username)
        self.assertEqual(self.login().status_code, 429)


    def admin_login(self, username="boss", password="wrong-password", ip="203.0.113.5"):
        return self.client.post(
            reverse("admin-login") + "?next=/admin/", {"username": username, "password": password, "next": "/admin/"},
            REMOTE_ADDR=ip,
        )

    def test_admin_login_is_blocked_after_repeated_failures(self):
        get_user_model().objects.create_superuser(username="boss", email="boss@example.test", password="long-safe-password")
        for attempt in range(3):
            self.assertEqual(self.admin_login(ip=f"203.0.113.{attempt + 20}").status_code, 200)
        blocked = self.admin_login(password="long-safe-password", ip="198.51.100.9")
        self.assertEqual(blocked.status_code, 429)
        self.assertContains(blocked, "Too many failed sign-in attempts", status_code=429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_admin_and_staff_login_share_the_same_failure_count(self):
        get_user_model().objects.create_superuser(username="boss", email="boss@example.test", password="long-safe-password")
        self.login(username="boss")
        self.login(username="boss")
        self.admin_login()
        self.assertEqual(self.admin_login(password="long-safe-password").status_code, 429)
        self.assertEqual(self.login(username="boss", password="long-safe-password").status_code, 429)

    def test_admin_login_success_clears_failures_and_signs_in(self):
        get_user_model().objects.create_superuser(username="boss", email="boss@example.test", password="long-safe-password")
        self.admin_login()
        self.admin_login()
        response = self.admin_login(password="long-safe-password")
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)
        self.client.logout()
        self.admin_login()
        self.admin_login()
        self.assertEqual(self.admin_login(password="long-safe-password").status_code, 302)

    def test_admin_login_counts_non_staff_accounts_as_failures(self):
        for _ in range(3):
            self.assertEqual(self.admin_login(username="barista", password="long-safe-password").status_code, 200)
        self.assertEqual(self.admin_login(username="barista", password="long-safe-password").status_code, 429)

class DashboardMetricLinkTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.user = get_user_model().objects.create_superuser(
            username="metrics-admin", email="metrics@example.test", password="long-safe-password"
        )
        self.client.force_login(self.user)

    def test_metric_cards_link_to_matching_pages(self):
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, f'href="{reverse("reports")}?period=today"', count=2)
        self.assertContains(response, f'href="{reverse("orders")}?date=today"')
        self.assertContains(response, f'href="{reverse("expenses")}?date=today"')

    def test_orders_date_filter_shows_only_today_and_keeps_filter_in_links(self):
        category = Category.objects.create(name="Snacks")
        product = Product.objects.create(category=category, name="Momo", price=Decimal("5.00"))
        today_order = create_paid_order(
            cart=[{"product_id": product.pk, "quantity": 1}], order_type="takeaway", payment_method="card",
            amount_received="0", discount="0", notes="", staff=self.user,
        )
        old_order = create_paid_order(
            cart=[{"product_id": product.pk, "quantity": 1}], order_type="takeaway", payment_method="card",
            amount_received="0", discount="0", notes="", staff=self.user,
        )
        Order.objects.filter(pk=old_order.pk).update(created_at=timezone.now() - timedelta(days=3))

        response = self.client.get(reverse("orders") + "?date=today")
        self.assertEqual([order.pk for order in response.context["orders"]], [today_order.pk])
        self.assertContains(response, "date=today&amp;payment=unpaid")
        self.assertContains(response, '<input type="hidden" name="date" value="today">')
        self.assertEqual(len(self.client.get(reverse("orders")).context["orders"]), 2)

    def test_expenses_date_filter_shows_today_with_total(self):
        Expense.objects.create(category="Milk", description="Today", amount=Decimal("12.50"))
        Expense.objects.create(
            category="Rent", description="Earlier", amount=Decimal("500.00"),
            spent_at=timezone.localdate() - timedelta(days=2),
        )
        response = self.client.get(reverse("expenses") + "?date=today")
        self.assertEqual([expense.description for expense in response.context["expenses"]], ["Today"])
        self.assertEqual(response.context["filtered_total"], Decimal("12.50"))
        self.assertEqual(len(self.client.get(reverse("expenses")).context["expenses"]), 2)


class OrdersBillingLayoutTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        self.user = get_user_model().objects.create_superuser(
            username="billing-admin", email="billing@example.test", password="long-safe-password"
        )
        self.client.force_login(self.user)
        category = Category.objects.create(name="Drinks")
        self.product = Product.objects.create(category=category, name="Lassi", price=Decimal("100.00"))
        self.table = CafeTable.objects.create(number=7, name="Patio")
        self.customer = Customer.objects.create(name="Ram Thapa")

        self.unpaid = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}], order_type="dine_in",
            discount="0", notes="", staff=self.user, table_id=self.table.pk,
        )
        self.paid = create_paid_order(
            cart=[{"product_id": self.product.pk, "quantity": 2}], order_type="takeaway", payment_method="card",
            amount_received="0", discount="0", notes="", staff=self.user, customer_id=self.customer.pk,
        )
        for status in ("preparing", "ready", "completed"):
            change_order_status(self.paid, status)
        self.cancelled_paid = create_paid_order(
            cart=[{"product_id": self.product.pk, "quantity": 1}], order_type="takeaway", payment_method="cash",
            amount_received="200", discount="0", notes="", staff=self.user,
        )
        change_order_status(self.cancelled_paid, "cancelled")

    def tab_counts(self, response):
        return {tab["key"]: tab["count"] for tab in response.context["order_tabs"]}

    def test_tabs_show_counts_and_filter_orders(self):
        response = self.client.get(reverse("orders"))
        self.assertEqual(self.tab_counts(response), {"all": 3, "active": 1, "unpaid": 1, "paid": 1, "cancelled": 1})

        expectations = {
            "status=active": [self.unpaid.pk],
            "payment=unpaid": [self.unpaid.pk],
            "payment=paid": [self.paid.pk],
            "status=cancelled": [self.cancelled_paid.pk],
        }
        for query, expected in expectations.items():
            with self.subTest(query=query):
                listed = self.client.get(reverse("orders") + "?" + query).context["orders"]
                self.assertEqual([order.pk for order in listed], expected)

    def test_selected_tab_and_links_keep_search_and_date(self):
        response = self.client.get(reverse("orders"), {"payment": "unpaid", "q": "Patio", "date": "today"})
        tabs = {tab["key"]: tab for tab in response.context["order_tabs"]}
        self.assertTrue(tabs["unpaid"]["selected"])
        self.assertIn("q=Patio", tabs["paid"]["query"])
        self.assertIn("date=today", tabs["paid"]["query"])
        self.assertNotIn("payment=unpaid", tabs["paid"]["query"])
        self.assertNotIn("q=", response.context["clear_search_query"])

    def test_queue_labels_orders_by_table_or_customer_and_never_calls_cancelled_unpaid(self):
        response = self.client.get(reverse("orders"))
        self.assertContains(response, "Patio")
        self.assertContains(response, "Ram Thapa")
        self.assertContains(response, f"#{self.unpaid.short_number}")
        self.assertContains(response, 'pay-badge pay-cancelled">Cancelled')
        self.assertEqual(Order.objects.get(pk=self.cancelled_paid.pk).payment_state, "cancelled")
        self.assertEqual(Order.objects.get(pk=self.paid.pk).payment_state, "paid")

    def test_phone_shows_the_list_first_then_the_chosen_bill(self):
        first = self.client.get(reverse("orders"), {"payment": "unpaid"})
        self.assertFalse(first.context["order_chosen"])
        self.assertContains(first, "Today</h3>", count=1)
        chosen = self.client.get(reverse("orders"), {"payment": "unpaid", "order": self.unpaid.pk})
        self.assertTrue(chosen.context["order_chosen"])
        self.assertContains(chosen, 'class="back-to-orders" href="?payment=unpaid"')
        # An order that has left this tab (for example, just paid) goes back to the list.
        self.assertFalse(
            self.client.get(reverse("orders"), {"payment": "unpaid", "order": self.paid.pk}).context["order_chosen"]
        )

    def test_progress_steps_mark_current_status(self):
        response = self.client.get(reverse("orders"), {"order": self.unpaid.pk})
        states = [step["state"] for step in response.context["status_steps"]]
        self.assertEqual(states, ["current", "todo", "todo", "todo"])
        self.assertContains(response, "Start preparing")
        self.assertContains(response, "Cancel order")

        cancelled = self.client.get(reverse("orders"), {"order": self.cancelled_paid.pk})
        self.assertEqual(cancelled.context["status_steps"], [])
        self.assertNotContains(cancelled, "Save payment")

    def test_payment_form_uses_method_buttons_on_both_pages(self):
        for url in (reverse("orders") + f"?order={self.unpaid.pk}", reverse("order-detail", args=[self.unpaid.pk])):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, 'type="radio" name="payment_method" value="cash"')
                self.assertContains(response, "data-quick-cash")
                self.assertContains(response, "Save payment")

    def test_waiter_sees_awaiting_payment_instead_of_form(self):
        waiter = get_user_model().objects.create_user(username="waiter-billing", password="long-safe-password")
        StaffProfile.objects.create(user=waiter, role=StaffProfile.Role.WAITER)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        self.client.force_login(waiter)
        response = self.client.get(reverse("orders"), {"order": self.unpaid.pk})
        self.assertContains(response, "Awaiting payment")
        self.assertNotContains(response, "Save payment")
        self.assertNotContains(response, "Cancel order")


class StaffEditTests(TestCase):
    def setUp(self):
        restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        self.admin = self.make_staff("edit-admin", StaffProfile.Role.ADMIN)
        self.waiter = self.make_staff("edit-waiter", StaffProfile.Role.WAITER)
        self.client.force_login(self.admin.user)

    def make_staff(self, username, role, **extra):
        user = get_user_model().objects.create_user(
            username=username, email=f"{username}@example.test", password="long-safe-password", **extra
        )
        return StaffProfile.objects.create(user=user, role=role)

    def edit(self, profile, **data):
        data = {"first_name": "Anish", "last_name": "Rai", "email": "anish@example.test", "role": "kitchen", **data}
        return self.client.post(reverse("staff-edit", args=[profile.pk]), data)

    def test_admin_changes_name_email_and_role(self):
        self.assertContains(self.client.get(reverse("staff")), reverse("staff-edit", args=[self.waiter.pk]))
        self.assertContains(self.client.get(reverse("staff-edit", args=[self.waiter.pk])), "edit-waiter@example.test")
        self.assertRedirects(self.edit(self.waiter), reverse("staff"))
        self.waiter.refresh_from_db()
        user = self.waiter.user
        self.assertEqual(
            (self.waiter.role, user.first_name, user.last_name, user.email),
            ("kitchen", "Anish", "Rai", "anish@example.test"),
        )
        self.assertTrue(user.check_password("long-safe-password"))

    def test_edit_refuses_a_used_email_own_role_and_non_admins(self):
        self.assertContains(self.edit(self.waiter, email="EDIT-ADMIN@example.test"), "already exists")
        self.waiter.refresh_from_db()
        self.assertEqual(self.waiter.role, "waiter")

        self.edit(self.admin, role="waiter", email="me@example.test")
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.role, self.admin.user.email), ("admin", "me@example.test"))

        owner = self.make_staff("edit-owner", StaffProfile.Role.ADMIN, is_superuser=True)
        self.assertEqual(self.edit(owner).status_code, 404)

        manager = self.make_staff("edit-manager", StaffProfile.Role.MANAGER)
        self.client.force_login(manager.user)
        self.assertEqual(self.edit(self.waiter).status_code, 403)

    def test_pending_invitation_email_can_be_corrected(self):
        user = self.waiter.user
        user.is_active = False
        user.set_unusable_password()
        user.save()
        self.assertContains(self.edit(self.waiter, email=""), "This field is required")
        self.edit(self.waiter, email="fixed@example.test")
        self.assertContains(self.client.get(reverse("staff")), "press Resend invite")
        self.client.post(reverse("staff-resend-invitation", args=[self.waiter.pk]))
        self.assertEqual(mail.outbox[-1].to, ["fixed@example.test"])


class HRPayrollTests(TestCase):
    def setUp(self):
        from datetime import datetime

        self.datetime = datetime
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        self.manager = get_user_model().objects.create_user(username="hr-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = get_user_model().objects.create_user(username="hr-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.client.force_login(self.manager)
        self.month = timezone.localdate().replace(day=1)

    def shift(self, user, day, hours):
        tz = timezone.get_current_timezone()
        start = timezone.make_aware(self.datetime(self.month.year, self.month.month, day, 9, 0), tz)
        return StaffAttendance.objects.create(user=user, clock_in=start, clock_out=start + timedelta(hours=hours))

    def employee(self, **overrides):
        data = {
            "full_name": "Sita Rai",
            "pay_type": Employee.PayType.MONTHLY,
            "pay_rate": Decimal("25000"),
            "joined_on": self.month - timedelta(days=60),
        }
        data.update(overrides)
        return Employee.objects.create(**data)

    def test_only_managers_and_admins_can_open_hr_and_payroll(self):
        self.client.force_login(self.cashier)
        for name in ("hr", "employee-add", "payroll"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        self.client.force_login(self.manager)
        for name in ("hr", "employee-add", "payroll"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_add_employee_linked_to_staff_login(self):
        response = self.client.post(
            reverse("employee-add"),
            {
                "full_name": "Hari Thapa",
                "position": "Barista",
                "phone": "9800000000",
                "address": "",
                "joined_on": "2026-01-15",
                "user": self.cashier.pk,
                "pay_type": Employee.PayType.HOURLY,
                "pay_rate": "150",
                "bank_account": "",
                "is_active": "on",
                "notes": "",
            },
        )
        self.assertRedirects(response, reverse("hr"))
        employee = Employee.objects.get(full_name="Hari Thapa")
        self.assertEqual(employee.user, self.cashier)
        self.assertEqual(employee.restaurant, self.restaurant)

        duplicate = self.client.post(
            reverse("employee-add"),
            {
                "full_name": "Someone Else",
                "joined_on": "2026-01-15",
                "user": self.cashier.pk,
                "pay_type": Employee.PayType.MONTHLY,
                "pay_rate": "1000",
                "is_active": "on",
            },
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertIn("already linked", duplicate.context["form"].errors["user"][0])

    def test_staff_login_choices_are_limited_to_this_restaurant(self):
        other = Restaurant.objects.create(name="Other HR", slug="other-hr")
        outsider = get_user_model().objects.create_user(username="outsider", password="long-safe-password")
        with restaurant_context(other.pk):
            StaffProfile.objects.create(user=outsider, role=StaffProfile.Role.CASHIER)
        form = self.client.get(reverse("employee-add")).context["form"]
        choices = list(form.fields["user"].queryset)
        self.assertIn(self.cashier, choices)
        self.assertNotIn(outsider, choices)

    def test_generate_payslips_uses_pay_type_and_attendance(self):
        monthly = self.employee(full_name="Monthly", pay_rate=Decimal("25000"))
        daily = self.employee(
            full_name="Daily", user=self.cashier, pay_type=Employee.PayType.DAILY, pay_rate=Decimal("800")
        )
        hourly = self.employee(
            full_name="Hourly", user=self.manager, pay_type=Employee.PayType.HOURLY, pay_rate=Decimal("150")
        )
        self.employee(full_name="Former", is_active=False)
        self.employee(full_name="Joins next month", joined_on=self.month + timedelta(days=40))
        self.shift(self.cashier, 1, 8)
        self.shift(self.cashier, 2, 6)
        self.shift(self.manager, 1, 7.5)
        self.shift(self.manager, 3, 2)
        StaffAttendance.objects.create(user=self.manager)  # open shift is not counted yet

        response = self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        self.assertRedirects(response, f"{reverse('payroll')}?month={self.month:%Y-%m}")

        slips = {slip.employee.full_name: slip for slip in Payslip.objects.select_related("employee")}
        self.assertEqual(set(slips), {"Monthly", "Daily", "Hourly"})
        self.assertEqual(slips["Monthly"].net_pay, Decimal("25000.00"))
        self.assertEqual(slips["Daily"].days_worked, 2)
        self.assertEqual(slips["Daily"].net_pay, Decimal("1600.00"))
        self.assertEqual(slips["Hourly"].hours_worked, Decimal("9.50"))
        self.assertEqual(slips["Hourly"].net_pay, Decimal("1425.00"))

        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        self.assertEqual(Payslip.objects.count(), 3)
        page = self.client.get(reverse("payroll"), {"month": f"{self.month:%Y-%m}"})
        self.assertEqual(page.context["totals"]["net"], Decimal("28025.00"))
        self.assertContains(page, 'name="amount"')
        self.assertEqual(monthly.payslips.count(), 1)
        self.assertEqual(daily.payslips.count(), 1)
        self.assertEqual(hourly.payslips.count(), 1)

    def test_adjust_payslip_and_reject_excess_deductions(self):
        employee = self.employee()
        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        slip = employee.payslips.get()
        data = {"days_worked": 26, "hours_worked": "0", "base_pay": "25000", "note": "Festival bonus"}

        bad = self.client.post(reverse("payslip-edit", args=[slip.pk]), {**data, "allowances": "0", "deductions": "30000"})
        self.assertEqual(bad.status_code, 200)
        self.assertIn("deductions", bad.context["form"].errors)

        good = self.client.post(
            reverse("payslip-edit", args=[slip.pk]), {**data, "allowances": "2500", "deductions": "5000"}
        )
        self.assertEqual(good.status_code, 302)
        slip.refresh_from_db()
        self.assertEqual(slip.net_pay, Decimal("22500.00"))
        self.assertEqual(slip.note, "Festival bonus")

    def test_mark_paid_records_salary_expense_and_undo_removes_it(self):
        employee = self.employee()
        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        slip = employee.payslips.get()

        self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "pay", "method": "bank"})
        slip.refresh_from_db()
        self.assertTrue(slip.is_paid)
        self.assertEqual(slip.payment_method, Payslip.Method.BANK)
        self.assertEqual(slip.paid_by, self.manager)
        self.assertEqual(slip.amount_paid, Decimal("25000.00"))
        payment = slip.payments.get()
        self.assertEqual(payment.expense.amount, Decimal("25000.00"))
        self.assertEqual(payment.expense.category, "Salaries & wages")

        again = self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "pay", "method": "cash"}, follow=True)
        self.assertContains(again, "already paid")
        self.assertEqual(Expense.objects.count(), 1)
        edit = self.client.get(reverse("payslip-edit", args=[slip.pk]))
        self.assertEqual(edit.status_code, 302)
        self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "delete"})
        self.assertTrue(Payslip.objects.filter(pk=slip.pk).exists())
        self.assertEqual(self.client.get(reverse("payslip", args=[slip.pk])).status_code, 200)

        self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "undo"})
        slip.refresh_from_db()
        self.assertFalse(slip.is_paid)
        self.assertEqual(slip.status, Payslip.Status.DRAFT)
        self.assertEqual(slip.amount_paid, Decimal("0.00"))
        self.assertFalse(slip.payments.exists())
        self.assertEqual(Expense.objects.count(), 0)

        self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "delete"})
        self.assertFalse(Payslip.objects.filter(pk=slip.pk).exists())

    def test_part_payment_leaves_balance_on_employee_record(self):
        employee = self.employee(full_name="Bhim", pay_rate=Decimal("30000"))
        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        slip = employee.payslips.get()
        action = reverse("payslip-action", args=[slip.pk])

        response = self.client.post(action, {"action": "pay", "method": "cash", "amount": "15000"}, follow=True)
        self.assertContains(response, "15,000.00 is still owed")
        slip.refresh_from_db()
        self.assertEqual(slip.status, Payslip.Status.PARTIAL)
        self.assertEqual(slip.amount_paid, Decimal("15000.00"))
        self.assertEqual(slip.balance, Decimal("15000.00"))
        self.assertEqual(Expense.objects.get().amount, Decimal("15000.00"))

        hr = self.client.get(reverse("hr"))
        self.assertEqual(hr.context["total_owed"], Decimal("15000.00"))
        self.assertContains(hr, "Part paid")
        record = self.client.get(reverse("employee-salary", args=[employee.pk]))
        self.assertEqual(record.status_code, 200)
        self.assertEqual(record.context["totals"]["owed"], Decimal("15000.00"))
        self.assertEqual(record.context["totals"]["paid"], Decimal("15000.00"))
        self.assertEqual(len(record.context["payments"]), 1)

        later = self.month.replace(year=self.month.year + (self.month.month == 12), month=self.month.month % 12 + 1)
        next_page = self.client.get(reverse("payroll"), {"month": f"{later:%Y-%m}"})
        self.assertEqual(next_page.context["earlier_owed_total"], Decimal("15000.00"))

        too_much = self.client.post(action, {"action": "pay", "method": "cash", "amount": "20000"}, follow=True)
        self.assertContains(too_much, "Only 15,000.00 is still owed")
        bad = self.client.post(action, {"action": "pay", "method": "cash", "amount": "abc"}, follow=True)
        self.assertContains(bad, "Enter the amount paid as a number")
        self.assertEqual(Expense.objects.count(), 1)

        delete = self.client.post(action, {"action": "delete"}, follow=True)
        self.assertContains(delete, "cannot be deleted")
        too_low = self.client.post(
            reverse("payslip-edit", args=[slip.pk]),
            {"days_worked": 0, "hours_worked": "0", "base_pay": "30000", "allowances": "0", "deductions": "20000", "note": ""},
        )
        self.assertEqual(too_low.status_code, 200)
        self.assertIn("already been paid", str(too_low.context["form"].errors))

        back = reverse("employee-salary", args=[employee.pk])
        response = self.client.post(action, {"action": "pay", "method": "bank", "amount": "15000", "next": back})
        self.assertRedirects(response, back)
        slip.refresh_from_db()
        self.assertTrue(slip.is_paid)
        self.assertEqual(slip.payments.count(), 2)
        self.assertEqual(Expense.objects.aggregate(total=Sum("amount"))["total"], Decimal("30000.00"))
        self.assertEqual(self.client.get(reverse("hr")).context["total_owed"], Decimal("0"))

        offsite = self.client.post(action, {"action": "undo", "next": "https://evil.example/"})
        self.assertRedirects(offsite, f"{reverse('payroll')}?month={self.month:%Y-%m}", fetch_redirect_response=False)
        slip.refresh_from_db()
        self.assertEqual(slip.status, Payslip.Status.PARTIAL)
        self.assertEqual(slip.amount_paid, Decimal("15000.00"))
        self.assertEqual(slip.payment_method, Payslip.Method.CASH)
        self.assertEqual(Expense.objects.count(), 1)
        printed = self.client.get(reverse("payslip", args=[slip.pk]))
        self.assertContains(printed, "Balance owed")

    def test_recalculate_uses_new_rate_and_keeps_adjustments(self):
        employee = self.employee(user=self.cashier, pay_type=Employee.PayType.DAILY, pay_rate=Decimal("800"))
        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        slip = employee.payslips.get()
        Payslip.objects.filter(pk=slip.pk).update(allowances=Decimal("100"))
        self.shift(self.cashier, 4, 8)
        Employee.objects.filter(pk=employee.pk).update(pay_rate=Decimal("900"))

        self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "recalculate"})
        slip.refresh_from_db()
        self.assertEqual(slip.days_worked, 1)
        self.assertEqual(slip.pay_rate, Decimal("900.00"))
        self.assertEqual(slip.net_pay, Decimal("1000.00"))

    def test_adjusting_days_recalculates_base_pay_for_staff_without_login(self):
        employee = self.employee(full_name="Maya", pay_type=Employee.PayType.DAILY, pay_rate=Decimal("900"))
        self.client.post(reverse("payroll"), {"action": "generate", "month": f"{self.month:%Y-%m}"})
        slip = employee.payslips.get()
        self.assertEqual(slip.net_pay, Decimal("0.00"))
        page = self.client.get(reverse("payroll"), {"month": f"{self.month:%Y-%m}"})
        self.assertContains(page, "No staff login")

        response = self.client.post(
            reverse("payslip-edit", args=[slip.pk]),
            {"days_worked": 20, "hours_worked": "0", "base_pay": "0.00", "allowances": "0", "deductions": "500", "note": ""},
        )
        self.assertEqual(response.status_code, 302)
        slip.refresh_from_db()
        self.assertEqual(slip.base_pay, Decimal("18000.00"))
        self.assertEqual(slip.net_pay, Decimal("17500.00"))

    def test_payslips_of_another_restaurant_are_not_reachable(self):
        other = Restaurant.objects.create(name="Other Payroll", slug="other-payroll")
        with restaurant_context(other.pk):
            outsider = Employee.objects.create(full_name="Outsider", pay_rate=Decimal("1000"))
            slip = Payslip.objects.create(
                employee=outsider, period_start=self.month, pay_type="monthly", pay_rate=Decimal("1000")
            )
        self.assertEqual(self.client.get(reverse("payslip", args=[slip.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("employee-edit", args=[outsider.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("payslip-action", args=[slip.pk]), {"action": "pay", "method": "cash"}).status_code,
            404,
        )
        self.assertNotContains(self.client.get(reverse("payroll")), "Outsider")

    def test_bad_month_parameter_falls_back_to_current_month(self):
        for value in ("abc", "2026-13", "1-1-1", ""):
            with self.subTest(value=value):
                response = self.client.get(reverse("payroll"), {"month": value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["month"], self.month)


class KitchenDisplayTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        self.cook = get_user_model().objects.create_user(username="kds-cook", password="long-safe-password")
        StaffProfile.objects.create(user=self.cook, role=StaffProfile.Role.KITCHEN)
        self.client.force_login(self.cook)
        category = Category.objects.create(name="Kitchen")
        self.product = Product.objects.create(category=category, name="Momo", price=Decimal("200"))

    def order(self, created_at):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cook,
        )
        Order.objects.filter(pk=order.pk).update(created_at=created_at)
        return Order.objects.get(pk=order.pk)

    def test_newest_order_first_and_board_resets_each_day(self):
        now = timezone.localtime()
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday = self.order(start_of_day - timedelta(minutes=5))
        older_today = self.order(start_of_day + timedelta(seconds=1))
        newest_today = self.order(now)

        response = self.client.get(reverse("kitchen"))

        self.assertEqual(list(response.context["orders"]), [newest_today, older_today])
        self.assertNotContains(response, yesterday.number)
        self.assertEqual(response.context["earlier_open_count"], 1)
        self.assertContains(response, "1 unfinished order from earlier days is not shown here")


@override_settings(PORTAL_LOGIN_METHOD="otp", SMS_BACKEND="console", SMS_ALLOW_CONSOLE=True, OTP_RESEND_SECONDS=60)
class LoyaltyPortalTests(TestCase):
    """Customer portal, OTP sign-in, points, stamps, rewards, refunds and permissions."""

    def setUp(self):
        from cafe import loyalty as loyalty_service

        self.loyalty = loyalty_service
        cache.clear()
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        self.restaurant_scope = restaurant_context(self.restaurant.pk)
        self.restaurant_scope.__enter__()
        self.addCleanup(self.restaurant_scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        CafeSettings.objects.update(tax_rate=Decimal("0"))
        rules = self.loyalty.get_settings()
        rules.earn_spend_amount = Decimal("100")
        rules.earn_points = 5
        rules.redeem_points = 100
        rules.redeem_value = Decimal("50")
        rules.min_redeem_points = 100
        rules.stamps_enabled = True
        rules.stamp_card_size = 10
        rules.is_enabled = True
        rules.portal_enabled = True
        rules.save()
        self.admin = self.make_staff("loy-admin", StaffProfile.Role.ADMIN)
        self.manager = self.make_staff("loy-manager", StaffProfile.Role.MANAGER)
        self.cashier = self.make_staff("loy-cashier", StaffProfile.Role.CASHIER)
        self.waiter = self.make_staff("loy-waiter", StaffProfile.Role.WAITER)
        category = Category.objects.create(name="Loyalty drinks")
        self.coffee = Product.objects.create(category=category, name="Latte", price=Decimal("200"), earns_stamp=True)
        self.cake = Product.objects.create(category=category, name="Cheesecake", price=Decimal("300"))
        self.reward = Reward.objects.create(name="Free coffee", stamps_required=10)
        self.reward.products.add(self.coffee)
        self.customer = Customer.objects.create(name="Sita Rai", phone="9801234567")
        self.sent = []
        patcher = mock.patch("cafe.customer_auth.send_sms", side_effect=lambda mobile, text: self.sent.append((mobile, text)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_staff(self, username, role):
        user = get_user_model().objects.create_user(username=username, password="long-safe-password")
        StaffProfile.objects.create(user=user, role=role)
        return user

    def sell(self, items, *, customer=None, method=Payment.Method.CARD, **extra):
        return create_paid_order(
            cart=[{"product_id": product.pk, "quantity": qty} for product, qty in items],
            order_type=Order.Type.TAKEAWAY,
            payment_method=method,
            amount_received=extra.pop("amount_received", "0"),
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=customer.pk if customer else None,
            **extra,
        )

    def last_code(self):
        return re.search(r"\b(\d{6})\b", self.sent[-1][1]).group(1)

    def portal(self, name, *args):
        return reverse(name, args=[self.restaurant.slug, *args])

    def sign_in(self, customer):
        self.client.post(self.portal("portal-login"), {"mobile": customer.mobile})
        return self.client.post(self.portal("portal-verify"), {"code": self.last_code()})

    # ----- customer chosen at payment time -----

    def test_customer_added_at_payment_earns_points(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
        )
        self.assertIsNone(order.customer_id)
        self.client.force_login(self.cashier)
        detail = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(detail, "data-payment-customer")
        self.assertContains(detail, reverse("pos-customer-register"))
        pos = self.client.get(reverse("pos"))
        self.assertContains(pos, 'id="posLoyaltyPanel"')
        self.assertContains(pos, "Redeem points or a reward")

        serve_items(order)
        response = self.client.post(
            reverse("order-pay", args=[order.pk]),
            {"payment_method": Payment.Method.CARD, "customer_id": self.customer.pk},
            follow=True,
        )
        self.assertContains(response, "Sita Rai earned 10 points")
        order.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(order.customer_id, self.customer.pk)
        self.assertEqual(order.loyalty_points_earned, 10)
        self.assertEqual(self.customer.available_loyalty_points, 10)

    def test_customer_registered_at_payment_then_paid(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
        )
        self.client.force_login(self.cashier)
        created = self.client.post(
            reverse("pos-customer-register"),
            data=json.dumps({"name": "Hari Thapa", "mobile": "9812345678"}),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        customer_id = created.json()["customer"]["id"]
        serve_items(order)
        self.client.post(reverse("order-pay", args=[order.pk]), {"payment_method": Payment.Method.CASH, "amount_received": "200", "customer_id": customer_id})
        order.refresh_from_db()
        self.assertEqual(order.customer.name, "Hari Thapa")
        self.assertEqual(order.loyalty_points_earned, 10)

    def test_payment_without_customer_stays_walk_in(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
        )
        self.client.force_login(self.cashier)
        serve_items(order)
        self.client.post(reverse("order-pay", args=[order.pk]), {"payment_method": Payment.Method.CARD, "customer_id": ""})
        order.refresh_from_db()
        self.assertTrue(order.payment.is_settled)
        self.assertIsNone(order.customer_id)
        self.assertEqual(order.loyalty_points_earned, 0)

    # ----- reward alerts & how to claim -----

    def test_reward_ready_alerts_on_portal_receipt_and_pos(self):
        self.loyalty.manual_adjustment(self.customer.pk, stamps=10, reason="Test stamps", staff=self.admin)
        self.sign_in(self.customer)
        rewards_page = self.client.get(self.portal("portal-rewards"))
        self.assertContains(rewards_page, "How to claim")
        self.assertContains(rewards_page, "Ready to claim")
        self.assertContains(rewards_page, "ready to claim!")
        dashboard = self.client.get(self.portal("portal-dashboard"))
        self.assertContains(dashboard, "#how-to-claim")
        order = self.sell([(self.cake, 1)], customer=self.customer)
        self.client.force_login(self.cashier)
        receipt = self.client.get(reverse("receipt", args=[order.pk]))
        self.assertContains(receipt, "REWARD READY")
        self.assertContains(receipt, "reward ready!")
        search = self.client.get(reverse("pos-customer-search"), {"q": self.customer.mobile}).json()
        reward = search["results"][0]["rewards"][0]
        self.assertTrue(reward["unlocked"])
        self.assertEqual(reward["item_names"], ["Latte"])

    def test_reward_without_available_items_is_not_claimable_and_is_flagged(self):
        self.loyalty.manual_adjustment(self.customer.pk, stamps=10, reason="Test stamps", staff=self.admin)
        self.coffee.is_available = False
        self.coffee.save()
        self.assertEqual(self.loyalty.unlocked_rewards(self.customer), [])
        self.sign_in(self.customer)
        page = self.client.get(self.portal("portal-rewards"))
        self.assertContains(page, "On hold")
        self.assertContains(page, "Free items aren't available right now")
        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("loyalty"))
        self.assertContains(dashboard, "has no free item on the menu")
        self.assertContains(dashboard, reverse("reward-edit", args=[self.reward.pk]))

    def test_full_stamp_card_stays_full_until_claimed(self):
        self.loyalty.manual_adjustment(self.customer.pk, stamps=11, reason="Eleven coffees", staff=self.admin)
        self.sign_in(self.customer)
        page = self.client.get(self.portal("portal-dashboard"))
        self.assertEqual(page.context["stamp_slots"]["filled"], 10)
        self.assertContains(page, "Card full!")
        self.assertContains(page, "1 extra stamp towards your next card")
        self.assertContains(page, "ready!")
        self.coffee.is_available = False
        self.coffee.save()
        on_hold = self.client.get(self.portal("portal-dashboard"))
        self.assertContains(on_hold, "but the free item isn")
        self.assertNotContains(on_hold, "0 more stamps")

    def test_reward_form_tells_look_alike_products_apart_and_refuses_archived_only(self):
        archived = Product.objects.create(
            category=self.coffee.category, name="Latte", price=Decimal("220"), is_available=False
        )
        self.client.force_login(self.admin)
        page = self.client.get(reverse("reward-edit", args=[self.reward.pk]))
        self.assertContains(page, "Latte — Loyalty drinks · 200.00")
        self.assertContains(page, "Latte — Loyalty drinks · 220.00 (archived, not on the POS)")
        response = self.client.post(
            reverse("reward-edit", args=[self.reward.pk]),
            {"name": "Free coffee", "description": "", "stamps_required": 10, "products": [archived.pk], "is_active": "on"},
        )
        self.assertContains(response, "Tick at least one product that is on the menu", status_code=200)
        self.assertEqual(list(self.reward.products.all()), [self.coffee])

    # ----- registration & OTP -----

    def test_customer_self_registration_with_otp(self):
        response = self.client.post(self.portal("portal-register"), {"name": "Hari Thapa", "mobile": "+977 980-000-1111"})
        self.assertRedirects(response, self.portal("portal-verify"))
        self.assertEqual(self.sent[-1][0], "9800001111")
        otp = OTPVerification.objects.get(mobile="9800001111")
        self.assertNotIn(self.last_code(), otp.code_hash)
        response = self.client.post(self.portal("portal-verify"), {"code": self.last_code()})
        self.assertRedirects(response, self.portal("portal-dashboard"))
        customer = Customer.objects.get(mobile="9800001111")
        self.assertEqual(customer.name, "Hari Thapa")
        self.assertIsNotNone(customer.portal_joined_at)
        dashboard = self.client.get(self.portal("portal-dashboard"))
        self.assertContains(dashboard, "Hi, Hari Thapa")
        self.assertContains(dashboard, "Available points")

    def test_duplicate_mobile_is_rejected_everywhere(self):
        response = self.client.post(self.portal("portal-register"), {"name": "Copy", "mobile": "980-1234-567"})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "already registered", status_code=400)
        self.assertEqual(self.sent, [])
        self.client.force_login(self.cashier)
        pos = self.client.post(
            reverse("pos-customer-register"), {"name": "Copy", "mobile": "9801234567"}, content_type="application/json"
        )
        self.assertEqual(pos.status_code, 400)
        self.client.force_login(self.manager)
        form = self.client.post(reverse("customer-add"), {"name": "Copy", "phone": "+9779801234567", "credit_limit": "0"})
        self.assertEqual(form.status_code, 200)
        self.assertIn("phone", form.context["form"].errors)
        self.assertEqual(Customer.objects.filter(mobile="9801234567").count(), 1)

    def test_otp_wrong_attempts_expiry_cooldown_and_hourly_limit(self):
        self.client.post(self.portal("portal-login"), {"mobile": "9801234567"})
        code = self.last_code()
        wrong = "000000" if code != "000000" else "111111"
        for remaining in (4, 3, 2, 1):
            response = self.client.post(self.portal("portal-verify"), {"code": wrong})
            self.assertContains(response, f"{remaining} attempt", status_code=400)
        response = self.client.post(self.portal("portal-verify"), {"code": wrong})
        self.assertContains(response, "Too many wrong codes", status_code=400)
        response = self.client.post(self.portal("portal-verify"), {"code": code})
        self.assertContains(response, "expired", status_code=400)

        cooldown = self.client.post(self.portal("portal-verify"), {"action": "resend"})
        self.assertContains(cooldown, "Please wait", status_code=400)

        OTPVerification.objects.all().update(created_at=timezone.now() - timedelta(minutes=2))
        self.client.post(self.portal("portal-verify"), {"action": "resend"})
        OTPVerification.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        expired = self.client.post(self.portal("portal-verify"), {"code": self.last_code()})
        self.assertContains(expired, "expired", status_code=400)

        for _ in range(3):
            OTPVerification.objects.all().update(created_at=timezone.now() - timedelta(minutes=2))
            self.client.post(self.portal("portal-verify"), {"action": "resend"})
        OTPVerification.objects.all().update(created_at=timezone.now() - timedelta(minutes=2))
        limited = self.client.post(self.portal("portal-verify"), {"action": "resend"})
        self.assertContains(limited, "Too many codes", status_code=400)

    def test_login_for_unknown_number_sends_nothing_but_looks_the_same(self):
        response = self.client.post(self.portal("portal-login"), {"mobile": "9811111111"})
        self.assertRedirects(response, self.portal("portal-verify"))
        self.assertEqual(self.sent, [])
        self.assertEqual(OTPVerification.objects.count(), 0)

    def test_sms_not_configured_disables_sign_in(self):
        with override_settings(SMS_BACKEND="", SMS_ALLOW_CONSOLE=False):
            page = self.client.get(self.portal("portal-login"))
            self.assertContains(page, "SMS sign-in isn't switched on")

    def test_cashier_registered_customer_can_sign_in_and_out(self):
        response = self.sign_in(self.customer)
        self.assertRedirects(response, self.portal("portal-dashboard"))
        self.assertContains(self.client.get(self.portal("portal-profile")), "9801234567")
        self.client.post(self.portal("portal-logout"))
        self.assertRedirects(self.client.get(self.portal("portal-dashboard")), self.portal("portal-login"))

    # ----- isolation -----

    def test_customers_only_see_their_own_orders_and_cafe(self):
        other_customer = Customer.objects.create(name="Other", phone="9807654321")
        mine = self.sell([(self.coffee, 1)], customer=self.customer)
        theirs = self.sell([(self.cake, 1)], customer=other_customer)
        self.assertRedirects(self.client.get(self.portal("portal-orders")), self.portal("portal-login"))
        self.sign_in(self.customer)
        self.assertEqual(self.client.get(self.portal("portal-order", mine.pk)).status_code, 200)
        self.assertEqual(self.client.get(self.portal("portal-order", theirs.pk)).status_code, 404)
        orders = self.client.get(self.portal("portal-orders"))
        self.assertContains(orders, mine.short_number)
        self.assertNotContains(orders, theirs.short_number)
        other_cafe = Restaurant.objects.create(name="Other cafe", slug="other-cafe-portal")
        with restaurant_context(other_cafe.pk):
            LoyaltySettings.objects.create()
        response = self.client.get(reverse("portal-dashboard", args=[other_cafe.slug]))
        self.assertRedirects(response, reverse("portal-login", args=[other_cafe.slug]))
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)

    # ----- points & stamps -----

    def test_points_and_stamps_are_earned_after_payment(self):
        order = self.sell([(self.coffee, 3), (self.cake, 2)], customer=self.customer)
        self.customer.refresh_from_db()
        self.assertEqual(order.total, Decimal("1200.00"))
        self.assertEqual(order.loyalty_points_earned, 60)
        self.assertEqual(order.stamps_earned, 3)
        self.assertEqual(self.customer.loyalty_points, 60)
        self.assertEqual(self.customer.lifetime_points_earned, 60)
        self.assertEqual(self.customer.stamps_balance, 3)
        odd = self.sell([(self.coffee, 1), (self.cake, 0 + 1)], customer=self.customer)
        self.assertEqual(odd.loyalty_points_earned, 25)
        self.assertEqual(self.loyalty.ledger_mismatches(), [])

    def test_deferred_order_earns_only_when_paid_and_only_once(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=self.customer.pk,
        )
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.loyalty_points, self.customer.stamps_balance), (0, 0))
        self.client.force_login(self.cashier)
        serve_items(order)
        response = self.client.post(
            reverse("order-pay", args=[order.pk]), {"payment_method": "card", "amount_received": "0"}, follow=True
        )
        self.assertContains(response, "earned 20 points and 2 stamps")
        retry = self.client.post(reverse("order-pay", args=[order.pk]), {"payment_method": "card"}, follow=True)
        self.assertContains(retry, "already been paid")
        self.assertEqual(self.loyalty.award_for_payment(order, self.customer, order.total), (0, 0))
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.loyalty_points, self.customer.stamps_balance), (20, 2))
        self.assertEqual(PointsTransaction.objects.filter(order=order, kind="earn").count(), 1)

    def test_credit_portion_does_not_earn_points(self):
        Customer.objects.filter(pk=self.customer.pk).update(allows_credit=True, credit_limit=Decimal("5000"))
        order = self.sell([(self.cake, 2)], customer=self.customer, method=Payment.Method.CREDIT)
        self.assertEqual(order.loyalty_points_earned, 0)
        self.assertEqual(order.stamps_earned, 0)

    def test_points_redemption_rules(self):
        self.loyalty.manual_adjustment(self.customer.pk, points=250, reason="Opening offer", staff=self.admin)
        with self.assertRaisesMessage(ValidationError, "at least 100 points"):
            self.sell([(self.cake, 1)], customer=self.customer, loyalty_points_to_redeem=50)
        with self.assertRaisesMessage(ValidationError, "does not have enough loyalty points"):
            self.sell([(self.cake, 1)], customer=self.customer, loyalty_points_to_redeem=300)
        order = self.sell([(self.cake, 1)], customer=self.customer, loyalty_points_to_redeem=200)
        self.assertEqual(order.loyalty_discount, Decimal("100.00"))
        self.assertEqual(order.total, Decimal("200.00"))
        self.assertEqual(order.loyalty_points_earned, 10)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.loyalty_points, 250 - 200 + 10)
        with self.assertRaisesMessage(ValidationError, "cannot discount more"):
            self.loyalty.manual_adjustment(self.customer.pk, points=1000, reason="Test", staff=self.admin)
            self.sell([(self.coffee, 1)], customer=self.customer, loyalty_points_to_redeem=1000)
        self.assertEqual(self.loyalty.ledger_mismatches(), [])

    def test_stamp_reward_gives_free_item_without_new_stamp(self):
        self.loyalty.manual_adjustment(self.customer.pk, stamps=10, reason="Paper card transfer", staff=self.admin)
        reward = {"reward_id": self.reward.pk, "product_id": self.coffee.pk}
        with self.assertRaisesMessage(ValidationError, "Add the free item"):
            self.sell([(self.cake, 1)], customer=self.customer, stamp_reward=reward)
        order = self.sell([(self.coffee, 2)], customer=self.customer, stamp_reward=reward)
        self.assertEqual(order.reward_discount, Decimal("200.00"))
        self.assertEqual(order.total, Decimal("200.00"))
        self.assertEqual(order.stamps_earned, 1)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.stamps_balance, 1)
        redemption = RewardRedemption.objects.get(order=order)
        self.assertEqual(redemption.stamps_used, 10)
        with self.assertRaisesMessage(ValidationError, "of the 10 stamps needed"):
            self.sell([(self.coffee, 1)], customer=self.customer, stamp_reward=reward)

    def test_cancelling_an_order_reverses_points_stamps_and_reward(self):
        self.loyalty.manual_adjustment(self.customer.pk, points=100, stamps=10, reason="Setup", staff=self.admin)
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 3}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=self.customer.pk,
            loyalty_points_to_redeem=100,
            stamp_reward={"reward_id": self.reward.pk, "product_id": self.coffee.pk},
        )
        serve_items(order)
        collect_order_payment(order_id=order.pk, payment_method="cash", amount_received="500", staff=self.cashier)
        order.refresh_from_db()
        self.assertEqual((order.loyalty_points_earned, order.stamps_earned), (15, 2))
        change_order_status(order, Order.Status.CANCELLED)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.loyalty_points, 100)
        self.assertEqual(self.customer.stamps_balance, 10)
        self.assertEqual(RewardRedemption.objects.get(order=order).status, RewardRedemption.Status.REVERSED)
        self.assertEqual(self.loyalty.ledger_mismatches(), [])
        self.assertEqual(PointsTransaction.objects.filter(order=order).count(), 4)

    def test_partial_and_full_refunds_reverse_loyalty_and_sales(self):
        from cafe.refunds import create_refund

        order = self.sell([(self.coffee, 3), (self.cake, 2)], customer=self.customer, method=Payment.Method.CASH, amount_received="1200")
        coffee_item = order.items.get(product=self.coffee)
        cake_item = order.items.get(product=self.cake)
        refund = create_refund(
            order_id=order.pk, quantities={coffee_item.pk: 1}, method="cash", reason="Spilled", staff=self.manager
        )
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.loyalty_points, 50)
        self.assertEqual(self.customer.stamps_balance, 2)
        with self.assertRaisesMessage(ValidationError, "at most 2"):
            create_refund(order_id=order.pk, quantities={coffee_item.pk: 3}, method="cash", reason="x", staff=self.manager)
        final = create_refund(
            order_id=order.pk,
            quantities={coffee_item.pk: 2, cake_item.pk: 2},
            method="cash",
            reason="Complaint",
            staff=self.manager,
        )
        self.assertEqual(final.amount, Decimal("1000.00"))
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.loyalty_points, self.customer.stamps_balance), (0, 0))
        with self.assertRaisesMessage(ValidationError, "at most 0"):
            create_refund(order_id=order.pk, quantities={cake_item.pk: 1}, method="cash", reason="x", staff=self.manager)
        self.assertEqual(cash_sales_for_date(timezone.localdate()), Decimal("0.00"))
        self.client.force_login(self.manager)
        orders_page = self.client.get(reverse("orders"))
        self.assertEqual(orders_page.context["today_sales"], Decimal("0"))
        self.assertEqual(self.loyalty.ledger_mismatches(), [])

    def test_full_refund_returns_redeemed_points_and_reward_stamps(self):
        from cafe.refunds import create_refund

        self.loyalty.manual_adjustment(self.customer.pk, points=200, stamps=10, reason="Setup", staff=self.admin)
        order = self.sell(
            [(self.coffee, 2), (self.cake, 1)],
            customer=self.customer,
            loyalty_points_to_redeem=200,
            stamp_reward={"reward_id": self.reward.pk, "product_id": self.coffee.pk},
        )
        quantities = {item.pk: item.quantity for item in order.items.all()}
        refund = create_refund(order_id=order.pk, quantities=quantities, method="cash", reason="Wrong", staff=self.manager)
        self.assertEqual(refund.loyalty_result["points_returned"], 200)
        self.assertEqual(refund.loyalty_result["stamps_returned"], 10)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.loyalty_points, self.customer.stamps_balance), (200, 10))
        self.assertEqual(RewardRedemption.objects.get(order=order).status, RewardRedemption.Status.REVERSED)
        self.assertEqual(self.loyalty.ledger_mismatches(), [])

    def test_partial_refund_returns_points_in_proportion_and_reward_only_for_free_item(self):
        from cafe.refunds import create_refund

        self.loyalty.manual_adjustment(self.customer.pk, points=200, stamps=10, reason="Setup", staff=self.admin)
        order = self.sell(
            [(self.coffee, 1), (self.cake, 2)],
            customer=self.customer,
            loyalty_points_to_redeem=200,
            stamp_reward={"reward_id": self.reward.pk, "product_id": self.coffee.pk},
        )
        cake_item = order.items.get(product=self.cake)
        coffee_item = order.items.get(product=self.coffee)
        first = create_refund(order_id=order.pk, quantities={cake_item.pk: 1}, method="cash", reason="x", staff=self.manager)
        self.assertGreater(first.loyalty_result["points_returned"], 0)
        self.assertLess(first.loyalty_result["points_returned"], 200)
        self.assertEqual(first.loyalty_result["stamps_returned"], 0)
        self.assertEqual(RewardRedemption.objects.get(order=order).status, RewardRedemption.Status.REDEEMED)
        second = create_refund(order_id=order.pk, quantities={coffee_item.pk: 1}, method="cash", reason="x", staff=self.manager)
        self.assertEqual(second.loyalty_result["stamps_returned"], 10)
        self.assertEqual(RewardRedemption.objects.get(order=order).status, RewardRedemption.Status.REVERSED)
        create_refund(order_id=order.pk, quantities={cake_item.pk: 1}, method="cash", reason="x", staff=self.manager)
        from django.db.models import Sum

        returned = PointsTransaction.objects.filter(order=order, kind="redeem_reversal").aggregate(t=Sum("points"))["t"]
        self.assertEqual(returned, 200)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.loyalty_points, self.customer.stamps_balance), (200, 10))
        self.assertEqual(self.loyalty.ledger_mismatches(), [])

    def test_refund_page_requires_manager(self):
        order = self.sell([(self.cake, 1)], customer=self.customer)
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("order-refund", args=[order.pk])).status_code, 403)
        self.client.force_login(self.manager)
        page = self.client.get(reverse("order-refund", args=[order.pk]))
        self.assertContains(page, "Record refund")
        response = self.client.post(
            reverse("order-refund", args=[order.pk]),
            {f"qty_{order.items.get().pk}": "1", "method": "card", "reason": "Wrong order"},
        )
        self.assertRedirects(response, reverse("order-detail", args=[order.pk]))
        self.assertEqual(Refund.objects.get().amount, Decimal("300.00"))

    def test_ledger_rows_are_immutable(self):
        self.loyalty.manual_adjustment(self.customer.pk, points=10, reason="Goodwill", staff=self.admin)
        txn = PointsTransaction.objects.get()
        txn.points = 999
        with self.assertRaises(ValidationError):
            txn.save()
        with self.assertRaises(ValidationError):
            txn.delete()
        self.assertIn("by loy-admin", txn.note)

    # ----- POS & permissions -----

    def test_cashier_can_search_register_and_view_loyalty_but_not_change_it(self):
        self.client.force_login(self.cashier)
        results = self.client.get(reverse("pos-customer-search"), {"q": "980-123"}).json()["results"]
        self.assertEqual(results[0]["name"], "Sita Rai")
        by_number = self.client.get(reverse("pos-customer-search"), {"q": "+977 9801234567"}).json()["results"]
        self.assertEqual(len(by_number), 1)
        created = self.client.post(
            reverse("pos-customer-register"), {"name": "New Guest", "mobile": "9812345678"}, content_type="application/json"
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["customer"]["points"], 0)
        detail = self.client.get(reverse("pos-customer-loyalty", args=[self.customer.pk])).json()
        self.assertEqual(detail["rewards"][0]["name"], "Free coffee")
        for name, args in (("loyalty", []), ("loyalty-settings", []), ("customer-loyalty", [self.customer.pk])):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403)
        self.client.force_login(self.waiter)
        self.assertEqual(self.client.get(reverse("pos-customer-search"), {"q": "Sita"}).status_code, 403)

    def test_only_admin_changes_settings_and_adjusts_balances(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("loyalty-settings")).status_code, 403)
        self.assertEqual(self.client.get(reverse("customer-loyalty", args=[self.customer.pk])).status_code, 200)
        denied = self.client.post(
            reverse("customer-loyalty", args=[self.customer.pk]), {"points": "50", "stamps": "0", "reason": "x"}
        )
        self.assertEqual(denied.status_code, 403)
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("loyalty-settings"),
            {
                "is_enabled": "on",
                "portal_enabled": "on",
                "earn_spend_amount": "50",
                "earn_points": "2",
                "redeem_points": "100",
                "redeem_value": "25",
                "min_redeem_points": "100",
                "stamps_enabled": "on",
                "stamp_card_size": "8",
                "stamp_products": [str(self.cake.pk)],
            },
        )
        self.assertRedirects(response, reverse("loyalty-settings"))
        self.coffee.refresh_from_db()
        self.cake.refresh_from_db()
        self.assertFalse(self.coffee.earns_stamp)
        self.assertTrue(self.cake.earns_stamp)
        order = self.sell([(self.cake, 1)], customer=self.customer)
        self.assertEqual((order.loyalty_points_earned, order.stamps_earned), (12, 1))
        adjust = self.client.post(
            reverse("customer-loyalty", args=[self.customer.pk]), {"points": "-5", "stamps": "0", "reason": "Till error"}
        )
        self.assertRedirects(adjust, reverse("customer-loyalty", args=[self.customer.pk]))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.loyalty_points, 7)
        dashboard = self.client.get(reverse("loyalty"))
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, "Sita Rai")
        self.assertContains(dashboard, f"/c/{self.restaurant.slug}/login/")

    def test_receipt_shows_loyalty_information(self):
        order = self.sell([(self.coffee, 2)], customer=self.customer)
        self.client.force_login(self.cashier)
        receipt = self.client.get(reverse("receipt", args=[order.pk]))
        self.assertContains(receipt, "Rewards club")
        self.assertContains(receipt, "<span>Points earned</span><span>20</span>", html=False)
        self.assertContains(receipt, "<span>Stamps earned</span><span>2</span>", html=False)

    def test_thermal_bill_page_and_auto_print_after_payment(self):
        settings_row = CafeSettings.objects.first() or CafeSettings.objects.create(name="Test cafe")
        CafeSettings.objects.filter(pk=settings_row.pk).update(
            pan_number="601234567", receipt_paper_width=58, auto_print_receipt=True
        )
        order = self.sell([(self.coffee, 2)], customer=self.customer)
        self.client.force_login(self.cashier)
        page = self.client.get(reverse("receipt-print", args=[order.pk]) + "?embed=1")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(page, "size: 58mm auto")
        self.assertContains(page, "PAN/VAT: 601234567")
        self.assertContains(page, "window.print()")
        self.assertNotContains(page, "Back to order")
        direct = self.client.get(reverse("receipt-print", args=[order.pk]))
        self.assertContains(direct, "Back to order")
        self.assertNotContains(direct, "window.focus(); window.print();")
        self.assertEqual(self.client.get(reverse("receipt", args=[order.pk])).status_code, 200)

        unpaid = create_order_for_later_payment(
            cart=[{"product_id": self.cake.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=None,
        )
        self.assertContains(self.client.get(reverse("receipt-print", args=[unpaid.pk])), "BILL (UNPAID)")
        serve_items(unpaid)
        paid = self.client.post(
            reverse("order-pay", args=[unpaid.pk]), {"payment_method": "card", "amount_received": "0"}, follow=True
        )
        auto_url = reverse("receipt-print", args=[unpaid.pk]) + "?embed=1"
        self.assertContains(paid, f'data-auto-print-url="{auto_url}"')
        self.assertNotContains(self.client.get(reverse("order-detail", args=[unpaid.pk])), "data-auto-print-url")

    def test_kot_ticket_has_no_prices_and_marks_reprints(self):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.coffee.pk, "quantity": 2}, {"product_id": self.cake.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="No sugar please",
            staff=self.cashier,
            customer_id=None,
        )
        self.client.force_login(self.cashier)
        preview = self.client.get(reverse("kot-print", args=[order.pk]))
        self.assertContains(preview, "KITCHEN ORDER TICKET")
        self.assertContains(preview, "NOTE: No sugar please")
        self.assertContains(preview, "<b>3</b>", html=False)
        self.assertNotContains(preview, "200.00")
        self.assertNotContains(preview, "300.00")
        self.assertNotContains(preview, "REPRINT")
        first = self.client.get(reverse("kot-print", args=[order.pk]) + "?embed=1")
        self.assertEqual(first["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotContains(first, "REPRINT")
        second = self.client.get(reverse("kot-print", args=[order.pk]) + "?embed=1")
        self.assertContains(second, "REPRINT · COPY 2")
        order.refresh_from_db()
        self.assertEqual(order.kot_print_count, 2)
        self.assertContains(self.client.get(reverse("order-detail", args=[order.pk])), "Reprint KOT")

    def test_kitchen_can_print_kot_and_pos_can_auto_print_it(self):
        kitchen_user = self.make_staff("kot-kitchen", StaffProfile.Role.KITCHEN)
        order = self.sell([(self.cake, 1)])
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PENDING)
        self.client.force_login(kitchen_user)
        board = self.client.get(reverse("kitchen"))
        self.assertContains(board, f'data-kot-new="{reverse("kot-print", args=[order.pk])}?embed=1"')
        self.assertContains(board, "Auto-print new KOTs")
        self.assertEqual(self.client.get(reverse("kot-print", args=[order.pk]) + "?embed=1").status_code, 200)
        self.assertNotContains(self.client.get(reverse("kitchen")), "data-kot-new")
        self.assertEqual(self.client.get(reverse("receipt-print", args=[order.pk])).status_code, 403)

        settings_row = CafeSettings.objects.first() or CafeSettings.objects.create(name="Test cafe")
        CafeSettings.objects.filter(pk=settings_row.pk).update(auto_print_kot=True)
        self.client.force_login(self.cashier)
        created = self.client.post(
            reverse("order-create"),
            data=json.dumps({"items": [{"product_id": self.cake.pk, "quantity": 1}], "order_type": "takeaway", "discount": "0"}),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        new_id = created.json()["order_id"]
        detail = self.client.get(created.json()["order_url"])
        self.assertContains(detail, f'data-auto-print-url="{reverse("kot-print", args=[new_id])}?embed=1"')

    def test_thermal_bill_requires_transaction_staff(self):
        order = self.sell([(self.cake, 1)])
        self.assertEqual(self.client.get(reverse("receipt-print", args=[order.pk])).status_code, 302)


class OwnerConsoleTests(TestCase):
    """Platform owner console: cafe list, switching cafes on and off, and permissions."""

    def setUp(self):
        cache.clear()
        user_model = get_user_model()
        self.owner = user_model.objects.create_superuser(username="platform-owner", password="long-safe-password")
        self.cafe = Restaurant.objects.create(name="Owner Test Cafe", slug="owner-test-cafe")
        self.other = Restaurant.objects.create(name="Second Cafe", slug="second-cafe")
        with restaurant_context(self.cafe.pk):
            self.subscription = RestaurantSubscription.objects.create(status=RestaurantSubscription.Status.ACTIVE)
            self.cafe_admin = user_model.objects.create_user(
                username="owner-test-admin", password="long-safe-password", email="admin@ownertest.example"
            )
            StaffProfile.objects.create(user=self.cafe_admin, role=StaffProfile.Role.ADMIN)
            self.cafe_waiter = user_model.objects.create_user(username="owner-test-waiter", password="long-safe-password")
            StaffProfile.objects.create(user=self.cafe_waiter, role=StaffProfile.Role.WAITER)
        with restaurant_context(self.other.pk):
            RestaurantSubscription.objects.create(
                status=RestaurantSubscription.Status.ACTIVE, suspended_at=timezone.now()
            )
            other_admin = user_model.objects.create_user(username="second-admin", password="long-safe-password")
            StaffProfile.objects.create(user=other_admin, role=StaffProfile.Role.ADMIN)

    def cafe_url(self):
        return reverse("owner-cafe", args=[self.cafe.pk])

    def subscription_now(self):
        return RestaurantSubscription.all_objects.get(restaurant=self.cafe)

    def test_only_superusers_can_open_the_owner_console(self):
        self.assertRedirects(self.client.get(reverse("owner-dashboard")), f"{reverse('login')}?next=/owner/", fetch_redirect_response=False)
        self.client.force_login(self.cafe_admin)
        self.assertEqual(self.client.get(reverse("owner-dashboard")).status_code, 403)
        self.assertEqual(self.client.post(self.cafe_url(), {"action": "deactivate"}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("owner-dashboard"), {"restaurant": self.cafe.pk, "action": "deactivate"}).status_code,
            403,
        )
        self.assertTrue(self.subscription_now().has_access)

    def test_dashboard_lists_cafes_with_their_state_and_no_payments(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner-dashboard"))
        self.assertContains(page, "Owner Test Cafe")
        self.assertContains(page, "admin@ownertest.example")
        self.assertContains(page, "Second Cafe")
        self.assertNotContains(page, "NPR")
        self.assertNotContains(page, "Trial")
        self.assertEqual(page.context["counts"]["deactivated"], 1)
        self.assertGreaterEqual(page.context["counts"]["active"], 1)
        off_only = self.client.get(reverse("owner-dashboard"), {"state": "deactivated"})
        self.assertNotContains(off_only, "Owner Test Cafe")
        self.assertContains(off_only, "Second Cafe")

    def test_cafe_page_has_no_payment_or_trial_tools(self):
        self.client.force_login(self.owner)
        page = self.client.get(self.cafe_url())
        self.assertContains(page, "Deactivate cafe")
        for text in ("Record payment", "Extend free trial", "Set the end date", "Payments"):
            self.assertNotContains(page, text)
        for action in ("payment", "trial", "end_date", "void"):
            self.client.post(self.cafe_url(), {"action": action, "months": 1, "days": 5, "reason": "x"})
        self.assertFalse(SubscriptionEvent.objects.filter(restaurant=self.cafe).exists())

    def test_deactivate_locks_out_every_role_until_activated(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.cafe_url(), {"action": "deactivate", "reason": ""})
        self.assertRedirects(response, self.cafe_url())
        self.assertFalse(self.subscription_now().has_access)
        for user in (self.cafe_admin, self.cafe_waiter):
            self.client.force_login(user)
            self.assertRedirects(self.client.get(reverse("dashboard")), reverse("subscription"), fetch_redirect_response=False)
            self.assertContains(self.client.get(reverse("subscription")), "is switched off")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(self.cafe_url()), "Activate cafe")
        self.client.post(self.cafe_url(), {"action": "activate"})
        self.assertTrue(self.subscription_now().has_access)
        for user in (self.cafe_admin, self.cafe_waiter):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("pos")).status_code, 200)
        kinds = list(
            SubscriptionEvent.objects.filter(restaurant=self.cafe).order_by("created_at").values_list("kind", flat=True)
        )
        self.assertEqual(kinds, ["suspended", "activated"])

    def test_owner_deletes_a_cafe_and_all_its_records(self):
        from .models import Category, Customer, OrderItem, Payment, Product

        with restaurant_context(self.cafe.pk):
            CafeSettings.objects.get_or_create(restaurant=self.cafe, defaults={"name": "Owner Test Cafe"})
            category = Category.objects.create(name="Tea")
            tea = Product.objects.create(category=category, name="Milk tea", price=Decimal("50"), stock_quantity=20)
            customer = Customer.objects.create(name="Ram", phone="9800000001")
            CafeTable.objects.create(number=1, seats=2)
            order = create_paid_order(
                cart=[{"product_id": tea.pk, "quantity": 2}],
                order_type=Order.Type.TAKEAWAY,
                payment_method="cash",
                amount_received="100",
                discount="0",
                notes="",
                staff=self.cafe_admin,
                customer_id=customer.pk,
            )
        with restaurant_context(self.other.pk):
            other_category = Category.objects.create(name="Coffee")
        self.client.force_login(self.owner)

        wrong = self.client.post(
            reverse("owner-dashboard"), {"restaurant": self.cafe.pk, "action": "delete", "confirm_name": "owner test"}
        )
        self.assertEqual(wrong.status_code, 302)
        self.assertTrue(Restaurant.objects.filter(pk=self.cafe.pk).exists())
        self.assertTrue(Order.all_objects.filter(pk=order.pk).exists())

        page = self.client.get(self.cafe_url())
        self.assertContains(page, "Delete cafe and all records")
        response = self.client.post(self.cafe_url(), {"action": "delete", "confirm_name": "Owner Test Cafe"}, follow=True)
        self.assertRedirects(response, reverse("owner-dashboard"))
        self.assertContains(response, "Owner Test Cafe and all its records were deleted.")
        self.assertFalse(Restaurant.objects.filter(pk=self.cafe.pk).exists())
        for model in (Order, OrderItem, Payment, Product, Category, Customer, CafeTable, StaffProfile, RestaurantSubscription):
            self.assertFalse(model.all_objects.filter(restaurant_id=self.cafe.pk).exists(), model.__name__)
        self.assertFalse(get_user_model().objects.filter(pk__in=[self.cafe_admin.pk, self.cafe_waiter.pk]).exists())
        # The platform owner and the other cafe are untouched.
        self.assertTrue(get_user_model().objects.filter(pk=self.owner.pk).exists())
        self.assertTrue(Category.all_objects.filter(pk=other_category.pk).exists())
        self.assertTrue(StaffProfile.all_objects.filter(user__username="second-admin").exists())

    def test_cafe_staff_cannot_delete_a_cafe(self):
        self.client.force_login(self.cafe_admin)
        response = self.client.post(self.cafe_url(), {"action": "delete", "confirm_name": "Owner Test Cafe"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Restaurant.objects.filter(pk=self.cafe.pk).exists())

    def test_quick_switch_from_the_cafe_list(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("owner-dashboard"), {"restaurant": self.cafe.pk, "action": "deactivate", "state": "active"}
        )
        self.assertRedirects(response, reverse("owner-dashboard") + "?state=active", fetch_redirect_response=False)
        self.assertFalse(self.subscription_now().has_access)
        self.client.post(reverse("owner-dashboard"), {"restaurant": self.other.pk, "action": "activate"})
        self.assertTrue(RestaurantSubscription.all_objects.get(restaurant=self.other).has_access)
        self.client.post(reverse("owner-dashboard"), {"restaurant": self.cafe.pk, "action": "activate"})
        self.assertTrue(self.subscription_now().has_access)

    def test_owner_activates_a_cafe_that_was_never_verified(self):
        user_model = get_user_model()
        pending = Restaurant.objects.create(name="Pending Cafe", slug="pending-cafe", is_active=False)
        with restaurant_context(pending.pk):
            pending_admin = user_model.objects.create_user(
                username="pending-admin", password="long-safe-password", email="pending@example.com", is_active=False
            )
            StaffProfile.objects.create(user=pending_admin, role=StaffProfile.Role.ADMIN)
        # Someone ticked "Active" on the user in Django admin: the cafe is still off.
        user_model.objects.filter(pk=pending_admin.pk).update(is_active=True)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner-cafe", args=[pending.pk]))
        self.assertContains(page, "Activate cafe now")
        response = self.client.post(reverse("owner-cafe", args=[pending.pk]), {"action": "activate"})
        self.assertRedirects(response, reverse("owner-cafe", args=[pending.pk]))
        pending.refresh_from_db()
        self.assertTrue(pending.is_active)
        subscription = RestaurantSubscription.all_objects.get(restaurant=pending)
        self.assertEqual(subscription.status, RestaurantSubscription.Status.ACTIVE)
        self.assertTrue(subscription.has_access)
        self.assertTrue(SubscriptionEvent.objects.filter(restaurant=pending, kind="activated").exists())
        self.assertNotContains(self.client.get(reverse("owner-cafe", args=[pending.pk])), "Activate cafe now")
        # Running it again changes nothing and logs nothing new.
        self.client.post(reverse("owner-cafe", args=[pending.pk]), {"action": "activate"})
        self.assertEqual(SubscriptionEvent.objects.filter(restaurant=pending, kind="activated").count(), 1)
        self.client.force_login(pending_admin)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_account_without_a_cafe_gets_a_helpful_page_not_a_bare_403(self):
        lonely = get_user_model().objects.create_user(username="no-cafe-user", password="long-safe-password")
        self.client.force_login(lonely)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "isn't linked to any cafe", status_code=403)
        self.assertContains(response, "Log out", status_code=403)
        self.client.force_login(self.cafe_admin)
        RestaurantSubscription.all_objects.filter(restaurant=self.cafe).update(
            trial_ends_at=timezone.now() + timedelta(days=5)
        )
        from cafe.models import StaffProfile as Profile

        Profile.all_objects.filter(user=self.cafe_admin).update(role=Profile.Role.CASHIER)
        denied = self.client.get(reverse("settings"))
        self.assertContains(denied, "Your role doesn't include this page", status_code=403)

    def test_owner_creates_a_ready_cafe_with_admin_login(self):
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("owner-cafe-new")), "Create cafe")
        weak = self.client.post(
            reverse("owner-cafe-new"), {"name": "Himal Cafe", "username": "himal", "password": "123"}
        )
        self.assertEqual(weak.status_code, 400)
        taken = self.client.post(
            reverse("owner-cafe-new"),
            {"name": "Himal Cafe", "username": "owner-test-admin", "password": "Strong-pass-123"},
        )
        self.assertContains(taken, "already taken", status_code=400)
        response = self.client.post(
            reverse("owner-cafe-new"),
            {"name": "Himal Cafe", "username": "himal", "password": "Strong-pass-123", "email": ""},
        )
        cafe = Restaurant.objects.get(name="Himal Cafe")
        self.assertRedirects(response, reverse("owner-cafe", args=[cafe.pk]))
        self.assertTrue(cafe.is_active)
        subscription = RestaurantSubscription.all_objects.get(restaurant=cafe)
        self.assertTrue(subscription.has_access)
        profile = StaffProfile.all_objects.get(user__username="himal")
        self.assertEqual((profile.restaurant_id, profile.role), (cafe.pk, StaffProfile.Role.ADMIN))
        self.client.logout()
        self.assertTrue(self.client.login(username="himal", password="Strong-pass-123"))
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_owner_adds_admin_to_a_cafe_made_in_django_admin(self):
        user_model = get_user_model()
        orphan_cafe = Restaurant.objects.create(name="Admin Made Cafe", slug="admin-made-cafe")
        loose_login = user_model.objects.create_user(username="loose-login", password="Old-pass-12345")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner-cafe", args=[orphan_cafe.pk]))
        self.assertContains(page, "This cafe has no admin login")
        self.assertNotContains(page, ">Activate cafe now<")
        refused = self.client.post(
            reverse("owner-cafe", args=[orphan_cafe.pk]),
            {"action": "add_admin", "username": "owner-test-admin", "password": "", "email": ""},
        )
        self.assertContains(refused, "already belongs to a cafe", status_code=400)
        refused_owner = self.client.post(
            reverse("owner-cafe", args=[orphan_cafe.pk]),
            {"action": "add_admin", "username": "platform-owner", "password": "", "email": ""},
        )
        self.assertContains(refused_owner, "platform owner account", status_code=400)
        linked = self.client.post(
            reverse("owner-cafe", args=[orphan_cafe.pk]),
            {"action": "add_admin", "username": "loose-login", "password": "", "email": "loose@example.com"},
        )
        self.assertRedirects(linked, reverse("owner-cafe", args=[orphan_cafe.pk]))
        self.client.post(reverse("owner-cafe", args=[orphan_cafe.pk]), {"action": "activate"})
        self.assertTrue(RestaurantSubscription.all_objects.get(restaurant=orphan_cafe).has_access)
        self.client.logout()
        self.assertTrue(self.client.login(username="loose-login", password="Old-pass-12345"))
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_owner_can_open_a_cafe_workspace(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.cafe_url(), {"action": "open"})
        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)
        self.assertEqual(self.client.session["restaurant_id"], self.cafe.pk)


class ProductDeleteTests(TestCase):
    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        self.category = Category.objects.create(name="Delete test drinks")
        self.manager = get_user_model().objects.create_user(username="delete-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = get_user_model().objects.create_user(username="delete-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)

    def test_unsold_product_can_be_deleted_by_a_manager_only(self):
        product = Product.objects.create(category=self.category, name="Duplicate milk coffee", price=Decimal("150"))
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.post(reverse("product-delete", args=[product.pk])).status_code, 403)
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())
        self.client.force_login(self.manager)
        listing = self.client.get(reverse("products"))
        self.assertContains(listing, reverse("product-delete", args=[product.pk]))
        response = self.client.post(reverse("product-delete", args=[product.pk]))
        self.assertRedirects(response, reverse("products"))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())

    def test_sold_product_is_kept(self):
        product = Product.objects.create(category=self.category, name="Sold latte", price=Decimal("150"))
        create_paid_order(
            cart=[{"product_id": product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            payment_method=Payment.Method.CARD,
            amount_received="0",
            discount="0",
            notes="",
            staff=self.manager,
        )
        self.client.force_login(self.manager)
        listing = self.client.get(reverse("products"))
        self.assertContains(listing, "Sold 1×")
        self.assertNotContains(listing, reverse("product-delete", args=[product.pk]))
        response = self.client.post(reverse("product-delete", args=[product.pk]), follow=True)
        self.assertContains(response, "be deleted because it appears on 1 past order item")
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())


class StampSetupChecklistTests(TestCase):
    def setUp(self):
        from cafe import loyalty as loyalty_service

        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        self.rules = loyalty_service.get_settings()
        self.rules.stamps_enabled = False
        self.rules.save()
        Product.objects.update(earns_stamp=False)
        Reward.objects.all().delete()
        admin = get_user_model().objects.create_user(username="stamp-admin", password="long-safe-password")
        StaffProfile.objects.create(user=admin, role=StaffProfile.Role.ADMIN)
        self.client.force_login(admin)

    def test_dashboard_lists_missing_steps_until_stamps_are_ready(self):
        page = self.client.get(reverse("loyalty"))
        self.assertContains(page, "The stamp card is not working yet")
        self.assertContains(page, reverse("reward-add"))
        product = Product.objects.create(category=Category.objects.create(name="Stamp drinks"), name="Stamp Latte", price=Decimal("150"))
        product.earns_stamp = True
        product.save()
        self.rules.stamps_enabled = True
        self.rules.save()
        Reward.objects.create(name="Free latte", stamps_required=10).products.add(product)
        self.assertNotContains(self.client.get(reverse("loyalty")), "The stamp card is not working yet")

    def test_settings_refuse_stamps_on_without_products(self):
        data = {
            "is_enabled": "on",
            "portal_enabled": "on",
            "earn_spend_amount": "100",
            "earn_points": "5",
            "redeem_points": "100",
            "redeem_value": "50",
            "min_redeem_points": "100",
            "stamps_enabled": "on",
            "stamp_card_size": "10",
        }
        response = self.client.post(reverse("loyalty-settings"), data)
        self.assertContains(response, "Tick at least one product", status_code=400)


@override_settings(PORTAL_LOGIN_METHOD="pin", PIN_MAX_FAILURES=5, PIN_MAX_FAILURES_PER_IP=30)
class PortalPinSignInTests(TestCase):
    """Customer portal sign-in with mobile number + 4-digit PIN (no SMS)."""

    def setUp(self):
        from cafe import loyalty as loyalty_service

        cache.clear()
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant,
            defaults={"trial_ends_at": timezone.now() + timedelta(days=14)},
        )
        rules = loyalty_service.get_settings()
        rules.is_enabled = True
        rules.portal_enabled = True
        rules.save()
        self.customer = Customer.objects.create(name="Sita Rai", phone="9801234567")
        self.cashier = get_user_model().objects.create_user(username="pin-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.waiter = get_user_model().objects.create_user(username="pin-waiter", password="long-safe-password")
        StaffProfile.objects.create(user=self.waiter, role=StaffProfile.Role.WAITER)

    def portal(self, name, *args):
        return reverse(name, args=[self.restaurant.slug, *args])

    def test_loyalty_qr_sign_opens_the_portal_of_this_cafe(self):
        from cafe import loyalty as loyalty_service

        admin = get_user_model().objects.create_user(username="pin-admin", password="long-safe-password")
        StaffProfile.objects.create(user=admin, role=StaffProfile.Role.ADMIN)
        link = f"http://testserver{self.portal('portal-login')}"
        self.client.force_login(self.waiter)
        self.assertEqual(self.client.get(reverse("loyalty-qr")).status_code, 403)

        self.client.force_login(admin)
        with mock.patch("cafe.loyalty_views.qr_code_svg", return_value=b"<svg/>") as draw:
            sign = self.client.get(reverse("loyalty-qr"))
        draw.assert_called_once_with(link)
        self.assertContains(sign, "Scan to join our rewards")
        self.assertNotContains(sign, "Bmestro")
        self.assertContains(self.client.get(reverse("loyalty")), 'src="data:image/svg+xml;base64,')

        # With the portal off the link is dead, so no QR is offered.
        rules = loyalty_service.get_settings()
        rules.portal_enabled = False
        rules.save()
        self.assertNotContains(self.client.get(reverse("loyalty")), "data:image/svg+xml;base64,")
        self.assertRedirects(self.client.get(reverse("loyalty-qr")), reverse("loyalty-settings"), fetch_redirect_response=False)

    def test_join_with_pin_signs_in_and_stores_only_a_hash(self):
        page = self.client.get(self.portal("portal-register"))
        self.assertContains(page, "Choose a 4-digit PIN")
        self.assertNotContains(page, "Send me a code")
        response = self.client.post(
            self.portal("portal-register"),
            {"name": "Hari Thapa", "mobile": "+977 980-000-1111", "pin": "4826", "pin_confirm": "4826"},
        )
        self.assertRedirects(response, self.portal("portal-dashboard"))
        customer = Customer.objects.get(mobile="9800001111")
        self.assertTrue(customer.has_portal_pin)
        self.assertNotIn("4826", customer.portal_pin)
        self.assertTrue(customer.check_portal_pin("4826"))
        self.assertIsNotNone(customer.portal_joined_at)
        self.assertEqual(OTPVerification.objects.count(), 0)

    def test_join_rejects_weak_mismatched_or_taken(self):
        weak = self.client.post(
            self.portal("portal-register"), {"name": "Hari", "mobile": "9800001111", "pin": "1111", "pin_confirm": "1111"}
        )
        self.assertContains(weak, "too easy to guess", status_code=400)
        mismatch = self.client.post(
            self.portal("portal-register"), {"name": "Hari", "mobile": "9800001111", "pin": "4826", "pin_confirm": "4827"}
        )
        self.assertContains(mismatch, "do not match", status_code=400)
        taken = self.client.post(
            self.portal("portal-register"), {"name": "Copy", "mobile": "9801234567", "pin": "4826", "pin_confirm": "4826"}
        )
        self.assertContains(taken, "already a member", status_code=400)
        self.assertFalse(Customer.objects.filter(mobile="9800001111").exists())

    def test_sign_in_with_pin_and_wrong_pin(self):
        self.customer.set_portal_pin("4826")
        self.customer.save()
        wrong = self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "0000"})
        self.assertContains(wrong, "do not match", status_code=400)
        self.assertRedirects(self.client.get(self.portal("portal-dashboard")), self.portal("portal-login"))
        ok = self.client.post(self.portal("portal-login"), {"mobile": "980-123-4567", "pin": "4826"})
        self.assertRedirects(ok, self.portal("portal-dashboard"))
        self.assertContains(self.client.get(self.portal("portal-dashboard")), "Sita Rai")

    def test_unknown_number_and_no_pin_look_like_wrong_pin(self):
        unknown = self.client.post(self.portal("portal-login"), {"mobile": "9811111111", "pin": "4826"})
        no_pin = self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "4826"})
        self.assertContains(unknown, "do not match", status_code=400)
        self.assertContains(no_pin, "do not match", status_code=400)

    def test_number_locks_after_five_wrong_pins(self):
        self.customer.set_portal_pin("4826")
        self.customer.save()
        for _ in range(4):
            self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "9999"})
        fifth = self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "9999"})
        self.assertContains(fifth, "Too many wrong PINs", status_code=400)
        locked = self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "4826"})
        self.assertContains(locked, "Too many wrong PINs", status_code=400)
        # Staff setting a new PIN at the counter lifts the lock.
        self.client.force_login(self.cashier)
        reset = self.client.post(
            reverse("pos-customer-pin", args=[self.customer.pk]), data='{"pin": "5937"}', content_type="application/json"
        )
        self.assertEqual(reset.status_code, 200)
        self.assertTrue(reset.json()["customer"]["has_pin"])
        self.client.logout()
        ok = self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "5937"})
        self.assertRedirects(ok, self.portal("portal-dashboard"))

    def test_cashier_sets_pin_at_registration_and_waiter_cannot(self):
        self.client.force_login(self.cashier)
        weak = self.client.post(
            reverse("pos-customer-register"),
            data='{"name": "Ram", "mobile": "9800002222", "pin": "1234"}',
            content_type="application/json",
        )
        self.assertEqual(weak.status_code, 400)
        created = self.client.post(
            reverse("pos-customer-register"),
            data='{"name": "Ram", "mobile": "9800002222", "pin": "4826"}',
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        self.assertTrue(Customer.objects.get(mobile="9800002222").check_portal_pin("4826"))
        self.assertTrue(created.json()["customer"]["has_pin"])
        self.client.force_login(self.waiter)
        denied = self.client.post(
            reverse("pos-customer-pin", args=[self.customer.pk]), data='{"pin": "4826"}', content_type="application/json"
        )
        self.assertEqual(denied.status_code, 403)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.has_portal_pin)

    def test_customer_changes_pin_in_profile(self):
        self.customer.set_portal_pin("4826")
        self.customer.save()
        self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "4826"})
        wrong = self.client.post(
            self.portal("portal-profile"),
            {"action": "pin", "current_pin": "0000", "new_pin": "5937", "new_pin_confirm": "5937"},
        )
        self.assertContains(wrong, "current PIN is not right", status_code=400)
        ok = self.client.post(
            self.portal("portal-profile"),
            {"action": "pin", "current_pin": "4826", "new_pin": "5937", "new_pin_confirm": "5937"},
        )
        self.assertRedirects(ok, self.portal("portal-profile"))
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_portal_pin("5937"))

    def test_verify_page_is_off_and_pin_is_cafe_specific(self):
        self.assertRedirects(self.client.get(self.portal("portal-verify")), self.portal("portal-login"))
        self.customer.set_portal_pin("4826")
        self.customer.save()
        other = Restaurant.objects.create(name="Other Pin Cafe", slug="other-pin-cafe")
        with restaurant_context(other.pk):
            from cafe import loyalty as loyalty_service

            loyalty_service.get_settings()
        response = self.client.post(reverse("portal-login", args=[other.slug]), {"mobile": "9801234567", "pin": "4826"})
        self.assertContains(response, "do not match", status_code=400)


class ConcurrentRedemptionTests(TransactionTestCase):
    """Two tills redeeming the same points at the same moment: only one may succeed."""

    def test_concurrent_point_redemptions_cannot_overspend(self):
        import threading

        from django.db import connection

        from cafe import loyalty as loyalty_service

        restaurant = Restaurant.objects.create(name="Race cafe", slug="race-cafe-loyalty")
        with restaurant_context(restaurant.pk):
            CafeSettings.objects.create(name="Race cafe")
            LoyaltySettings.objects.create(min_redeem_points=100, redeem_points=100, redeem_value=Decimal("50"))
            category = Category.objects.create(name="Race")
            product = Product.objects.create(category=category, name="Race coffee", price=Decimal("500"))
            customer = Customer.objects.create(name="Racer", phone="9800000099")
            loyalty_service.manual_adjustment(customer.pk, points=100, reason="setup", staff=None)
        barrier = threading.Barrier(2)
        outcomes = []

        def redeem():
            try:
                with restaurant_context(restaurant.pk):
                    barrier.wait(timeout=5)
                    create_paid_order(
                        cart=[{"product_id": product.pk, "quantity": 1}],
                        order_type=Order.Type.TAKEAWAY,
                        payment_method=Payment.Method.CARD,
                        amount_received="0",
                        discount="0",
                        notes="",
                        staff=None,
                        customer_id=customer.pk,
                        loyalty_points_to_redeem=100,
                    )
                outcomes.append("ok")
            except ValidationError:
                outcomes.append("rejected")
            finally:
                connection.close()

        threads = [threading.Thread(target=redeem) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(sorted(outcomes), ["ok", "rejected"])
        with restaurant_context(restaurant.pk):
            customer.refresh_from_db()
            self.assertEqual(PointsTransaction.objects.filter(kind="redeem").count(), 1)
            self.assertEqual(customer.loyalty_points, 20)  # 100 spent, then 20 earned on the 450 paid


class SafeDeleteTests(TestCase):
    """Delete buttons everywhere: unused records go, records with history are kept."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="crud-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="crud-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.client.force_login(self.manager)

    def delete(self, name, obj):
        return self.client.post(reverse(name, args=[obj.pk]), follow=True)

    def test_unused_records_can_be_deleted(self):
        category = Category.objects.create(name="Empty category")
        holder = Category.objects.create(name="Holder")
        product = Product.objects.create(category=holder, name="Holder item", price=Decimal("10"))
        addon = ProductAddon.objects.create(product=product, name="Extra shot", price=Decimal("5"))
        table = CafeTable.objects.create(name="Patio", number=91, seats=2)
        ingredient = Ingredient.objects.create(name="Unused syrup", unit="ml")
        supplier = Supplier.objects.create(name="Unused supplier")
        expense = Expense.objects.create(category="Misc", description="Typo entry", amount=Decimal("50"))
        customer = Customer.objects.create(name="Mistake", phone="9800000091")
        for url, obj, model in [
            ("category-delete", category, Category),
            ("addon-delete", addon, ProductAddon),
            ("table-delete", table, CafeTable),
            ("ingredient-delete", ingredient, Ingredient),
            ("supplier-delete", supplier, Supplier),
            ("expense-delete", expense, Expense),
            ("customer-delete", customer, Customer),
        ]:
            response = self.delete(url, obj)
            self.assertContains(response, "was deleted", msg_prefix=url)
            self.assertFalse(model.objects.filter(pk=obj.pk).exists(), url)

    def test_records_with_history_are_kept(self):
        category = Category.objects.create(name="Busy category")
        product = Product.objects.create(category=category, name="Busy latte", price=Decimal("100"))
        table = CafeTable.objects.create(name="Window", number=92, seats=2)
        customer = Customer.objects.create(name="Regular", phone="9800000092")
        create_order_for_later_payment(
            cart=[{"product_id": product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            discount="0",
            notes="",
            staff=self.manager,
            table_id=table.pk,
            customer_id=customer.pk,
        )
        response = self.delete("category-delete", category)
        self.assertContains(response, "can&#x27;t be deleted because it is linked to 1 product")
        response = self.delete("customer-delete", customer)
        self.assertContains(response, "can&#x27;t be deleted")
        self.assertContains(response, "1 order")
        self.assertContains(self.delete("table-delete", table), "can&#x27;t be deleted")
        for model, obj in [(Category, category), (Customer, customer), (CafeTable, table)]:
            self.assertTrue(model.objects.filter(pk=obj.pk).exists())

    def test_cashier_cannot_delete_and_archived_items_can_be_restored(self):
        table = CafeTable.objects.create(name="Old corner", number=93, seats=4, is_active=False)
        supplier = Supplier.objects.create(name="Old supplier", is_active=False)
        self.assertContains(self.client.get(reverse("tables")), "Archived tables")
        self.assertContains(self.client.get(reverse("inventory")), "ARCHIVED SUPPLIERS")
        self.client.post(reverse("table-restore", args=[table.pk]))
        self.client.post(reverse("supplier-restore", args=[supplier.pk]))
        table.refresh_from_db()
        supplier.refresh_from_db()
        self.assertTrue(table.is_active and supplier.is_active)
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.post(reverse("table-delete", args=[table.pk])).status_code, 403)
        self.assertTrue(CafeTable.objects.filter(pk=table.pk).exists())


class GlobalSearchTests(TestCase):
    """Top-bar search: finds orders, customers and menu items, limited by role and cafe."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="search-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="search-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        category = Category.objects.create(name="Search drinks")
        self.product = Product.objects.create(category=category, name="Hazelnut Latte", price=Decimal("250"))
        self.customer = Customer.objects.create(name="Sita Sharma", phone="9812345678")
        self.order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.manager,
            customer_id=self.customer.pk,
        )

    def test_manager_finds_orders_customers_menu_and_pages(self):
        self.client.force_login(self.manager)
        data = self.client.get(reverse("search"), {"q": "sita", "format": "json"}).json()
        titles = {group["title"]: group for group in data["groups"]}
        self.assertIn("Orders", titles)
        self.assertIn("Customers", titles)
        self.assertEqual(titles["Customers"]["items"][0]["url"], reverse("customer-record", args=[self.customer.pk]))
        menu = self.client.get(reverse("search"), {"q": "hazel", "format": "json"}).json()
        self.assertEqual(menu["groups"][0]["title"], "Menu items")
        pages = self.client.get(reverse("search"), {"q": "payroll", "format": "json"}).json()
        self.assertEqual(pages["groups"][0]["items"][0]["url"], reverse("payroll"))
        page = self.client.get(reverse("search"), {"q": self.order.number})
        self.assertContains(page, reverse("order-detail", args=[self.order.pk]))
        self.assertContains(self.client.get(reverse("dashboard")), 'id="globalSearchInput"')

    def test_cashier_sees_orders_but_not_customers_menu_or_manager_pages(self):
        self.client.force_login(self.cashier)
        data = self.client.get(reverse("search"), {"q": "sita", "format": "json"}).json()
        titles = [group["title"] for group in data["groups"]]
        self.assertIn("Orders", titles)
        self.assertNotIn("Customers", titles)
        self.assertEqual(self.client.get(reverse("search"), {"q": "hazel", "format": "json"}).json()["groups"], [])
        self.assertEqual(self.client.get(reverse("search"), {"q": "payroll", "format": "json"}).json()["groups"], [])

    def test_short_queries_and_other_cafes_return_nothing(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("search"), {"q": "s", "format": "json"}).json()["groups"], [])
        other = Restaurant.objects.create(name="Other search cafe", slug="other-search-cafe")
        with restaurant_context(other.pk):
            Customer.objects.create(name="Sita Elsewhere", phone="9800000777")
        data = self.client.get(reverse("search"), {"q": "elsewhere", "format": "json"}).json()
        self.assertEqual(data["groups"], [])


class ProductSizeTests(TestCase):
    """Sizes (Medium / Large, 60 ml / 180 ml): pricing, stock use, rewards, editor and printouts."""

    def setUp(self):
        from cafe import loyalty as loyalty_service

        self.loyalty = loyalty_service
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        CafeSettings.objects.update(tax_rate=Decimal("0"))
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="size-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.category = Category.objects.create(name="Spirits")
        self.whisky = Product.objects.create(category=self.category, name="Old Durbar", price=Decimal("300"), earns_stamp=True)
        self.peg = ProductVariant.objects.create(product=self.whisky, name="60 ml", price=Decimal("300"), stock_multiplier=Decimal("1"), is_default=True, sort_order=0)
        self.large = ProductVariant.objects.create(product=self.whisky, name="180 ml", price=Decimal("850"), stock_multiplier=Decimal("3"), sort_order=1)
        self.bottle_stock = Ingredient.objects.create(name="Old Durbar", unit="ml", stock=Decimal("1000"), reorder_level=Decimal("0"))
        Recipe.objects.create(product=self.whisky, ingredient=self.bottle_stock, quantity=Decimal("60"))

    def sell(self, cart, **extra):
        return create_paid_order(
            cart=cart,
            order_type=Order.Type.TAKEAWAY,
            payment_method=Payment.Method.CASH,
            amount_received="5000",
            discount="0",
            notes="",
            staff=self.manager,
            **extra,
        )

    def test_two_sizes_of_one_product_price_and_stock(self):
        order = self.sell([
            {"product_id": self.whisky.pk, "variant_id": self.peg.pk, "quantity": 2},
            {"product_id": self.whisky.pk, "variant_id": self.large.pk, "quantity": 1},
        ])
        self.assertEqual(order.subtotal, Decimal("1450.00"))
        names = sorted(item.display_name for item in order.items.all())
        self.assertEqual(names, ["Old Durbar (180 ml)", "Old Durbar (60 ml)"])
        self.bottle_stock.refresh_from_db()
        # 2 × 60 ml + 1 × 180 ml = 300 ml used
        self.assertEqual(self.bottle_stock.stock, Decimal("700.000"))

    def test_size_is_required_and_must_be_on_sale(self):
        with self.assertRaisesMessage(ValidationError, "Choose a size for Old Durbar."):
            self.sell([{"product_id": self.whisky.pk, "quantity": 1}])
        self.large.is_available = False
        self.large.save()
        with self.assertRaisesMessage(ValidationError, "The chosen size of Old Durbar is not available."):
            self.sell([{"product_id": self.whisky.pk, "variant_id": self.large.pk, "quantity": 1}])
        with self.assertRaisesMessage(ValidationError, "duplicate"):
            self.sell([
                {"product_id": self.whisky.pk, "variant_id": self.peg.pk, "quantity": 1},
                {"product_id": self.whisky.pk, "variant_id": self.peg.pk, "quantity": 1},
            ])

    def test_reward_gives_the_smallest_size_free(self):
        rules = self.loyalty.get_settings()
        rules.is_enabled = True
        rules.stamps_enabled = True
        rules.stamp_card_size = 5
        rules.save()
        reward = Reward.objects.create(name="Free peg", stamps_required=5)
        reward.products.add(self.whisky)
        customer = Customer.objects.create(name="Ram Thapa", phone="9811111111")
        self.loyalty.manual_adjustment(customer.pk, stamps=5, reason="Setup", staff=self.manager)
        order = self.sell(
            [{"product_id": self.whisky.pk, "variant_id": self.large.pk, "quantity": 1}],
            customer_id=customer.pk,
            stamp_reward={"reward_id": reward.pk, "product_id": self.whisky.pk},
        )
        self.assertEqual(order.reward_discount, Decimal("300.00"))
        self.assertEqual(order.total, Decimal("550.00"))

    def test_pos_menu_lists_sizes_and_bill_kot_show_size(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse("pos"))
        self.assertContains(response, 'id="posMenu"')
        self.assertContains(response, "2 sizes")
        menu = response.context["pos_menu"][str(self.whisky.pk)]
        self.assertEqual([size["name"] for size in menu["sizes"]], ["60 ml", "180 ml"])
        order = self.sell([{"product_id": self.whisky.pk, "variant_id": self.large.pk, "quantity": 1}])
        self.assertContains(self.client.get(reverse("receipt-print", args=[order.pk])), "Old Durbar (180 ml)")
        self.assertContains(self.client.get(reverse("kot-print", args=[order.pk])), "[180 ML]")
        # The line keeps its size name after the size is deleted.
        self.large.delete()
        item = order.items.get()
        self.assertIsNone(item.variant_id)
        self.assertEqual(item.display_name, "Old Durbar (180 ml)")

    def editor_data(self, product=None, sizes=(), has_sizes=True, price=""):
        data = {
            "name": "Pizza",
            "category": self.category.pk,
            "description": "",
            "price": price,
            "stock_quantity": "",
            "is_available": "on",
            "sizes-TOTAL_FORMS": str(len(sizes)),
            "sizes-INITIAL_FORMS": str(sum(1 for size in sizes if size.get("id"))),
            "sizes-MIN_NUM_FORMS": "0",
            "sizes-MAX_NUM_FORMS": "12",
        }
        if has_sizes:
            data["has_sizes"] = "on"
        for index, size in enumerate(sizes):
            prefix = f"sizes-{index}-"
            data.update({
                prefix + "id": size.get("id", ""),
                prefix + "product": product.pk if product else "",
                prefix + "name": size["name"],
                prefix + "price": size["price"],
                prefix + "stock_multiplier": size.get("mult", "1"),
                prefix + "ORDER": str(index + 1),
            })
            if size.get("default"):
                data[prefix + "is_default"] = "on"
            if size.get("available", True):
                data[prefix + "is_available"] = "on"
            if size.get("delete"):
                data[prefix + "DELETE"] = "on"
        return data

    def test_editor_creates_edits_and_removes_sizes(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse("product-add"), self.editor_data(sizes=[
            {"name": "Medium", "price": "650"},
            {"name": "Large", "price": "900", "mult": "1.5", "default": True},
        ]))
        self.assertEqual(response.status_code, 302)
        pizza = Product.objects.get(name="Pizza")
        self.assertEqual(pizza.price, Decimal("900.00"))
        self.assertEqual([size.name for size in pizza.variants.all()], ["Medium", "Large"])
        medium, large = pizza.variants.all()

        self.client.post(reverse("product-edit", args=[pizza.pk]), self.editor_data(product=pizza, sizes=[
            {"id": medium.pk, "name": "Medium", "price": "700", "default": True},
            {"id": large.pk, "name": "Large", "price": "900", "delete": True},
        ]))
        pizza.refresh_from_db()
        self.assertEqual([(size.name, size.price) for size in pizza.variants.all()], [("Medium", Decimal("700.00"))])
        self.assertEqual(pizza.price, Decimal("700.00"))

        self.client.post(reverse("product-edit", args=[pizza.pk]), self.editor_data(product=pizza, has_sizes=False, price="750"))
        pizza.refresh_from_db()
        self.assertFalse(pizza.variants.exists())
        self.assertEqual(pizza.price, Decimal("750.00"))

    def test_editor_rejects_duplicate_names_and_missing_price(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse("product-add"), self.editor_data(sizes=[
            {"name": "Large", "price": "650"},
            {"name": "large", "price": "900"},
        ]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Product.objects.filter(name="Pizza").exists())
        response = self.client.post(reverse("product-add"), self.editor_data(has_sizes=False))
        self.assertContains(response, "Enter a price, or switch on sizes and add them.")

    def test_editor_ignores_blank_size_rows(self):
        """A starter row cleared on screen must not block the save (it came back as an empty box)."""
        self.client.force_login(self.manager)
        data = self.editor_data(sizes=[
            {"name": "", "price": ""},
            {"name": "Small", "price": "200", "default": True},
            {"name": "Large", "price": "400"},
        ])
        response = self.client.post(reverse("product-add"), data)
        self.assertEqual(response.status_code, 302)
        pizza = Product.objects.get(name="Pizza")
        self.assertEqual([size.name for size in pizza.variants.all()], ["Small", "Large"])
        # A gap in the row numbers (a row removed on screen) is also fine.
        data = self.editor_data(sizes=[{"name": "Half", "price": "500"}, {"name": "Full", "price": "900"}])
        data["name"] = "Calzone"
        gap = {key.replace("sizes-1-", "sizes-2-"): value for key, value in data.items() if key.startswith("sizes-1-")}
        data = {key: value for key, value in data.items() if not key.startswith("sizes-1-")}
        data.update(gap)
        data["sizes-TOTAL_FORMS"] = "3"
        response = self.client.post(reverse("product-add"), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Product.objects.get(name="Calzone").variants.count(), 2)

    @override_settings(
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
    )
    def test_editor_shows_reason_when_photo_storage_fails(self):
        self.client.force_login(self.manager)
        buffer = BytesIO()
        Image.new("RGB", (20, 20), (200, 100, 50)).save(buffer, format="JPEG")
        data = self.editor_data(sizes=[{"name": "Small", "price": "200", "default": True}])
        data["image"] = SimpleUploadedFile("pizza.jpg", buffer.getvalue(), content_type="image/jpeg")
        from django.core.files.storage import FileSystemStorage

        with mock.patch.object(FileSystemStorage, "_save", side_effect=RuntimeError("Invalid api_key")):
            with self.assertLogs("cafe.views", level="ERROR"):
                response = self.client.post(reverse("product-add"), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The photo could not be uploaded (Invalid api_key)")
        self.assertFalse(Product.objects.filter(name="Pizza").exists())


class ConfirmationMessageTests(TestCase):
    """Every add, edit and delete tells the user what happened."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        self.manager = get_user_model().objects.create_user(username="msg-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.client.force_login(self.manager)

    def messages_of(self, response):
        return [(m.tags, str(m)) for m in response.context["messages"]]

    def test_add_edit_delete_category_show_messages(self):
        response = self.client.post(reverse("category-add"), {"name": "Momo", "description": "", "is_active": "on"}, follow=True)
        self.assertIn(("success", "Category “Momo” added."), self.messages_of(response))
        self.assertContains(response, "fa-circle-check")
        category = Category.objects.get(name="Momo")
        response = self.client.post(reverse("category-edit", args=[category.pk]), {"name": "Steam momo", "description": "", "is_active": "on"}, follow=True)
        self.assertIn(("success", "Category “Steam momo” saved."), self.messages_of(response))
        response = self.client.post(reverse("category-delete", args=[category.pk]), follow=True)
        self.assertIn(("success", "Steam momo was deleted."), self.messages_of(response))

    def test_supplier_add_and_errors_are_red(self):
        response = self.client.post(reverse("supplier-add"), {"name": "Himalayan Beans", "phone": "", "email": "", "is_active": "on"}, follow=True)
        self.assertIn(("success", "Supplier “Himalayan Beans” added."), self.messages_of(response))
        category = Category.objects.create(name="Busy")
        Product.objects.create(category=category, name="Keeps it busy", price=Decimal("10"))
        response = self.client.post(reverse("category-delete", args=[category.pk]), follow=True)
        tags = [tag for tag, _ in self.messages_of(response)]
        self.assertIn("danger", tags)
        self.assertContains(response, "alert-danger")


class CustomerCreditBillingTests(TestCase):
    """Billing: put an order on a customer's credit, turning credit on from the bill."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        CafeSettings.objects.update(tax_rate=Decimal("0"), accept_credit=True)
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="credit-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="credit-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        category = Category.objects.create(name="Credit food")
        self.product = Product.objects.create(category=category, name="Thakali set", price=Decimal("450"))
        self.customer = Customer.objects.create(name="Hari Office", phone="9811122233")
        self.order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.manager,
        )

    def test_bill_shows_credit_state_and_manager_can_turn_it_on(self):
        self.client.force_login(self.manager)
        page = self.client.get(reverse("order-detail", args=[self.order.pk]))
        self.assertContains(page, "Hari Office · 9811122233 — credit off")
        self.assertContains(page, 'data-credit-enable')
        url = reverse("customer-credit-limit", args=[self.customer.pk])
        self.assertEqual(self.client.post(url, {"credit_limit": "0"}).status_code, 400)
        data = self.client.post(url, {"credit_limit": "5000"}).json()
        self.assertEqual((data["allows_credit"], data["available_credit"]), (True, "5000.00"))
        serve_items(self.order)
        response = self.client.post(
            reverse("order-pay", args=[self.order.pk]),
            {"payment_method": "credit", "customer_id": self.customer.pk, "amount_received": "0"},
            follow=True,
        )
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.credit_balance, Decimal("900.00"))
        self.assertTrue(self.order.payment.__class__.objects.get(order=self.order).is_settled)
        # The limit can't go below what the customer already owes.
        error = self.client.post(url, {"credit_limit": "500"})
        self.assertEqual(error.status_code, 400)
        self.assertIn("already owes", error.json()["error"])

    def test_split_bill_between_cash_online_and_credit(self):
        from .models import Payment, PaymentPart
        from .services import cash_sales_for_date, payment_method_totals

        Customer.objects.filter(pk=self.customer.pk).update(allows_credit=True, credit_limit=Decimal("5000"))
        self.client.force_login(self.cashier)
        url = reverse("order-pay", args=[self.order.pk])
        page = self.client.get(reverse("order-detail", args=[self.order.pk]))
        self.assertContains(page, 'value="split"')
        serve_items(self.order)
        # The shares must add up to the bill (900).
        self.client.post(
            url,
            {"payment_method": "split", "split_method": ["cash", "digital"], "split_amount": ["300", "300"]},
        )
        payment = Payment.objects.get(order=self.order)
        self.assertFalse(payment.is_settled)
        # Credit needs a customer.
        self.client.post(
            url,
            {"payment_method": "split", "split_method": ["cash", "credit"], "split_amount": ["600", "300"]},
        )
        payment.refresh_from_db()
        self.assertFalse(payment.is_settled)
        self.client.post(
            url,
            {
                "payment_method": "split",
                "split_method": ["cash", "digital", "credit", "cash"],
                "split_amount": ["300", "300", "300", ""],
                "customer_id": self.customer.pk,
            },
        )
        payment.refresh_from_db()
        self.assertTrue(payment.is_settled)
        self.assertEqual(payment.method, "split")
        self.assertEqual((payment.paid_amount, payment.credit_due), (Decimal("600.00"), Decimal("300.00")))
        self.assertEqual(
            list(PaymentPart.objects.filter(payment=payment).values_list("method", "amount")),
            [("cash", Decimal("300.00")), ("digital", Decimal("300.00")), ("credit", Decimal("300.00"))],
        )
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.credit_balance, Decimal("300.00"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_state, "part_credit")
        self.assertEqual(cash_sales_for_date(timezone.localdate()), Decimal("300.00"))
        totals = {row["method"]: row["total"] for row in payment_method_totals(Payment.objects.filter(order=self.order))}
        self.assertEqual(totals, {"cash": Decimal("300.00"), "digital": Decimal("300.00")})
        receipt = self.client.get(reverse("receipt", args=[self.order.pk]))
        self.assertContains(receipt, "Split bill")
        self.assertContains(receipt, "3. Credit")

    def test_items_can_be_ticked_served_and_unserved_items_cancelled(self):
        from .models import OrderItem, Payment

        CafeSettings.objects.update(tax_rate=Decimal("10"))
        tea = Product.objects.create(category=self.product.category, name="Masala tea", price=Decimal("100"), stock_quantity=10)
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 2}, {"product_id": tea.pk, "quantity": 3}],
            order_type=Order.Type.TAKEAWAY,
            discount="200",
            notes="",
            staff=self.manager,
        )
        # 900 + 300 = 1200, less 200 = 1000, plus 10% tax = 1100.
        self.assertEqual(order.total, Decimal("1100.00"))
        thakali = order.items.get(product=self.product)
        tea_line = order.items.get(product=tea)
        tea.refresh_from_db()
        self.assertEqual(tea.stock_quantity, 7)

        self.client.force_login(self.cashier)
        page = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(page, reverse("order-item-served", args=[thakali.pk]))
        # Cancel sits beside the Served box for front-of-house staff too.
        self.assertContains(page, reverse("order-item-cancel", args=[thakali.pk]))
        response = self.client.post(
            reverse("order-item-served", args=[thakali.pk]), {"served": "on"}, HTTP_X_REQUESTED_WITH="fetch"
        )
        self.assertEqual(response.json(), {"served": True})
        thakali.refresh_from_db()
        self.assertTrue(thakali.served)
        self.assertIsNotNone(thakali.served_at)
        # Kitchen staff cannot cancel items.
        kitchen = get_user_model().objects.create_user(username="cancel-kitchen", password="long-safe-password")
        StaffProfile.objects.create(user=kitchen, role=StaffProfile.Role.KITCHEN)
        self.client.force_login(kitchen)
        self.assertEqual(self.client.post(reverse("order-item-cancel", args=[tea_line.pk])).status_code, 403)

        self.client.force_login(self.manager)
        page = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(page, reverse("order-item-cancel", args=[tea_line.pk]))
        # A served item cannot be cancelled.
        self.client.post(reverse("order-item-cancel", args=[thakali.pk]))
        self.assertTrue(OrderItem.objects.filter(pk=thakali.pk).exists())
        response = self.client.post(reverse("order-item-cancel", args=[tea_line.pk]), follow=True)
        self.assertContains(response, "Cancelled 3× Masala tea")
        self.assertFalse(OrderItem.objects.filter(pk=tea_line.pk).exists())
        order.refresh_from_db()
        # 900 less 200 = 700, plus 10% tax = 770.
        self.assertEqual((order.subtotal, order.discount, order.tax, order.total), (Decimal("900.00"), Decimal("200.00"), Decimal("70.00"), Decimal("770.00")))
        self.assertEqual(Payment.objects.get(order=order).amount, Decimal("770.00"))
        tea.refresh_from_db()
        self.assertEqual(tea.stock_quantity, 10)
        # The last item cannot be cancelled; cancel the whole order instead.
        self.client.post(reverse("order-item-served", args=[thakali.pk]), {})
        self.client.post(reverse("order-item-cancel", args=[thakali.pk]))
        self.assertTrue(OrderItem.objects.filter(pk=thakali.pk).exists())
        # Once paid, items cannot be cancelled.
        serve_items(order)
        collect_order_payment(order_id=order.pk, payment_method="cash", amount_received="770", staff=self.manager)
        with self.assertRaises(ValidationError):
            cancel_order_item(thakali.pk, self.manager)

    def test_table_can_add_more_items_to_its_open_order(self):
        import json as _json
        from .models import Payment

        CafeSettings.objects.update(tax_rate=Decimal("10"), auto_print_kot=True)
        table = CafeTable.objects.create(number=41, seats=4)
        tea = Product.objects.create(category=self.product.category, name="Masala tea", price=Decimal("100"), stock_quantity=10)
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.DINE_IN,
            table_id=table.pk,
            discount="50",
            notes="",
            staff=self.manager,
        )
        # 450 less 50 = 400, plus 10% = 440.
        self.assertEqual(order.total, Decimal("440.00"))
        Order.objects.filter(pk=order.pk).update(status=Order.Status.READY)
        waiter = get_user_model().objects.create_user(username="add-waiter", password="long-safe-password")
        StaffProfile.objects.create(user=waiter, role=StaffProfile.Role.WAITER)
        self.client.force_login(waiter)

        # The Tables page opens the bill; it has no add button of its own.
        self.assertNotContains(self.client.get(reverse("tables")), f"?add_to={order.pk}")
        # In the POS the waiter can choose the busy table and add to its order.
        busy = self.client.get(reverse("pos") + f"?table={table.pk}")
        self.assertEqual(busy.context["selected_table_id"], table.pk)
        target = busy.context["open_orders"]["tables"][table.pk]
        self.assertEqual(target["url"], reverse("order-add-items", args=[order.pk]))
        self.assertEqual([(item["quantity"], item["name"]) for item in target["items"]], [(1, "Thakali set")])
        self.assertIsNone(busy.context["open_orders"]["fixed"])
        self.assertContains(busy, "occupied, add order")
        # Adding also starts from the billing section, where the waiter can also tick items served.
        billing = self.client.get(reverse("orders") + f"?order={order.pk}")
        self.assertContains(billing, f"?add_to={order.pk}")
        detail = self.client.get(reverse("order-detail", args=[order.pk]))
        self.assertContains(detail, f"?add_to={order.pk}")
        self.assertContains(detail, reverse("order-item-served", args=[order.items.get().pk]))
        page = self.client.get(reverse("pos") + f"?add_to={order.pk}")
        self.assertEqual(page.context["add_to_order"], order)
        self.assertContains(page, '<span id="confirmLabel">Add order</span>')
        self.assertEqual(page.context["open_orders"]["fixed"]["url"], reverse("order-add-items", args=[order.pk]))
        served = self.client.post(
            reverse("order-item-served", args=[order.items.get().pk]), {"served": "on"}, HTTP_X_REQUESTED_WITH="fetch"
        )
        self.assertEqual(served.json(), {"served": True})
        response = self.client.post(
            reverse("order-add-items", args=[order.pk]),
            data=_json.dumps({"items": [{"product_id": tea.pk, "quantity": 2}], "notes": "Less sugar"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["round"], 2)
        order.refresh_from_db()
        # 450 + 200 = 650 less 50 = 600, plus 10% = 660.
        self.assertEqual((order.subtotal, order.discount, order.tax, order.total), (Decimal("650.00"), Decimal("50.00"), Decimal("60.00"), Decimal("660.00")))
        self.assertEqual(Payment.objects.get(order=order).amount, Decimal("660.00"))
        self.assertEqual(order.status, Order.Status.PREPARING)
        self.assertEqual(order.notes, "Less sugar")
        self.assertEqual(list(order.items.values_list("product_name", "round")), [("Thakali set", 1), ("Masala tea", 2)])
        tea.refresh_from_db()
        self.assertEqual(tea.stock_quantity, 8)
        self.assertEqual(Order.objects.filter(table=table).count(), 1)
        # The kitchen ticket for the new round shows only the added items.
        self.assertIn("round=2", self.client.session["auto_print_url"])
        kot = self.client.get(reverse("kot-print", args=[order.pk]) + "?round=2")
        self.assertContains(kot, "ADDED ITEMS")
        self.assertContains(kot, "Masala tea")
        self.assertNotContains(kot, "Thakali set")
        self.assertNotContains(kot, "REPRINT")
        # The waiter sees Cancel beside Served on each item that has not been served.
        tea_line = order.items.get(product=tea)
        self.assertContains(
            self.client.get(reverse("order-detail", args=[order.pk])), reverse("order-item-cancel", args=[tea_line.pk])
        )

        # Paid orders take no more items.
        serve_items(order)
        collect_order_payment(order_id=order.pk, payment_method="cash", amount_received="660", staff=self.manager)
        response = self.client.post(
            reverse("order-add-items", args=[order.pk]),
            data=_json.dumps({"items": [{"product_id": tea.pk, "quantity": 1}]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("already paid", response.json()["error"])
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PREPARING)
        paid = self.client.get(reverse("pos") + f"?table={table.pk}")
        self.assertEqual((paid.context["selected_table_id"], paid.context["open_orders"]["tables"]), ("", {}))
        self.assertNotContains(paid, "occupied, add order")

    def test_payment_qr_pops_up_on_the_bill(self):
        order, _, _ = self.two_item_order()
        bill = reverse("order-detail", args=[order.pk])
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(bill), "Add your payment QR in Settings")
        self.client.force_login(self.cashier)
        page = self.client.get(bill)
        self.assertContains(page, "Ask a manager to add it in Settings")
        self.assertNotContains(page, "data-qr-dialog")

        cafe = CafeSettings.objects.first() or CafeSettings.objects.create()
        cafe.payment_qr = "cafe/our-qr.png"
        cafe.save()
        page = self.client.get(bill)
        self.assertContains(page, "data-qr-dialog", count=1)
        self.assertContains(page, "cafe/our-qr")
        self.assertNotContains(page, "Ask a manager to add it in Settings")

        cafe.accept_digital = False
        cafe.save()
        self.assertNotContains(self.client.get(bill), "data-qr-pay")

    def two_item_order(self):
        tea = Product.objects.create(category=self.product.category, name="Masala tea", price=Decimal("100"))
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}, {"product_id": tea.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.manager,
        )
        return order, order.items.get(product=self.product), order.items.get(product=tea)

    def test_payment_waits_until_every_item_is_served(self):
        order, thakali, tea = self.two_item_order()
        self.client.force_login(self.cashier)
        pay = lambda: self.client.post(
            reverse("order-pay", args=[order.pk]), {"payment_method": "card", "amount_received": "0"}, follow=True
        )
        self.assertContains(pay(), "Not served yet: 1× Thakali set, 2× Masala tea.")
        self.client.post(reverse("order-item-served", args=[thakali.pk]), {"served": "on"})
        self.assertContains(pay(), "Not served yet: 2× Masala tea.")
        order.payment.refresh_from_db()
        self.assertFalse(order.payment.is_settled)

        # An item that never arrived can come off, even if the kitchen completed the order.
        Order.objects.filter(pk=order.pk).update(status=Order.Status.COMPLETED)
        self.client.post(reverse("order-item-cancel", args=[tea.pk]))
        self.assertNotContains(pay(), "Not served yet")
        order.payment.refresh_from_db()
        self.assertTrue(order.payment.is_settled)
        self.assertEqual(order.payment.paid_amount, Decimal("450.00"))

    def test_discount_can_be_given_when_the_bill_is_paid(self):
        cafe = CafeSettings.objects.first() or CafeSettings.objects.create()
        cafe.tax_rate = Decimal("13")
        cafe.save()
        order, _thakali, _tea = self.two_item_order()  # 650 before tax
        url = reverse("order-discount", args=[order.pk])
        billing = reverse("orders") + f"?order={order.pk}"
        self.client.force_login(self.cashier)
        self.assertContains(self.client.get(billing), url)
        self.assertContains(self.client.get(reverse("order-detail", args=[order.pk])), url)

        response = self.client.post(url, {"discount": "50", "next": billing})
        self.assertRedirects(response, billing)
        order.refresh_from_db()
        order.payment.refresh_from_db()
        self.assertEqual((order.discount, order.tax, order.total), (Decimal("50"), Decimal("78"), Decimal("678")))
        self.assertEqual(order.payment.amount, Decimal("678"))

        # Applying again replaces the discount instead of adding to it, and bad amounts change nothing.
        self.client.post(url, {"discount": "100"})
        for bad in ("-1", "651", "abc", "NaN", "1e30"):
            self.client.post(url, {"discount": bad})
        order.refresh_from_db()
        self.assertEqual((order.discount, order.total), (Decimal("100"), Decimal("621.50")))
        self.client.post(url, {"discount": ""})
        order.refresh_from_db()
        self.assertEqual((order.discount, order.total), (Decimal("0"), Decimal("734.50")))

        # A full discount can be taken back, with the tax returning.
        self.client.post(url, {"discount": "650"})
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("0"))
        self.client.post(url, {"discount": "50"})
        serve_items(order)
        self.client.post(reverse("order-pay", args=[order.pk]), {"payment_method": "cash", "amount_received": "700"})
        order.payment.refresh_from_db()
        self.assertEqual((order.payment.paid_amount, order.payment.change), (Decimal("678"), Decimal("22")))
        self.client.post(url, {"discount": "0"})
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("678"))

    def test_percent_buttons_give_the_discount(self):
        order, _thakali, _tea = self.two_item_order()  # 650
        self.client.force_login(self.cashier)
        url = reverse("order-discount", args=[order.pk])
        for percent, amount in (("5", "32.50"), ("10", "65"), ("20", "130"), ("30", "195"), ("40", "260")):
            # What is typed in the amount box does not count when a percentage is tapped.
            self.client.post(url, {"percent": percent, "discount": "abc"})
            order.refresh_from_db()
            self.assertEqual(order.discount, Decimal(amount))
        self.assertEqual([c["percent"] for c in order.discount_choices if c["active"]], [40])
        self.assertContains(self.client.get(reverse("orders") + f"?order={order.pk}"), 'class="is-active" aria-pressed="true">40%')
        self.assertFalse(order.has_amount_discount)
        for bad in ("50", "abc", "-10"):
            self.client.post(url, {"percent": bad})
        order.refresh_from_db()
        self.assertEqual(order.discount, Decimal("260"))
        self.client.post(url, {"discount": "77"})
        order.refresh_from_db()
        self.assertTrue(order.has_amount_discount)
        # Remove
        self.client.post(url, {"percent": "0", "discount": "77"})
        order.refresh_from_db()
        self.assertEqual((order.discount, order.total), (Decimal("0"), Decimal("650")))

        # A free item from a reward is not discounted twice.
        Order.objects.filter(pk=order.pk).update(discount=Decimal("100"), reward_discount=Decimal("100"))
        self.client.post(url, {"percent": "10"})
        order.refresh_from_db()
        self.assertEqual((order.manual_discount, order.total), (Decimal("55"), Decimal("495")))

    def test_discount_at_payment_keeps_rewards_and_the_orders_tax_rate(self):
        order, _thakali, _tea = self.two_item_order()
        # 100 off with a stamp reward and 10% tax, while the cafe now charges another rate.
        Order.objects.filter(pk=order.pk).update(
            discount=Decimal("100"), reward_discount=Decimal("100"), tax=Decimal("55"), total=Decimal("605")
        )
        self.client.force_login(self.cashier)
        url = reverse("order-discount", args=[order.pk])
        self.client.post(url, {"discount": "50"})
        order.refresh_from_db()
        self.assertEqual(order.discount, Decimal("150"))
        self.assertEqual(order.manual_discount, Decimal("50"))
        self.assertEqual((order.tax, order.total), (Decimal("50"), Decimal("550")))
        self.client.post(url, {"discount": "551"})
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal("550"))

    def test_waiters_and_kitchen_cannot_give_a_discount(self):
        order, _thakali, _tea = self.two_item_order()
        for role in ("waiter", "kitchen"):
            StaffProfile.objects.filter(user=self.cashier).update(role=role)
            self.client.force_login(get_user_model().objects.get(pk=self.cashier.pk))
            self.client.post(reverse("order-discount", args=[order.pk]), {"discount": "50"})
            order.refresh_from_db()
            self.assertEqual(order.discount, Decimal("0"))

    def test_paid_item_has_cancel_and_refund_for_managers(self):
        order, thakali, tea = self.two_item_order()
        refund_url = reverse("order-refund", args=[order.pk])
        billing_url = reverse("orders") + f"?order={order.pk}"
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(billing_url), refund_url)
        serve_items(order)
        collect_order_payment(order_id=order.pk, payment_method="cash", amount_received="650", staff=self.manager)
        for url in (billing_url, reverse("order-detail", args=[order.pk])):
            page = self.client.get(url)
            self.assertContains(page, f"{refund_url}?item={tea.pk}")
            self.assertNotContains(page, reverse("order-item-cancel", args=[tea.pk]))

        form = self.client.get(f"{refund_url}?item={tea.pk}")
        self.assertEqual({item.pk: item.refund_quantity for item in form.context["items"]}, {thakali.pk: 0, tea.pk: 2})
        self.client.post(refund_url, {f"qty_{tea.pk}": "2", f"qty_{thakali.pk}": "0", "method": "cash", "reason": "Wrong item"})
        self.assertEqual(order.refunds.get().amount, Decimal("200.00"))
        page = self.client.get(billing_url)
        self.assertNotContains(page, f"{refund_url}?item={tea.pk}")
        self.assertContains(page, '<span class="item-refunded">Refunded</span>', html=True)
        self.assertContains(page, f"{refund_url}?item={thakali.pk}")

        self.client.force_login(self.cashier)
        self.assertNotContains(self.client.get(billing_url), refund_url)

    def test_cancelling_the_only_item_cancels_the_order_for_managers(self):
        self.client.force_login(self.manager)
        page = self.client.get(reverse("orders") + f"?order={self.order.pk}")
        self.assertContains(page, "This is the only item, so the whole order will be cancelled")
        self.client.force_login(self.cashier)
        page = self.client.get(reverse("orders") + f"?order={self.order.pk}")
        self.assertNotContains(page, "This is the only item, so the whole order will be cancelled")

    def test_split_bill_is_not_accepted_when_creating_a_paid_order(self):
        with self.assertRaises(ValidationError):
            create_paid_order(
                cart=[{"product_id": self.product.pk, "quantity": 1}],
                order_type=Order.Type.TAKEAWAY,
                payment_method="split",
                amount_received="450",
                discount="0",
                notes="",
                staff=self.manager,
            )

    def test_cashier_cannot_change_limits_but_sees_how_to_get_help(self):
        self.client.force_login(self.cashier)
        page = self.client.get(reverse("order-detail", args=[self.order.pk]))
        self.assertContains(page, "data-credit-ask")
        self.assertNotContains(page, "data-credit-enable")
        response = self.client.post(reverse("customer-credit-limit", args=[self.customer.pk]), {"credit_limit": "5000"})
        self.assertIn(response.status_code, (302, 403))
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.allows_credit)


    def test_customer_record_shows_orders_favourites_and_credit(self):
        self.client.force_login(self.manager)
        self.client.post(reverse("customer-credit-limit", args=[self.customer.pk]), {"credit_limit": "5000"})
        serve_items(self.order)
        self.client.post(
            reverse("order-pay", args=[self.order.pk]),
            {"payment_method": "credit", "customer_id": self.customer.pk, "amount_received": "0"},
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.customer, self.customer)

        url = reverse("customer-record", args=[self.customer.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["stats"]["count"], 1)
        self.assertEqual(page.context["stats"]["spend"], Decimal("900.00"))
        self.assertEqual(page.context["favourites"][0]["product_name"], "Thakali set")
        self.assertEqual(page.context["favourites"][0]["quantity"], 2)
        self.assertContains(page, "2× Thakali set")
        self.assertContains(page, "On credit")
        self.assertContains(page, "Balance due")
        self.assertContains(self.client.get(reverse("customers")), url)

        repaid = self.client.post(
            reverse("credit-repayment", args=[self.customer.pk]), {"amount": "400", "method": "cash", "next": url}
        )
        self.assertRedirects(repaid, url)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.credit_balance, Decimal("500.00"))
        self.assertContains(self.client.get(url), "Credit repayment")

        self.client.force_login(self.cashier)
        self.assertIn(self.client.get(url).status_code, (302, 403))

    def test_customer_record_of_another_restaurant_is_not_found(self):
        other = Restaurant.objects.create(name="Other Record", slug="other-record")
        with restaurant_context(other.pk):
            outsider = Customer.objects.create(name="Outsider")
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("customer-record", args=[outsider.pk])).status_code, 404)


class ReportDateRangeTests(TestCase):
    """Reports: quick periods, custom From/To dates and the day-by-day table."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="report-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        category = Category.objects.create(name="Report food")
        self.product = Product.objects.create(category=category, name="Report momo", price=Decimal("200"))

    def make_order(self, days_ago):
        order = create_order_for_later_payment(
            cart=[{"product_id": self.product.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.manager,
        )
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return order

    def test_report_range_presets_and_custom_dates(self):
        from datetime import date

        from .views import report_range

        today = date(2026, 12, 25)  # a Friday
        self.assertEqual(report_range({}, today), ("today", today, today, ""))
        self.assertEqual(report_range({"period": "yesterday"}, today)[1:3], (date(2026, 12, 24), date(2026, 12, 24)))
        self.assertEqual(report_range({"period": "week"}, today)[1], date(2026, 12, 21))
        self.assertEqual(report_range({"period": "last7"}, today)[1], date(2026, 12, 19))
        self.assertEqual(report_range({"period": "month"}, today)[1], date(2026, 12, 1))
        self.assertEqual(report_range({"period": "last_month"}, today)[1:3], (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(report_range({"period": "last30"}, today)[1], date(2026, 11, 26))
        # Custom: reversed dates are swapped
        self.assertEqual(
            report_range({"period": "custom", "from": "2026-12-10", "to": "2026-12-01"}, today),
            ("custom", date(2026, 12, 1), date(2026, 12, 10), ""),
        )
        # From/To without "period" still counts as custom; one date means one day
        self.assertEqual(report_range({"from": "2026-12-05"}, today)[:3], ("custom", date(2026, 12, 5), date(2026, 12, 5)))
        # The future is cut off at today, with a note
        period, start, end, note = report_range({"period": "custom", "from": "2026-12-20", "to": "2027-01-10"}, today)
        self.assertEqual((start, end), (date(2026, 12, 20), today))
        self.assertIn("future", note)
        # More than a year keeps the latest 12 months
        period, start, end, note = report_range({"period": "custom", "from": "2020-01-01", "to": "2026-12-25"}, today)
        self.assertEqual((end - start).days + 1, 366)
        self.assertIn("one year", note)
        # Unreadable dates fall back to today
        period, start, end, note = report_range({"period": "custom", "from": "not-a-date"}, today)
        self.assertEqual((period, start, end), ("today", today, today))
        self.assertTrue(note)

    def test_custom_range_counts_only_orders_inside_it(self):
        self.make_order(0)
        self.make_order(3)
        self.make_order(10)
        self.client.force_login(self.manager)
        today = timezone.localdate()
        start = (today - timedelta(days=4)).isoformat()

        response = self.client.get(reverse("reports"), {"period": "custom", "from": start, "to": today.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["order_count"], 2)
        self.assertEqual(response.context["day_count"], 5)
        self.assertEqual(len(response.context["daily"]), 5)
        self.assertEqual(response.context["daily"][0]["date"], today)
        self.assertEqual(sum(day["orders"] for day in response.context["daily"]), 2)
        self.assertContains(response, 'name="from"')
        self.assertContains(response, "Day by day")

        one_day = (today - timedelta(days=10)).isoformat()
        response = self.client.get(reverse("reports"), {"period": "custom", "from": one_day, "to": one_day})
        self.assertEqual(response.context["order_count"], 1)
        self.assertEqual(response.context["daily"], [])

    def test_old_period_links_still_work_and_compare_with_previous_period(self):
        self.make_order(0)
        self.make_order(0)
        self.make_order(1)
        self.client.force_login(self.manager)
        response = self.client.get(reverse("reports"), {"period": "today"})
        self.assertEqual(response.context["period"], "today")
        self.assertEqual(response.context["order_count"], 2)
        self.assertEqual(response.context["orders_change"], 100)
        self.assertContains(response, 'class="report-preset active"')


class RewardClaimTests(TestCase):
    """Customers claim a reward from the portal; staff are alerted and serve it at the POS."""

    def setUp(self):
        from cafe import loyalty as loyalty_service

        self.loyalty = loyalty_service
        cache.clear()
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        CafeSettings.objects.update(tax_rate=Decimal("0"))
        rules = loyalty_service.get_settings()
        rules.is_enabled = True
        rules.portal_enabled = True
        rules.stamps_enabled = True
        rules.stamp_card_size = 10
        rules.save()
        make = get_user_model().objects.create_user
        self.admin = make(username="claim-admin", password="long-safe-password")
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.Role.ADMIN)
        self.cashier = make(username="claim-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.kitchen = make(username="claim-kitchen", password="long-safe-password")
        StaffProfile.objects.create(user=self.kitchen, role=StaffProfile.Role.KITCHEN)
        category = Category.objects.create(name="Claim drinks")
        self.latte = Product.objects.create(category=category, name="Claim latte", price=Decimal("220"))
        self.cake = Product.objects.create(category=category, name="Claim cake", price=Decimal("300"))
        self.reward = Reward.objects.create(name="Free drink", stamps_required=5)
        self.reward.products.add(self.latte)
        self.customer = Customer.objects.create(name="Sita Rai", phone="9801234567")
        self.customer.set_portal_pin("4826")
        self.customer.save()
        self.loyalty.manual_adjustment(self.customer.pk, stamps=6, reason="Test stamps", staff=self.admin)

    def portal(self, name, *args):
        return reverse(name, args=[self.restaurant.slug, *args])

    def sign_in(self):
        self.client.post(self.portal("portal-login"), {"mobile": "9801234567", "pin": "4826"})

    def claim(self, product=None, note="Table 4"):
        return self.client.post(
            self.portal("portal-reward-claim"),
            {"reward_id": self.reward.pk, "product_id": (product or self.latte).pk, "note": note},
        )

    def test_customer_claims_and_staff_feed_shows_it_at_once(self):
        self.sign_in()
        page = self.client.get(self.portal("portal-rewards"))
        self.assertContains(page, "Claim now")
        response = self.claim()
        self.assertRedirects(response, self.portal("portal-rewards") + "#claims", fetch_redirect_response=False)
        claim = RewardClaim.objects.get()
        self.assertEqual((claim.status, claim.product_name, claim.note), ("pending", "Claim latte", "Table 4"))
        self.assertEqual(len(claim.code), 4)
        # Stamps are not touched until the claim is served
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.stamps_balance, 6)
        page = self.client.get(self.portal("portal-rewards"))
        self.assertContains(page, "Claim sent")
        self.assertContains(page, claim.code)

        staff = Client()
        staff.force_login(self.cashier)
        feed = staff.get(reverse("reward-claims-feed")).json()
        self.assertEqual(feed["pending"], 1)
        self.assertEqual(feed["claims"][0]["customer"], "Sita Rai")
        self.assertEqual(feed["claims"][0]["product"], "Claim latte")
        self.assertIn(f"?claim={claim.pk}", feed["claims"][0]["serve_url"])
        listing = staff.get(reverse("reward-claims"))
        self.assertContains(listing, "Serve at POS")
        # Every staff page for POS roles carries the live alert hook
        self.assertContains(staff.get(reverse("orders")), 'id="claimAlerts"')

    def test_claim_rules(self):
        self.sign_in()
        self.claim(product=self.cake)  # not part of this reward
        self.assertFalse(RewardClaim.objects.exists())
        self.claim()
        self.claim()  # a second claim for the same reward is refused
        self.assertEqual(RewardClaim.objects.count(), 1)
        # Not enough stamps
        RewardClaim.objects.all().delete()
        self.loyalty.manual_adjustment(self.customer.pk, stamps=-3, reason="Test", staff=self.admin)
        self.claim()
        self.assertFalse(RewardClaim.objects.exists())

    def test_customer_can_cancel_and_staff_can_decline(self):
        self.sign_in()
        self.claim()
        claim = RewardClaim.objects.get()
        self.client.post(self.portal("portal-reward-claim-cancel", claim.pk))
        claim.refresh_from_db()
        self.assertEqual(claim.status, "cancelled")

        self.claim()
        second = RewardClaim.objects.get(status="pending")
        staff = Client()
        staff.force_login(self.cashier)
        staff.post(reverse("reward-claim-decline", args=[second.pk]), {"reason": "Customer is not in the cafe"})
        second.refresh_from_db()
        self.assertEqual((second.status, second.decline_reason, second.handled_by), ("declined", "Customer is not in the cafe", self.cashier))
        page = self.client.get(self.portal("portal-rewards"))
        self.assertContains(page, "Customer is not in the cafe")

    def test_serving_at_pos_uses_the_reward_and_closes_the_claim(self):
        self.sign_in()
        self.claim()
        claim = RewardClaim.objects.get()
        staff = Client()
        staff.force_login(self.cashier)
        pos = staff.get(reverse("pos"), {"claim": claim.pk})
        self.assertEqual(pos.context["pos_claim"]["id"], claim.pk)
        self.assertEqual(pos.context["pos_claim"]["customer"]["name"], "Sita Rai")
        self.assertContains(pos, 'id="posClaim"')

        order = create_order_for_later_payment(
            cart=[{"product_id": self.latte.pk, "quantity": 1}, {"product_id": self.cake.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=self.customer.pk,
            stamp_reward={"reward_id": self.reward.pk, "product_id": self.latte.pk, "claim_id": claim.pk},
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, "served")
        self.assertEqual(claim.redemption.order, order)
        self.assertEqual(claim.handled_by, self.cashier)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.stamps_balance, 1)
        self.assertEqual(order.reward_discount, Decimal("220"))
        self.assertEqual(staff.get(reverse("reward-claims-feed")).json()["pending"], 0)

    def test_reward_used_at_counter_without_claim_id_still_closes_the_claim(self):
        self.sign_in()
        self.claim()
        create_order_for_later_payment(
            cart=[{"product_id": self.latte.pk, "quantity": 1}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.cashier,
            customer_id=self.customer.pk,
            stamp_reward={"reward_id": self.reward.pk, "product_id": self.latte.pk},
        )
        self.assertEqual(RewardClaim.objects.get().status, "served")

    def test_only_counter_roles_see_claims(self):
        staff = Client()
        staff.force_login(self.kitchen)
        self.assertEqual(staff.get(reverse("reward-claims-feed")).status_code, 403)
        self.assertEqual(staff.get(reverse("reward-claims")).status_code, 403)
        self.assertNotContains(staff.get(reverse("kitchen")), 'id="claimAlerts"')
        anonymous = Client()
        self.assertEqual(anonymous.get(reverse("reward-claims-feed")).status_code, 302)


class StockAssignTests(TestCase):
    """Assign stock to menu items, and purchases that also become expenses."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="assign-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="assign-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        category = Category.objects.create(name="Assign drinks")
        self.tea = Product.objects.create(category=category, name="Milk tea", price=Decimal("30"))
        self.milk = Ingredient.objects.create(name="Assign milk", unit="ml", stock=1000, unit_cost=Decimal("0.10"))
        self.leaf = Ingredient.objects.create(name="Assign tea leaf", unit="g", stock=50, unit_cost=Decimal("1"))
        self.supplier = Supplier.objects.create(name="Dairy Nepal")
        self.url = reverse("stock-assign-item", args=[self.tea.pk])
        self.client.force_login(self.manager)

    def assign(self, *rows):
        return self.client.post(
            self.url, {"ingredient": [str(row[0]) for row in rows], "quantity": [row[1] for row in rows]}
        )

    def lines(self):
        return {line.ingredient_id: line.quantity for line in Recipe.objects.filter(product=self.tea)}

    def test_assign_change_and_remove_stock(self):
        self.assertRedirects(self.assign((self.milk.pk, "100"), (self.leaf.pk, "2.5"), ("", "")), reverse("stock-assign"))
        self.assertEqual(self.lines(), {self.milk.pk: Decimal("100"), self.leaf.pk: Decimal("2.5")})
        page = self.client.get(reverse("stock-assign"))
        self.assertContains(page, "Inventory items: 2")
        self.assertContains(page, "100 ml")
        self.assertContains(page, "Can make 10")
        self.assertContains(page, "12.50")
        self.assertContains(self.client.get(self.url), 'value="2.5"')
        self.assign((self.leaf.pk, "3"))
        self.assertEqual(self.lines(), {self.leaf.pk: Decimal("3")})
        self.assertEqual(self.assign().status_code, 400)
        self.client.post(reverse("stock-assign-delete", args=[self.tea.pk]))
        self.assertEqual(self.lines(), {})
        self.assertTrue(Product.objects.filter(pk=self.tea.pk).exists())

    def test_assign_from_the_form_by_choosing_a_menu_item(self):
        add = reverse("stock-assign-add")
        self.assertContains(self.client.get(add), "Milk tea")
        data = {"product": self.tea.pk, "ingredient": [self.milk.pk], "quantity": ["100"]}
        self.assertEqual(self.client.post(add, {**data, "product": ""}).status_code, 400)
        self.assertEqual(self.client.post(add, {**data, "ingredient": [""], "quantity": [""]}).status_code, 400)
        self.assertEqual(self.lines(), {})
        self.assertRedirects(self.client.post(add, data), reverse("stock-assign"))
        self.assertEqual(self.lines(), {self.milk.pk: Decimal("100")})
        # Already assigned: not offered again, and never replaced from this form.
        self.assertNotContains(self.client.get(add), "Milk tea")
        self.assertEqual(self.client.post(add, {**data, "quantity": ["5"]}).status_code, 400)
        self.assertEqual(self.lines(), {self.milk.pk: Decimal("100")})

    def test_a_sale_takes_the_assigned_stock(self):
        self.assign((self.milk.pk, "100"), (self.leaf.pk, "2"))
        create_order_for_later_payment(
            cart=[{"product_id": self.tea.pk, "quantity": 3}],
            order_type=Order.Type.TAKEAWAY,
            discount="0",
            notes="",
            staff=self.manager,
        )
        self.milk.refresh_from_db()
        self.leaf.refresh_from_db()
        self.assertEqual((self.milk.stock, self.leaf.stock), (Decimal("700"), Decimal("44")))

    def test_bad_rows_change_nothing_and_keep_what_was_typed(self):
        self.assign((self.milk.pk, "100"))
        other = Restaurant.objects.create(name="Assign other cafe", slug="assign-other-cafe")
        with restaurant_context(other.pk):
            foreign = Ingredient.objects.create(name="Foreign sugar", stock=5)
        bad = (
            [(self.leaf.pk, "0")], [(self.leaf.pk, "-1")], [(self.leaf.pk, "NaN")], [(self.leaf.pk, "1.2345")],
            [(self.leaf.pk, "")], [("", "5")], [(foreign.pk, "1")], [("x", "1")],
            [(self.leaf.pk, "1"), (self.leaf.pk, "2")], [(self.leaf.pk, "1e99")],
        )
        for rows in bad:
            with self.subTest(rows=rows):
                self.assertEqual(self.assign(*rows).status_code, 400)
                self.assertEqual(self.lines(), {self.milk.pk: Decimal("100")})
        self.assertContains(self.assign((self.leaf.pk, "1.2345")), 'value="1.2345"', status_code=400)

    def test_only_managers_assign_stock(self):
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("stock-assign")).status_code, 403)
        self.assertEqual(self.assign((self.milk.pk, "1")).status_code, 403)
        self.assertEqual(self.client.get(reverse("stock-assign-add")).status_code, 403)
        self.assertEqual(self.client.post(reverse("stock-assign-delete", args=[self.tea.pk])).status_code, 403)
        self.assertEqual(self.lines(), {})

    def purchase(self, **extra):
        return self.client.post(
            reverse("purchase-add"),
            {"supplier_id": self.supplier.pk, "ingredient_id": self.milk.pk, "quantity": "500", "unit_cost": "0.12", **extra},
            follow=True,
        )

    def test_purchase_can_also_be_an_expense(self):
        self.purchase()
        self.assertFalse(Expense.objects.exists())
        self.assertContains(self.purchase(add_expense="on"), "60.00 added to expenses")
        expense = Expense.objects.get()
        self.assertEqual(
            (expense.amount, expense.category, expense.supplier, expense.purchase.ingredient),
            (Decimal("60.00"), "Stock purchase", self.supplier, self.milk),
        )
        self.assertContains(self.client.get(reverse("reports")), "Stock purchase")
        # Deleting the expense keeps the stock purchase.
        self.client.post(reverse("expense-delete", args=[expense.pk]))
        self.assertFalse(Expense.objects.exists())
        self.assertEqual(self.supplier.purchases.count(), 2)

    def test_expenses_filter_by_category_and_vendor(self):
        Expense.objects.create(category="Rent", description="Shop rent", amount=100)
        Expense.objects.create(category="Milk", description="Morning milk", amount=40, supplier=self.supplier)
        url = reverse("expenses")
        page = self.client.get(url, {"category": "Rent"})
        self.assertContains(page, "Shop rent")
        self.assertNotContains(page, "Morning milk")
        page = self.client.get(url, {"vendor": self.supplier.pk})
        self.assertContains(page, "Morning milk")
        self.assertNotContains(page, "Shop rent")
        self.assertEqual(self.client.get(url, {"vendor": "abc"}).status_code, 200)


class MakeStockTests(TestCase):
    """Making frozen momo takes the raw items out; selling momo takes the frozen momo."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="make-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="make-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.flour = Ingredient.objects.create(name="Make flour", unit="g", stock=10000, unit_cost=Decimal("0.10"))
        self.chicken = Ingredient.objects.create(name="Make chicken", unit="g", stock=3000, unit_cost=Decimal("0.50"))
        self.momo = Ingredient.objects.create(name="Make frozen momo", unit="pcs", stock=0)
        self.client.force_login(self.manager)

    def recipe(self, rows=None, size="100", pk=None, made=None):
        rows = rows if rows is not None else [(self.flour.pk, "1500"), (self.chicken.pk, "2000")]
        url = reverse("stock-batch-edit", args=[pk]) if pk else reverse("stock-batch-add")
        return self.client.post(
            url,
            {
                "made": self.momo.pk if made is None else made, "batch_size": size,
                "ingredient": [str(row[0]) for row in rows], "quantity": [row[1] for row in rows],
            },
        )

    def make(self, quantity):
        return self.client.post(reverse("stock-make-item", args=[self.momo.pk]), {"quantity": quantity}, follow=True)

    def stock(self):
        return tuple(
            Ingredient.objects.get(pk=item.pk).stock for item in (self.flour, self.chicken, self.momo)
        )

    def test_make_then_sell(self):
        self.assertRedirects(self.recipe(), reverse("stock-make"))
        self.assertEqual(self.stock(), (10000, 3000, 0))
        page = self.client.get(reverse("stock-make"))
        self.assertContains(page, "enough for 150 pcs")
        self.assertContains(self.make("100"), "Made 100 pcs Make frozen momo")
        self.assertEqual(self.stock(), (8500, 1000, 100))
        self.momo.refresh_from_db()
        self.assertEqual(self.momo.unit_cost, Decimal("11.50"))  # (150 + 1000) / 100
        self.assertEqual(
            sorted(StockMovement.objects.filter(kind="production").values_list("quantity", flat=True)),
            [Decimal("-2000"), Decimal("-1500"), Decimal("100")],
        )
        self.assertContains(self.client.get(reverse("inventory")), "Made in house")
        product = Product.objects.create(
            category=Category.objects.create(name="Make food"), name="Make steam momo", price=Decimal("150")
        )
        Recipe.objects.create(product=product, ingredient=self.momo, quantity=10)
        create_order_for_later_payment(
            cart=[{"product_id": product.pk, "quantity": 2}],
            order_type=Order.Type.TAKEAWAY, discount="0", notes="", staff=self.manager,
        )
        self.assertEqual(self.stock(), (8500, 1000, 80))

    def test_part_batch_and_not_enough_raw_stock(self):
        self.recipe()
        self.make("50")
        self.assertEqual(self.stock(), (9250, 2000, 50))
        self.assertContains(self.make("200"), "Not enough stock to make this: Make chicken (need 4000 g, have 2000)")
        for bad in ("", "0", "-5", "NaN", "abc", "1.2345", "1e99"):
            with self.subTest(bad=bad):
                self.assertContains(self.make(bad), "Enter how much you made")
        self.assertEqual(self.stock(), (9250, 2000, 50))
        self.assertEqual(StockMovement.objects.count(), 3)

    def test_recipe_rules_edit_and_delete(self):
        other = Restaurant.objects.create(name="Make other cafe", slug="make-other-cafe")
        with restaurant_context(other.pk):
            foreign = Ingredient.objects.create(name="Foreign flour", stock=5)
        bad = (
            {"rows": []}, {"size": "0"}, {"size": ""}, {"rows": [(self.momo.pk, "1")]}, {"made": ""},
            {"rows": [(foreign.pk, "1")]}, {"made": foreign.pk}, {"rows": [(self.flour.pk, "0")]},
        )
        for case in bad:
            with self.subTest(case=case):
                self.assertEqual(self.recipe(**case).status_code, 400)
        self.assertContains(self.make("100"), "has no batch recipe")
        self.recipe()
        self.assertEqual(self.recipe().status_code, 400)  # already has one
        self.assertContains(self.client.get(reverse("stock-batch-edit", args=[self.momo.pk])), 'value="1500"')
        self.recipe(rows=[(self.flour.pk, "1000")], size="50", pk=self.momo.pk)
        self.make("50")
        self.assertEqual(self.stock(), (9000, 3000, 50))
        self.client.post(reverse("stock-batch-delete", args=[self.momo.pk]))
        self.assertEqual(self.stock(), (9000, 3000, 50))
        self.assertContains(self.client.get(reverse("stock-make")), "No batch recipes yet")

    def test_only_managers_make_stock(self):
        self.recipe()
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("stock-make")).status_code, 403)
        self.assertEqual(self.client.get(reverse("stock-batch-add")).status_code, 403)
        self.assertEqual(self.make("10").status_code, 403)
        self.assertEqual(self.client.post(reverse("stock-batch-delete", args=[self.momo.pk])).status_code, 403)
        self.assertEqual(self.stock(), (10000, 3000, 0))


class LiveSearchTests(TestCase):
    """Every list has a search box, and lists split into pages search every record."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.admin = user_model.objects.create_user(username="search-admin", password="long-safe-password")
        StaffProfile.objects.create(user=self.admin, role=StaffProfile.Role.ADMIN)
        self.category = Category.objects.create(name="Searchable snacks")
        self.momo = Product.objects.create(category=self.category, name="Zebra steam momo", price=Decimal("150"))
        self.coke = Product.objects.create(category=self.category, name="Zebra coke", price=Decimal("60"))
        self.customer = Customer.objects.create(name="Sita Search", phone="9811100022")
        self.client.force_login(self.admin)

    def order(self, *products):
        return create_order_for_later_payment(
            cart=[{"product_id": product.pk, "quantity": 1} for product in products],
            order_type=Order.Type.TAKEAWAY, discount="0", notes="", staff=self.admin, customer_id=self.customer.pk,
        )

    def test_every_list_page_has_a_live_search_box(self):
        self.order(self.momo)
        CafeTable.objects.create(number=881, seats=2)
        pages = [
            reverse(name)
            for name in (
                "dashboard", "products", "addons", "staff", "attendance", "loyalty", "loyalty-settings", "reward-claims", "hr",
                "payroll", "categories", "orders", "kitchen", "inventory", "stock-make", "expenses", "customers", "credits",
                "reports", "cash-closing", "search",
            )
        ] + [reverse(name, args=[self.customer.pk]) for name in ("customer-record", "customer-loyalty")]
        for url in pages:
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200)
                self.assertRegex(page.content.decode(), r"data-live-search=|data-live-results=")
                self.assertContains(page, "cafe/live-search")
        for url, search in (("tables", "floorSearch"), ("stock-assign", "assignSearch"), ("pos", "productSearch")):
            self.assertContains(self.client.get(reverse(url)), f'id="{search}"')

    def test_products_search_words_in_any_order_and_by_category(self):
        def found(query):
            return [product.name for product in self.client.get(reverse("products"), {"q": query}).context["products"]]

        self.assertEqual(found("momo zebra"), ["Zebra steam momo"])
        self.assertEqual(found("searchable"), ["Zebra coke", "Zebra steam momo"])
        self.assertEqual(found("zebra zzz"), [])
        self.assertContains(self.client.get(reverse("products"), {"q": "<b>zz"}), "No product matches “&lt;b&gt;zz”")

    def test_expenses_search_keeps_the_filters_and_total(self):
        vendor = Supplier.objects.create(name="Ram Traders")
        Expense.objects.create(category="Drinks", description="Crate of cola", amount=900, supplier=vendor)
        Expense.objects.create(category="Drinks", description="Water jars", amount=100)
        page = self.client.get(reverse("expenses"), {"q": "ram cola"})
        self.assertEqual([row.amount for row in page.context["expenses"]], [Decimal("900")])
        self.assertEqual(page.context["filtered_total"], Decimal("900"))
        page = self.client.get(reverse("expenses"), {"q": "ram", "category": "Rent"})
        self.assertContains(page, "No expense matches.")

    def test_customer_orders_search_items_without_repeats(self):
        both, one = self.order(self.momo, self.coke), self.order(self.coke)

        def found(query):
            page = self.client.get(reverse("customer-record", args=[self.customer.pk]), {"q": query})
            return [order.pk for order in page.context["orders_page_list"]]

        self.assertEqual(found("zebra"), [one.pk, both.pk])
        self.assertEqual(found("momo coke"), [both.pk])
        self.assertEqual(found(one.number), [one.pk])
        self.assertEqual(found("nothing"), [])

    def test_category_shows_its_items_and_editing_one_comes_back_to_it(self):
        ProductVariant.objects.create(product=self.momo, name="Half", price=Decimal("80"))
        self.coke.is_available = False
        self.coke.save()
        page = self.client.get(reverse("categories"))
        self.assertContains(page, f'data-bs-target="#categoryItems{self.category.pk}"')
        self.assertContains(page, "2 menu items")
        self.assertContains(page, "Half NPR 80")
        self.assertContains(page, "Not on sale")
        edit = reverse("product-edit", args=[self.coke.pk]) + "?from=category"
        self.assertContains(page, f'href="{edit}"')
        back = f"{reverse('categories')}?open={self.category.pk}#category{self.category.pk}"
        self.assertContains(self.client.get(edit), back)
        response = self.client.post(
            edit,
            {
                "name": "Zebra coke big", "category": self.category.pk, "price": "75", "is_available": "on",
                "sizes-TOTAL_FORMS": "0", "sizes-INITIAL_FORMS": "0", "sizes-MIN_NUM_FORMS": "0", "sizes-MAX_NUM_FORMS": "12",
            },
        )
        self.assertRedirects(response, back)
        self.coke.refresh_from_db()
        self.assertEqual((self.coke.name, self.coke.price), ("Zebra coke big", Decimal("75")))
        self.assertContains(
            self.client.get(back), f'class="collapse category-items show" id="categoryItems{self.category.pk}"'
        )


class CategoryReportTests(TestCase):
    """Reports: every item sold, with a separate report for each category."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        CafeSettings.objects.update(tax_rate=Decimal("10"))
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="category-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="category-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        self.food = Category.objects.create(name="Hot food: momo/rice")
        self.drinks = Category.objects.create(name="Cold drinks")
        self.momo = Product.objects.create(category=self.food, name="Momo", price=Decimal("100"))
        self.half = ProductVariant.objects.create(product=self.momo, name="Half", price=Decimal("60"))
        self.full = ProductVariant.objects.create(product=self.momo, name="Full", price=Decimal("100"))
        self.coke = Product.objects.create(category=self.drinks, name="=1+1 Coke", price=Decimal("50"))
        self.client.force_login(self.manager)
        self.url = reverse("category-report")

    def sell(self, *lines, paid=True, discount="0"):
        common = {
            "cart": [
                {"product_id": product.pk, "variant_id": size.pk if size else None, "quantity": quantity}
                for product, size, quantity in lines
            ],
            "order_type": Order.Type.TAKEAWAY, "discount": discount, "notes": "", "staff": self.manager,
        }
        if not paid:
            return create_order_for_later_payment(**common)
        return create_paid_order(**common, payment_method=Payment.Method.CARD, amount_received="0")

    def sell_usual(self):
        self.sell((self.momo, self.half, 2), (self.coke, None, 1), discount="20")
        self.sell((self.momo, self.full, 1), (self.momo, self.half, 1))
        self.sell((self.coke, None, 9), paid=False)
        cancelled = self.sell((self.coke, None, 5), paid=False)
        change_order_status(cancelled, Order.Status.CANCELLED)
        old = self.sell((self.coke, None, 7))
        Order.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=1))

    def test_items_are_grouped_by_category_and_match_revenue(self):
        self.sell_usual()
        page = self.client.get(self.url)
        food, drinks = page.context["categories"]
        self.assertEqual((food["name"], food["units"], food["total"]), ("Hot food: momo/rice", 4, Decimal("280")))
        self.assertEqual(
            [(row["size"], row["units"], row["total"]) for row in food["rows"]],
            [("Half", 3, Decimal("180")), ("Full", 1, Decimal("100"))],
        )
        self.assertEqual((drinks["units"], drinks["total"]), (1, Decimal("50")))
        bill = page.context["bill"]
        self.assertEqual((bill["items"], bill["discount"], bill["tax"]), (Decimal("330"), Decimal("20"), Decimal("31")))
        self.assertEqual(bill["revenue"], self.client.get(reverse("reports")).context["revenue"])
        self.assertContains(page, "1 unpaid order not included")
        yesterday = self.client.get(self.url, {"period": "yesterday"})
        self.assertEqual([group["units"] for group in yesterday.context["categories"]], [7])

    def test_one_category_on_its_own(self):
        self.sell_usual()
        page = self.client.get(self.url, {"category": self.drinks.pk})
        self.assertContains(page, "Cold drinks sales")
        self.assertContains(page, "=1+1 Coke")
        self.assertNotContains(page, "<strong>Momo</strong>")
        for bad in ("abc", "999999", ""):
            self.assertIsNone(self.client.get(self.url, {"category": bad}).context["chosen"])
        self.assertContains(self.client.get(self.url, {"period": "custom", "from": "2020-01-01", "to": "2020-01-01"}), "Nothing sold")

    def test_excel_has_a_sheet_for_each_category(self):
        from io import BytesIO

        from openpyxl import load_workbook

        self.sell_usual()
        excel = reverse("category-report-excel")
        book = load_workbook(BytesIO(self.client.get(excel).content))
        self.assertEqual(book.sheetnames, ["All categories", "Hot food  momo rice", "Cold drinks"])
        food = [[cell.value for cell in row][:4] for row in book["Hot food  momo rice"].iter_rows(min_row=5)]
        self.assertEqual(food, [["Momo", "Half", 3, 180], ["Momo", "Full", 1, 100], ["Total", None, 4, 280]])
        self.assertEqual((book["Cold drinks"]["A5"].value, book["Cold drinks"]["A5"].data_type), ("=1+1 Coke", "s"))
        one = self.client.get(excel, {"category": self.drinks.pk})
        self.assertIn("sales-cold-drinks-", one["Content-Disposition"])
        self.assertEqual(load_workbook(BytesIO(one.content)).sheetnames, ["Cold drinks"])
        empty = self.client.get(excel, {"period": "custom", "from": "2020-01-01", "to": "2020-01-01"})
        self.assertEqual(load_workbook(BytesIO(empty.content)).sheetnames, ["All categories"])

    def test_only_managers_and_only_this_cafe(self):
        from .category_report import category_sales

        self.sell_usual()
        other = Restaurant.objects.create(name="Category other cafe", slug="category-other-cafe")
        with restaurant_context(other.pk):
            self.assertEqual(category_sales(timezone.localdate() - timedelta(days=5), timezone.localdate()), [])
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(reverse("category-report-excel")).status_code, 403)
        self.assertEqual(self.client.get(reverse("category-report-pdf")).status_code, 403)

    def test_pdf_has_a_page_for_each_category(self):
        def pages(content):
            self.assertTrue(content.startswith(b"%PDF"))
            return content.count(b"/Type /Page\n")

        self.sell_usual()
        pdf = reverse("category-report-pdf")
        whole = self.client.get(pdf)
        self.assertEqual(whole["Content-Type"], "application/pdf")
        self.assertEqual(pages(whole.content), 3)  # summary, food, drinks
        one = self.client.get(pdf, {"category": self.drinks.pk})
        self.assertEqual(pages(one.content), 1)
        self.assertIn(".pdf", one["Content-Disposition"])
        self.assertIn("sales-cold-drinks-", one["Content-Disposition"])
        for number in range(60):
            product = Product.objects.create(category=self.drinks, name=f"चिसो पेय {number} " + "long name " * 8, price=Decimal("5"))
            self.sell((product, None, 1))
        self.assertGreater(pages(self.client.get(pdf, {"category": self.drinks.pk}).content), 2)
        empty = self.client.get(pdf, {"period": "custom", "from": "2020-01-01", "to": "2020-01-01"})
        self.assertEqual(pages(empty.content), 1)


class MainCategoryTests(TestCase):
    """POS: Food, Drinks and other main categories above the categories."""

    def setUp(self):
        self.restaurant = Restaurant.objects.filter(is_active=True).order_by("pk").first()
        scope = restaurant_context(self.restaurant.pk)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        RestaurantSubscription.objects.get_or_create(
            restaurant=self.restaurant, defaults={"trial_ends_at": timezone.now() + timedelta(days=14)}
        )
        user_model = get_user_model()
        self.manager = user_model.objects.create_user(username="main-manager", password="long-safe-password")
        StaffProfile.objects.create(user=self.manager, role=StaffProfile.Role.MANAGER)
        self.cashier = user_model.objects.create_user(username="main-cashier", password="long-safe-password")
        StaffProfile.objects.create(user=self.cashier, role=StaffProfile.Role.CASHIER)
        Category.objects.update(is_active=False)
        self.momo = Category.objects.create(name="Chicken Momo")
        self.cold = Category.objects.create(name="Cold drinks")
        self.hookah = Category.objects.create(name="Hookah")
        for category in (self.momo, self.cold, self.hookah):
            Product.objects.create(category=category, name=f"{category.name} item", price=Decimal("100"))
        self.client.force_login(self.manager)
        self.url = reverse("main-categories")

    def save(self, **values):
        return self.client.post(self.url, {f"main_{getattr(self, key).pk}": value for key, value in values.items()})

    def test_pos_is_unchanged_until_main_categories_are_set(self):
        page = self.client.get(reverse("pos"))
        self.assertEqual(page.context["main_categories"], [])
        self.assertNotContains(page, 'class="main-cats"')

    def test_setup_page_suggests_then_saves(self):
        page = self.client.get(self.url)
        choices = {category.name: category.choice for category in page.context["categories"]}
        self.assertEqual(
            (choices["Chicken Momo"], choices["Cold drinks"], choices["Hookah"]), ("Food", "Drinks", "")
        )
        self.momo.refresh_from_db()
        self.assertEqual(self.momo.main_category, "")  # only a suggestion until it is saved
        self.assertRedirects(self.save(momo=" food ", cold="Drinks", hookah="other"), reverse("categories"))
        pos = self.client.get(reverse("pos"))
        self.assertEqual(pos.context["main_categories"], ["Food", "Drinks", "Other"])
        self.assertContains(pos, f'data-category="{self.momo.pk}" data-main="Food"', count=2)  # its button and its item
        self.assertContains(pos, f'data-category="{self.hookah.pk}" data-main="Other"', count=2)

    def test_own_names_keep_one_spelling(self):
        self.save(momo="Food", cold="Smoke Zone", hookah="smoke  zone")
        self.assertEqual(self.client.get(reverse("pos")).context["main_categories"], ["Food", "Smoke Zone"])
        self.client.post(
            reverse("category-edit", args=[self.cold.pk]),
            {"name": "Cold drinks", "main_category": "FOOD", "description": "", "is_active": "on"},
        )
        self.cold.refresh_from_db()
        self.assertEqual(self.cold.main_category, "Food")
        self.save(momo="x" * 41)
        self.momo.refresh_from_db()
        self.assertEqual(self.momo.main_category, "Food")

    def test_unclear_names_are_not_guessed(self):
        from .main_category import suggest

        self.assertEqual([suggest(name) for name in ("Tea & snacks", "Veg", "Momos", "Hot Coffee")], ["", "", "Food", "Drinks"])

    def test_only_managers_and_only_this_cafe(self):
        other = Restaurant.objects.create(name="Main other cafe", slug="main-other-cafe")
        with restaurant_context(other.pk):
            foreign = Category.objects.create(name="Foreign")
        self.client.post(self.url, {f"main_{foreign.pk}": "Food"})
        with restaurant_context(other.pk):
            foreign.refresh_from_db()
            self.assertEqual(foreign.main_category, "")
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.save(momo="Food").status_code, 403)
