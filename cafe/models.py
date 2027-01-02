from decimal import ROUND_HALF_UP, Decimal
import re
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


_MOBILE_NON_DIGITS = re.compile(r"[\s\-().]")


def normalize_mobile(value):
    """Return a Nepali mobile number as 10 digits (98XXXXXXXX), or "" if it is not one."""
    raw = _MOBILE_NON_DIGITS.sub("", str(value or ""))
    if raw.startswith("+977"):
        raw = raw[4:]
    elif raw.startswith("00977"):
        raw = raw[5:]
    elif raw.startswith("977") and len(raw) == 13:
        raw = raw[3:]
    if len(raw) == 10 and raw.isdigit() and raw.startswith("9"):
        return raw
    return ""


class ImmutableLedgerMixin:
    """Ledger rows are written once. Corrections are new rows, never edits or deletes."""

    def save(self, *args, **kwargs):
        if self.pk is not None and not kwargs.pop("allow_update", False):
            from django.core.exceptions import ValidationError

            raise ValidationError("Ledger entries cannot be changed. Post a reversing entry instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError

        raise ValidationError("Ledger entries cannot be deleted. Post a reversing entry instead.")


class Restaurant(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TenantManager(models.Manager):
    def get_queryset(self):
        queryset = super().get_queryset()
        from .tenant_context import get_current_restaurant_id, restaurant_context_is_unset

        restaurant_id = get_current_restaurant_id()
        if restaurant_context_is_unset() or restaurant_id is None:
            return queryset.none()
        return queryset.filter(restaurant_id=restaurant_id)


class TenantOwnedModel(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE)
    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True
        default_manager_name = "objects"
        base_manager_name = "all_objects"

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError

        from .tenant_context import get_current_restaurant_id, restaurant_context_is_unset

        current_id = get_current_restaurant_id()
        if current_id is None or restaurant_context_is_unset():
            raise ValidationError("A restaurant must be selected before saving this record.")
        if self.restaurant_id is None:
            self.restaurant_id = current_id
        elif self.restaurant_id != current_id:
            raise ValidationError("This record belongs to a different restaurant.")

        for field in self._meta.concrete_fields:
            related_model = getattr(field, "related_model", None)
            if (
                field.is_relation
                and field.many_to_one
                and related_model
                and issubclass(related_model, TenantOwnedModel)
                and getattr(self, field.attname)
            ):
                if not related_model.objects.filter(
                    pk=getattr(self, field.attname),
                    restaurant_id=self.restaurant_id,
                ).exists():
                    raise ValidationError(f"The selected {field.verbose_name} belongs to a different restaurant.")

        super().save(*args, **kwargs)


class RestaurantSubscription(TenantOwnedModel):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        CANCELLED = "cancelled", "Cancelled"

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.TRIAL)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_ends_at = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["restaurant"], name="unique_restaurant_subscription")
        ]

    @property
    def is_suspended(self):
        return self.suspended_at is not None

    @property
    def has_access(self):
        """A cafe works until the platform owner switches it off. There is no payment or trial limit."""
        return self.suspended_at is None


class SubscriptionPayment(TenantOwnedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"
        VOID = "void", "Voided"

    class Method(models.TextChoices):
        ESEWA_ONLINE = "esewa", "eSewa (online checkout)"
        BANK = "bank", "Bank transfer"
        KHALTI = "khalti", "Khalti"
        ESEWA_MANUAL = "esewa_manual", "eSewa (sent manually)"
        CASH = "cash", "Cash"
        OTHER = "other", "Other"

    subscription = models.ForeignKey(
        RestaurantSubscription,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    transaction_uuid = models.CharField(max_length=32, unique=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=8, default="NPR")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    gateway_reference = models.CharField(max_length=80, blank=True)
    method = models.CharField(max_length=16, choices=Method.choices, default=Method.ESEWA_ONLINE)
    months = models.PositiveSmallIntegerField(default=1)
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_manual(self):
        return self.method != self.Method.ESEWA_ONLINE


class SubscriptionEvent(models.Model):
    """Platform-owner audit log of subscription changes (not tenant-scoped: only owners read it)."""

    class Kind(models.TextChoices):
        ACTIVATED = "activated", "Set up by owner"
        PAYMENT = "payment", "Payment recorded"
        PAYMENT_VOID = "payment_void", "Payment voided"
        TRIAL_EXTENDED = "trial_extended", "Trial extended"
        END_DATE_SET = "end_date_set", "Access end date changed"
        SUSPENDED = "suspended", "Deactivated"
        REACTIVATED = "reactivated", "Activated"

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="subscription_events")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    note = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class StaffProfile(TenantOwnedModel):
    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        MANAGER = "manager", "Manager"
        CASHIER = "cashier", "Cashier"
        WAITER = "waiter", "Waiter"
        KITCHEN = "kitchen", "Kitchen staff"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.CASHIER)

    def __str__(self):
        return f"{self.user.get_username()} ({self.get_role_display()})"


class StaffAttendance(TenantOwnedModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="attendance_records",
    )
    clock_in = models.DateTimeField(default=timezone.now)
    clock_out = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-clock_in"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "user"],
                condition=models.Q(clock_out__isnull=True),
                name="unique_open_attendance_per_staff",
            )
        ]

    @property
    def worked_duration(self):
        return (self.clock_out or timezone.now()) - self.clock_in

    @property
    def worked_duration_display(self):
        minutes = int(self.worked_duration.total_seconds() // 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes:02d}m"

    def __str__(self):
        return f"{self.user.get_username()} · {self.clock_in:%Y-%m-%d}"


class CafeSettings(TenantOwnedModel):
    name = models.CharField(max_length=120, default="Hearth & Bean")
    logo = models.ImageField(upload_to="cafe/", blank=True)
    phone = models.CharField(max_length=32, blank=True)
    address = models.CharField(max_length=255, blank=True)
    currency = models.CharField(max_length=8, default="NPR")
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    receipt_footer = models.CharField(max_length=180, default="Thank you for visiting!")
    pan_number = models.CharField(
        "PAN / VAT number", max_length=20, blank=True, help_text="Printed at the top of every bill. Leave blank to hide."
    )

    class PaperWidth(models.IntegerChoices):
        MM80 = 80, "80 mm (standard thermal roll)"
        MM58 = 58, "58 mm (small thermal roll)"

    receipt_paper_width = models.PositiveSmallIntegerField(
        "Receipt printer paper", choices=PaperWidth.choices, default=PaperWidth.MM80
    )
    auto_print_kot = models.BooleanField(
        "Print the KOT automatically when an order is sent to the kitchen",
        default=False,
        help_text="Opens the print window for the kitchen order ticket as soon as the POS saves an order.",
    )
    auto_print_receipt = models.BooleanField(
        "Print the bill automatically after payment",
        default=False,
        help_text="Opens the print window for the thermal printer as soon as a payment is recorded.",
    )
    accept_cash = models.BooleanField(default=True)
    accept_card = models.BooleanField(default=True)
    accept_digital = models.BooleanField(default=True)
    accept_credit = models.BooleanField(default=True)
    payment_qr = models.ImageField(
        "Payment QR code",
        upload_to="cafe/",
        blank=True,
        help_text="Your Fonepay, eSewa, Khalti or bank QR. It pops up for the customer to scan when staff choose Digital / QR.",
    )

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return self.name

    @classmethod
    def current(cls):
        from .tenant_context import get_current_restaurant_id, restaurant_context_is_unset

        restaurant_id = get_current_restaurant_id()
        if restaurant_id is None or restaurant_context_is_unset():
            return cls(name="Bmestro POS")
        return cls.objects.filter(restaurant_id=restaurant_id).first() or cls(
            name="Hearth & Bean",
            restaurant_id=restaurant_id,
        )


class Category(TenantOwnedModel):
    name = models.CharField(max_length=80)
    # Food, Drinks... The POS shows these first. Blank is shown as Other.
    main_category = models.CharField(max_length=40, blank=True, default="")
    description = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "name"], name="unique_restaurant_category")
        ]

    def __str__(self):
        return self.name


class Product(TenantOwnedModel):
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    stock_quantity = models.PositiveIntegerField(null=True, blank=True)
    image = models.ImageField(upload_to="products/", blank=True)
    is_available = models.BooleanField(default=True)
    show_on_qr_menu = models.BooleanField(
        "Show on the QR menu",
        default=True,
        help_text="Untick to keep this item off the table QR menu. Staff can still sell it in the POS.",
    )
    earns_stamp = models.BooleanField(
        default=False,
        help_text="Each one bought adds a stamp to the customer's loyalty stamp card.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["category__name", "name"]

    def __str__(self):
        return self.name

    @property
    def is_in_stock(self):
        return self.stock_quantity is None or self.stock_quantity > 0

    def active_variants(self):
        """Sizes on sale, in menu order. Uses prefetched data when available."""
        cache = getattr(self, "_prefetched_objects_cache", {})
        variants = cache["variants"] if "variants" in cache else self.variants.all()
        return [variant for variant in variants if variant.is_available]

    @property
    def has_variants(self):
        return bool(self.active_variants())

    @property
    def price_range(self):
        """(lowest, highest) price across sizes, or the single menu price."""
        prices = [variant.price for variant in self.active_variants()]
        if not prices:
            return self.price, self.price
        return min(prices), max(prices)


class ProductVariant(TenantOwnedModel):
    """A size or measure of a product (Medium / Large pizza, 60 ml / 180 ml whisky).

    Exactly one size is chosen per order line; its price replaces the product
    price, and recipe stock use is multiplied by ``stock_multiplier``.
    """

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="variants")
    name = models.CharField(max_length=60)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    stock_multiplier = models.DecimalField(
        "Stock use",
        max_digits=8,
        decimal_places=3,
        default=Decimal("1"),
        validators=[MinValueValidator(Decimal("0.001"))],
        help_text="How many times the product's recipe this size uses. 180 ml with a 60 ml recipe = 3.",
    )
    is_default = models.BooleanField(default=False)
    is_available = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "price", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["product", "name"], name="unique_product_variant_name")
        ]

    def __str__(self):
        return f"{self.product.name} ({self.name})"


class ProductAddon(TenantOwnedModel):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="addons")
    name = models.CharField(max_length=80)
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    is_available = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["product", "name"], name="unique_product_addon")
        ]

    def __str__(self):
        return f"{self.name} · {self.price}"


class CafeTable(TenantOwnedModel):
    number = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=100, blank=True)
    qr_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    seats = models.PositiveSmallIntegerField(default=2, validators=[MinValueValidator(1)])
    area = models.CharField(max_length=60, blank=True)
    is_active = models.BooleanField(default=True)
    is_reserved = models.BooleanField(default=False)

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "number"], name="unique_restaurant_table")
        ]

    def __str__(self):
        return self.display_name

    @property
    def display_name(self):
        return self.name.strip() or f"Table {self.number}"

    @property
    def size_label(self):
        return "Small" if self.seats <= 4 else "Medium" if self.seats <= 6 else "Large"

    @property
    def chairs(self):
        """Where to draw the chairs on the floor plan: one at each end, the rest along the two long sides."""
        ends = min(self.seats, 2)
        sides = min(self.seats - ends, 10)  # a bigger table would not fit its card
        return {"left": range(1), "right": range(ends - 1), "top": range((sides + 1) // 2), "bottom": range(sides // 2)}

    @property
    def active_order(self):
        if hasattr(self, "active_orders"):
            return self.active_orders[0] if self.active_orders else None
        return self.orders.filter(status__in=Order.OPEN_STATUSES).first()


class Customer(TenantOwnedModel):
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=32, blank=True, db_index=True)
    email = models.EmailField(blank=True)
    allows_credit = models.BooleanField(default=False)
    credit_limit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    credit_balance = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
    )
    loyalty_points = models.BigIntegerField(default=0)
    # Loyalty account: cached balances kept in step with PointsTransaction and
    # StampTransaction by cafe.loyalty, which is the only code that changes them.
    mobile = models.CharField(
        max_length=10,
        null=True,
        blank=True,
        editable=False,
        help_text="Normalised Nepali mobile number used for sign-in and search.",
    )
    lifetime_points_earned = models.BigIntegerField(default=0)
    stamps_balance = models.IntegerField(default=0)
    lifetime_stamps_earned = models.IntegerField(default=0)
    portal_joined_at = models.DateTimeField(null=True, blank=True)
    last_portal_login_at = models.DateTimeField(null=True, blank=True)
    portal_pin = models.CharField(
        max_length=128,
        blank=True,
        editable=False,
        help_text="Hashed 4-digit PIN for the customer portal (never stored in plain text).",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "mobile"],
                condition=models.Q(mobile__isnull=False),
                name="unique_customer_mobile_per_restaurant",
                violation_error_message="A customer with this mobile number already exists.",
            )
        ]

    def save(self, *args, **kwargs):
        self.mobile = normalize_mobile(self.phone) or None
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "phone" in update_fields and "mobile" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "mobile"]
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

    @property
    def membership_tier(self):
        points = self.lifetime_points_earned
        if points >= 5000:
            return "Gold"
        if points >= 1000:
            return "Silver"
        return "Member"

    @property
    def available_credit(self):
        return max(Decimal("0"), self.credit_limit - self.credit_balance)

    @property
    def available_loyalty_points(self):
        return max(0, self.loyalty_points)

    @property
    def available_stamps(self):
        return max(0, self.stamps_balance)

    @property
    def has_portal_pin(self):
        return bool(self.portal_pin)

    def set_portal_pin(self, raw_pin):
        """Hash and store a PIN (call pin_problem() first). Does not save."""
        from django.contrib.auth.hashers import make_password

        self.portal_pin = make_password(raw_pin)

    def check_portal_pin(self, raw_pin):
        from django.contrib.auth.hashers import check_password

        if not self.portal_pin or not raw_pin:
            return False
        return check_password(raw_pin, self.portal_pin)


WEAK_PINS = {"1234", "4321", "0123", "3210", "1212", "2580", "6969", "1004", "2000"}


def pin_problem(raw_pin):
    """Return a user-facing message if the PIN is not acceptable, else ''."""
    pin = str(raw_pin or "").strip()
    if len(pin) != 4 or not pin.isdigit():
        return "The PIN must be exactly 4 digits."
    if len(set(pin)) == 1 or pin in WEAK_PINS:
        return "That PIN is too easy to guess. Choose another 4 digits."
    return ""


class CreditTransaction(TenantOwnedModel):
    class Kind(models.TextChoices):
        CHARGE = "charge", "Credit sale"
        PAYMENT = "payment", "Credit repayment"
        ADJUSTMENT = "adjustment", "Adjustment"
        CANCELLATION = "cancellation", "Credit reversal"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="credit_transactions")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    balance_after = models.DecimalField(max_digits=10, decimal_places=2)
    order = models.ForeignKey(
        "Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="credit_transactions",
    )
    method = models.CharField(max_length=12, blank=True)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.customer.name} · {self.get_kind_display()} · {self.amount}"


class Order(TenantOwnedModel):
    class Type(models.TextChoices):
        DINE_IN = "dine_in", "Dine in"
        TAKEAWAY = "takeaway", "Takeaway"
        DELIVERY = "delivery", "Delivery"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    OPEN_STATUSES = (Status.PENDING, Status.PREPARING, Status.READY)
    number = models.CharField(max_length=20, blank=True)
    order_type = models.CharField(max_length=12, choices=Type.choices, default=Type.TAKEAWAY)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    table = models.ForeignKey(CafeTable, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    kot_print_count = models.PositiveSmallIntegerField(default=0, editable=False)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    loyalty_discount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    loyalty_points_redeemed = models.PositiveBigIntegerField(default=0)
    loyalty_points_earned = models.PositiveBigIntegerField(default=0)
    reward_discount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Value of a free item claimed with loyalty stamps (included in discount).",
    )
    stamps_earned = models.PositiveIntegerField(default=0)
    tax = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    total = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "number"], name="unique_restaurant_order_number")
        ]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = f"CB{timezone.now():%y%m%d%H%M%S%f}"[-20:]
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number

    @property
    def manual_discount(self):
        """Discount given by staff, excluding points and stamp rewards."""
        return max(self.discount - self.loyalty_discount - self.reward_discount, Decimal("0"))

    DISCOUNT_PERCENTS = (5, 10, 20, 30, 40)

    def percent_discount(self, percent):
        """A percentage of the items on the bill, after points and stamp rewards, before tax."""
        base = self.subtotal - self.loyalty_discount - self.reward_discount
        return (base * percent / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def discount_choices(self):
        """Quick percentage buttons for the payment box, marking the one in use."""
        given = self.manual_discount
        return [
            {"percent": percent, "active": bool(given) and given == self.percent_discount(percent)}
            for percent in self.DISCOUNT_PERCENTS
        ]

    @property
    def has_amount_discount(self):
        """Staff typed an amount instead of tapping one of the percentages."""
        return bool(self.manual_discount) and not any(choice["active"] for choice in self.discount_choices)

    @property
    def short_number(self):
        """Last six characters of the order number: easy to read aloud and still searchable."""
        return self.number[-6:]

    @property
    def display_name(self):
        """How staff recognise the order: its table, else its customer, else its service type."""
        if self.table_id:
            return self.table.display_name
        if self.customer_id:
            return self.customer.name
        return self.get_order_type_display()

    @property
    def payment_state(self):
        """One of cancelled, unpaid, credit, part_credit or paid, for badges and filters."""
        if self.status == self.Status.CANCELLED:
            return "cancelled"
        payment = getattr(self, "payment", None)
        if payment is None or not payment.is_settled:
            return "unpaid"
        if payment.credit_due and payment.credit_due >= payment.amount:
            return "credit"
        if payment.credit_due:
            return "part_credit"
        return "paid"

    @property
    def payment_state_label(self):
        return {
            "cancelled": "Cancelled",
            "unpaid": "Unpaid",
            "credit": "On credit",
            "part_credit": "Part credit",
            "paid": "Paid",
        }[self.payment_state]


class OrderItem(TenantOwnedModel):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="order_items")
    product_name = models.CharField(max_length=120)
    variant = models.ForeignKey(
        ProductVariant, on_delete=models.SET_NULL, null=True, blank=True, related_name="order_items"
    )
    variant_name = models.CharField(max_length=60, blank=True)
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1)])
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    line_total = models.DecimalField(max_digits=10, decimal_places=2)
    stock_deducted = models.BooleanField(default=False)
    served = models.BooleanField(default=False)
    served_at = models.DateTimeField(null=True, blank=True)
    round = models.PositiveSmallIntegerField(
        default=1, help_text="1 for the first order; 2, 3… for items the table added later."
    )

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.quantity} × {self.display_name}"

    @property
    def display_name(self):
        """Name as shown on bills, KOTs and screens: "Pizza (Medium)"."""
        return f"{self.product_name} ({self.variant_name})" if self.variant_name else self.product_name


class OrderItemAddon(TenantOwnedModel):
    order_item = models.ForeignKey(OrderItem, on_delete=models.CASCADE, related_name="addons")
    addon_name = models.CharField(max_length=80)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.addon_name} · {self.unit_price}"


class Payment(TenantOwnedModel):
    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        CARD = "card", "Card"
        DIGITAL = "digital", "Digital wallet"
        CREDIT = "credit", "Customer credit"
        SPLIT = "split", "Split bill"

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="payment")
    method = models.CharField(max_length=12, choices=Method.choices, blank=True, default="")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    credit_due = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    amount_received = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    change = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    is_settled = models.BooleanField(default=True)
    paid_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        method = self.get_method_display() or "Unpaid"
        return f"{self.order.number} · {method}"


class PaymentPart(TenantOwnedModel):
    """One share of a split bill: who paid how much, and how (cash, card, digital or credit)."""

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="parts")
    method = models.CharField(max_length=12, choices=Payment.Method.choices)
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.payment.order.number} · {self.get_method_display()} {self.amount}"


class DailyCashClosing(TenantOwnedModel):
    business_date = models.DateField(db_index=True)
    opening_cash = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    cash_sales = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    cash_credit_repayments = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    cash_paid_out = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    expected_cash = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    actual_cash = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    variance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    note = models.CharField(max_length=255, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cash_closings",
    )
    closed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-business_date"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "business_date"], name="unique_restaurant_cash_closing_date")
        ]

    def __str__(self):
        return f"Cash closing · {self.business_date}"


class Ingredient(TenantOwnedModel):
    name = models.CharField(max_length=120)
    unit = models.CharField(max_length=24, default="g")
    stock = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    reorder_level = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    unit_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    is_active = models.BooleanField(default=True)
    # Only for stock the cafe makes itself: how much one batch recipe gives.
    batch_size = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "name"], name="unique_restaurant_ingredient")
        ]

    @property
    def is_low_stock(self):
        return self.stock <= self.reorder_level

    @property
    def is_out_of_stock(self):
        return self.stock <= 0

    @property
    def stock_status(self):
        if self.is_out_of_stock:
            return "out_of_stock"
        if self.is_low_stock:
            return "low_stock"
        return "in_stock"

    def __str__(self):
        return f"{self.name} ({self.stock} {self.unit})"


class BatchIngredient(TenantOwnedModel):
    """One raw item in the batch recipe of an item the cafe makes (flour in frozen momo)."""

    made = models.ForeignKey(Ingredient, on_delete=models.CASCADE, related_name="batch_lines")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="used_in_batches")
    quantity = models.DecimalField(max_digits=10, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))])

    class Meta:
        verbose_name = "batch recipe line"
        constraints = [
            models.UniqueConstraint(fields=["made", "ingredient"], name="unique_batch_ingredient")
        ]

    def __str__(self):
        return f"{self.made.name}: {self.quantity} {self.ingredient.unit} {self.ingredient.name}"


class OrderIngredient(TenantOwnedModel):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="ingredient_usages")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="order_usages")
    quantity = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "ingredient"], name="unique_order_ingredient_usage")
        ]


class Recipe(TenantOwnedModel):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="recipe")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="recipes")
    quantity = models.DecimalField(max_digits=10, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))])

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "ingredient"], name="unique_product_ingredient")
        ]

    def __str__(self):
        return f"{self.product}: {self.quantity} {self.ingredient.unit} {self.ingredient}"


class StockMovement(TenantOwnedModel):
    class Kind(models.TextChoices):
        PURCHASE = "purchase", "Purchase"
        SALE = "sale", "Sale"
        ADJUSTMENT = "adjustment", "Adjustment"
        PRODUCTION = "production", "Made in house"

    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="movements")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    quantity = models.DecimalField(max_digits=12, decimal_places=3)
    note = models.CharField(max_length=255, blank=True)
    order = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Supplier(TenantOwnedModel):
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=32, blank=True)
    email = models.EmailField(blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Purchase(TenantOwnedModel):
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchases")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="purchases")
    quantity = models.DecimalField(max_digits=12, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))])
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0"))])
    confirmed_at = models.DateTimeField(null=True, blank=True)
    expense = models.OneToOneField(
        "Expense", on_delete=models.SET_NULL, null=True, blank=True, related_name="purchase"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Expense(TenantOwnedModel):
    STOCK_CATEGORY = "Stock purchase"

    category = models.CharField(max_length=80)
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    spent_at = models.DateField(default=timezone.localdate, db_index=True)
    supplier = models.ForeignKey(
        Supplier,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
        verbose_name="Vendor",
        help_text="Optional. Who you paid.",
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-spent_at", "-id"]

    def __str__(self):
        return f"{self.category}: {self.amount}"


class Employee(TenantOwnedModel):
    """An HR record for anyone the cafe pays, with or without a staff login."""

    class PayType(models.TextChoices):
        MONTHLY = "monthly", "Monthly salary"
        DAILY = "daily", "Daily wage"
        HOURLY = "hourly", "Hourly wage"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="employee_records",
        verbose_name="staff login",
        help_text="Link a staff login so daily and hourly pay can be worked out from attendance.",
    )
    full_name = models.CharField(max_length=120)
    position = models.CharField(max_length=80, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.CharField(max_length=255, blank=True)
    joined_on = models.DateField(default=timezone.localdate)
    pay_type = models.CharField(max_length=10, choices=PayType.choices, default=PayType.MONTHLY)
    pay_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Monthly salary, or the wage per day or per hour.",
    )
    bank_account = models.CharField(max_length=120, blank=True, help_text="Optional: bank name and account number.")
    is_active = models.BooleanField(default=True, verbose_name="currently employed")
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_active", "full_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "user"],
                condition=models.Q(user__isnull=False),
                name="unique_employee_per_staff_login",
            )
        ]

    @property
    def pay_rate_label(self):
        return {
            self.PayType.MONTHLY: "per month",
            self.PayType.DAILY: "per day",
            self.PayType.HOURLY: "per hour",
        }[self.pay_type]

    def __str__(self):
        return self.full_name


class Payslip(TenantOwnedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PARTIAL = "partial", "Part paid"
        PAID = "paid", "Paid"

    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        BANK = "bank", "Bank transfer"
        DIGITAL = "digital", "Digital wallet"

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="payslips")
    period_start = models.DateField(help_text="First day of the pay month.")
    pay_type = models.CharField(max_length=10, choices=Employee.PayType.choices)
    pay_rate = models.DecimalField(max_digits=10, decimal_places=2)
    days_worked = models.PositiveIntegerField(default=0)
    hours_worked = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal("0"))
    base_pay = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    allowances = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Bonus, overtime, tips or other additions.",
    )
    deductions = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Salary advance, unpaid leave, SSF/tax or other deductions.",
    )
    net_pay = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    amount_paid = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Total of the payments made against this payslip so far.",
    )
    note = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.DRAFT)
    payment_method = models.CharField(max_length=10, choices=Method.choices, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payslips_paid",
    )
    expense = models.OneToOneField(
        "Expense",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payslip",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-period_start", "employee__full_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "employee", "period_start"],
                name="unique_payslip_per_employee_month",
            )
        ]

    @property
    def is_paid(self):
        return self.status == self.Status.PAID

    @property
    def is_partly_paid(self):
        return self.status == self.Status.PARTIAL

    @property
    def has_payments(self):
        return self.amount_paid > 0

    @property
    def balance(self):
        """Salary still owed on this payslip."""
        return max(self.net_pay - self.amount_paid, Decimal("0"))

    @property
    def gross_pay(self):
        return self.base_pay + self.allowances

    def __str__(self):
        return f"{self.employee} · {self.period_start:%B %Y}"


class PayslipPayment(TenantOwnedModel):
    """One salary payment against a payslip. A payslip can be paid in several parts."""

    payslip = models.ForeignKey(Payslip, on_delete=models.CASCADE, related_name="payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    method = models.CharField(max_length=10, choices=Payslip.Method.choices)
    paid_at = models.DateTimeField(default=timezone.now)
    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="salary_payments",
    )
    note = models.CharField(max_length=120, blank=True)
    expense = models.OneToOneField(
        "Expense",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="salary_payment",
    )

    class Meta:
        ordering = ["-paid_at", "-id"]
        verbose_name = "salary payment"

    def __str__(self):
        return f"{self.payslip} · {self.amount}"


class LoyaltySettings(TenantOwnedModel):
    """Per-cafe loyalty rules. Administrators change these on the Loyalty settings page."""

    is_enabled = models.BooleanField(default=True, verbose_name="Loyalty programme enabled")
    portal_enabled = models.BooleanField(default=True, verbose_name="Customer portal enabled")
    earn_spend_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("100"),
        validators=[MinValueValidator(Decimal("0.01"))],
        verbose_name="Spend needed to earn points",
        help_text="Customers earn points for every full amount of this size they pay.",
    )
    earn_points = models.PositiveIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(100000)],
        verbose_name="Points earned per spend amount",
    )
    redeem_points = models.PositiveIntegerField(
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(1000000)],
        verbose_name="Points for one redemption unit",
    )
    redeem_value = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("50"),
        validators=[MinValueValidator(Decimal("0.01"))],
        verbose_name="Discount value of one redemption unit",
    )
    min_redeem_points = models.PositiveIntegerField(
        default=100,
        verbose_name="Minimum points per redemption",
    )
    stamps_enabled = models.BooleanField(default=True, verbose_name="Digital stamp card enabled")
    stamp_card_size = models.PositiveSmallIntegerField(
        default=10,
        validators=[MinValueValidator(1), MaxValueValidator(50)],
        verbose_name="Stamps shown on one card",
        help_text="Usually the stamps needed for the main reward, e.g. 10.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name_plural = "loyalty settings"
        constraints = [models.UniqueConstraint(fields=["restaurant"], name="unique_loyalty_settings_per_restaurant")]

    def __str__(self):
        return "Loyalty settings"


class Reward(TenantOwnedModel):
    """A stamp-card reward, e.g. 10 stamps = one free coffee from the chosen products."""

    name = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True)
    stamps_required = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(100)])
    products = models.ManyToManyField(
        Product,
        related_name="rewards",
        help_text="The customer can choose one of these as the free item.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["stamps_required", "name"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "name"], name="unique_reward_name")]

    def __str__(self):
        return f"{self.name} ({self.stamps_required} stamps)"


class RewardRedemption(TenantOwnedModel):
    class Status(models.TextChoices):
        REDEEMED = "redeemed", "Redeemed"
        REVERSED = "reversed", "Reversed"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="reward_redemptions")
    reward = models.ForeignKey(Reward, on_delete=models.PROTECT, related_name="redemptions")
    order = models.ForeignKey("Order", on_delete=models.SET_NULL, null=True, blank=True, related_name="reward_redemptions")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True)
    product_name = models.CharField(max_length=120)
    value = models.DecimalField(max_digits=10, decimal_places=2)
    stamps_used = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REDEEMED)
    reversed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(order__isnull=False),
                name="one_reward_redemption_per_order",
            )
        ]

    def __str__(self):
        return f"{self.customer} · {self.reward.name}"



class RewardClaim(TenantOwnedModel):
    """A customer asked from the portal to use a stamp reward.

    Staff are alerted at once. Serving it at the POS records the normal
    RewardRedemption (stamps come off then); staff can also decline it.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for staff"
        SERVED = "served", "Served"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Cancelled"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="reward_claims")
    reward = models.ForeignKey(Reward, on_delete=models.CASCADE, related_name="claims")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    product_name = models.CharField(max_length=120)
    note = models.CharField(max_length=80, blank=True)
    code = models.CharField(max_length=6)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    redemption = models.ForeignKey(RewardRedemption, on_delete=models.SET_NULL, null=True, blank=True, related_name="claims")
    decline_reason = models.CharField(max_length=160, blank=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    handled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.customer} · {self.reward.name} ({self.get_status_display()})"

    @property
    def is_open(self):
        return self.status == self.Status.PENDING

class Refund(TenantOwnedModel):
    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        CARD = "card", "Card"
        DIGITAL = "digital", "Digital wallet"

    order = models.ForeignKey("Order", on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    method = models.CharField(max_length=10, choices=Method.choices)
    reason = models.CharField(max_length=255)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Refund {self.amount} · {self.order}"


class RefundItem(TenantOwnedModel):
    refund = models.ForeignKey(Refund, on_delete=models.CASCADE, related_name="items")
    order_item = models.ForeignKey("OrderItem", on_delete=models.PROTECT, related_name="refund_items")
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1)])
    amount = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.quantity} × {self.order_item.product_name}"


class PointsTransaction(ImmutableLedgerMixin, TenantOwnedModel):
    class Kind(models.TextChoices):
        OPENING = "opening", "Opening balance"
        EARN = "earn", "Earned"
        REDEEM = "redeem", "Redeemed"
        EARN_REVERSAL = "earn_reversal", "Earned points reversed"
        REDEEM_REVERSAL = "redeem_reversal", "Redeemed points returned"
        ADJUSTMENT = "adjustment", "Manual adjustment"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="points_transactions")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    points = models.BigIntegerField()
    balance_after = models.BigIntegerField()
    order = models.ForeignKey("Order", on_delete=models.SET_NULL, null=True, blank=True, related_name="points_transactions")
    refund = models.ForeignKey(Refund, on_delete=models.SET_NULL, null=True, blank=True, related_name="points_transactions")
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["restaurant", "customer", "-created_at"], name="points_txn_customer_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "kind"],
                condition=models.Q(
                    order__isnull=False,
                    refund__isnull=True,
                    kind__in=["earn", "redeem", "earn_reversal", "redeem_reversal"],
                ),
                name="one_points_entry_per_order_kind",
            ),
            models.UniqueConstraint(
                fields=["refund", "kind"],
                condition=models.Q(refund__isnull=False),
                name="one_points_entry_per_refund_kind",
            ),
        ]

    def __str__(self):
        return f"{self.customer} · {self.get_kind_display()} · {self.points}"


class StampTransaction(ImmutableLedgerMixin, TenantOwnedModel):
    class Kind(models.TextChoices):
        EARN = "earn", "Stamps earned"
        REDEEM = "redeem", "Reward claimed"
        EARN_REVERSAL = "earn_reversal", "Stamps reversed"
        REDEEM_REVERSAL = "redeem_reversal", "Reward stamps returned"
        ADJUSTMENT = "adjustment", "Manual adjustment"

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="stamp_transactions")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    stamps = models.IntegerField()
    balance_after = models.IntegerField()
    order = models.ForeignKey("Order", on_delete=models.SET_NULL, null=True, blank=True, related_name="stamp_transactions")
    refund = models.ForeignKey(Refund, on_delete=models.SET_NULL, null=True, blank=True, related_name="stamp_transactions")
    redemption = models.ForeignKey(
        RewardRedemption, on_delete=models.SET_NULL, null=True, blank=True, related_name="stamp_transactions"
    )
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["restaurant", "customer", "-created_at"], name="stamp_txn_customer_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "kind"],
                condition=models.Q(order__isnull=False, refund__isnull=True, kind__in=["earn", "redeem", "earn_reversal", "redeem_reversal"]),
                name="one_stamp_entry_per_order_kind",
            ),
            models.UniqueConstraint(
                fields=["refund", "kind"],
                condition=models.Q(refund__isnull=False),
                name="one_stamp_entry_per_refund_kind",
            ),
        ]

    def __str__(self):
        return f"{self.customer} · {self.get_kind_display()} · {self.stamps}"


class OTPVerification(TenantOwnedModel):
    """A one-time SMS code for customer portal sign-in or registration. Only a hash is stored."""

    class Purpose(models.TextChoices):
        LOGIN = "login", "Sign in"
        REGISTER = "register", "Register"

    mobile = models.CharField(max_length=10)
    purpose = models.CharField(max_length=10, choices=Purpose.choices)
    name = models.CharField(max_length=120, blank=True, help_text="Name entered when registering.")
    code_hash = models.CharField(max_length=128)
    salt = models.CharField(max_length=32)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    requested_ip_hash = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["restaurant", "mobile", "purpose", "-created_at"], name="otp_lookup_idx")]

    def __str__(self):
        return f"OTP {self.get_purpose_display()} · {self.mobile[-4:]}"
