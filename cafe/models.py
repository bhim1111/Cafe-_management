from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class StaffProfile(models.Model):
    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        MANAGER = "manager", "Manager"
        CASHIER = "cashier", "Cashier"
        KITCHEN = "kitchen", "Kitchen staff"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.CASHIER)

    def __str__(self):
        return f"{self.user.get_username()} ({self.get_role_display()})"


class CafeSettings(models.Model):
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
    accept_cash = models.BooleanField(default=True)
    accept_card = models.BooleanField(default=True)
    accept_digital = models.BooleanField(default=True)
    accept_credit = models.BooleanField(default=True)

    def __str__(self):
        return self.name

    @classmethod
    def current(cls):
        return cls.objects.first() or cls(name="Hearth & Bean")


class Category(models.Model):
    name = models.CharField(max_length=80, unique=True)
    description = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Product(models.Model):
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    image = models.ImageField(upload_to="products/", blank=True)
    is_available = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["category__name", "name"]

    def __str__(self):
        return self.name


class ProductAddon(models.Model):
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


class CafeTable(models.Model):
    number = models.PositiveSmallIntegerField(unique=True)
    seats = models.PositiveSmallIntegerField(default=2, validators=[MinValueValidator(1)])
    is_active = models.BooleanField(default=True)
    is_reserved = models.BooleanField(default=False)

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return f"Table {self.number}"

    @property
    def active_order(self):
        if hasattr(self, "active_orders"):
            return self.active_orders[0] if self.active_orders else None
        return self.orders.filter(status__in=Order.OPEN_STATUSES).first()


class Customer(models.Model):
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
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def available_credit(self):
        return max(Decimal("0"), self.credit_limit - self.credit_balance)


class CreditTransaction(models.Model):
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


class Order(models.Model):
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
    number = models.CharField(max_length=20, unique=True, blank=True)
    order_type = models.CharField(max_length=12, choices=Type.choices, default=Type.TAKEAWAY)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    table = models.ForeignKey(CafeTable, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    tax = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    total = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.number:
            self.number = f"CB{timezone.now():%y%m%d%H%M%S%f}"[-20:]
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="order_items")
    product_name = models.CharField(max_length=120)
    quantity = models.PositiveSmallIntegerField(validators=[MinValueValidator(1)])
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    line_total = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.quantity} × {self.product_name}"


class OrderItemAddon(models.Model):
    order_item = models.ForeignKey(OrderItem, on_delete=models.CASCADE, related_name="addons")
    addon_name = models.CharField(max_length=80)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.addon_name} · {self.unit_price}"


class Payment(models.Model):
    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        CARD = "card", "Card"
        DIGITAL = "digital", "Digital wallet"
        CREDIT = "credit", "Customer credit"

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


class DailyCashClosing(models.Model):
    business_date = models.DateField(unique=True, db_index=True)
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

    def __str__(self):
        return f"Cash closing · {self.business_date}"


class Ingredient(models.Model):
    name = models.CharField(max_length=120, unique=True)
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

    class Meta:
        ordering = ["name"]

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


class OrderIngredient(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="ingredient_usages")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="order_usages")
    quantity = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "ingredient"], name="unique_order_ingredient_usage")
        ]


class Recipe(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="recipe")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="recipes")
    quantity = models.DecimalField(max_digits=10, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))])

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["product", "ingredient"], name="unique_product_ingredient")
        ]

    def __str__(self):
        return f"{self.product}: {self.quantity} {self.ingredient.unit} {self.ingredient}"


class StockMovement(models.Model):
    class Kind(models.TextChoices):
        PURCHASE = "purchase", "Purchase"
        SALE = "sale", "Sale"
        ADJUSTMENT = "adjustment", "Adjustment"

    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="movements")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    quantity = models.DecimalField(max_digits=12, decimal_places=3)
    note = models.CharField(max_length=255, blank=True)
    order = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Supplier(models.Model):
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=32, blank=True)
    email = models.EmailField(blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Purchase(models.Model):
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchases")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="purchases")
    quantity = models.DecimalField(max_digits=12, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))])
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0"))])
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Expense(models.Model):
    category = models.CharField(max_length=80)
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    spent_at = models.DateField(default=timezone.localdate, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-spent_at", "-id"]

    def __str__(self):
        return f"{self.category}: {self.amount}"
