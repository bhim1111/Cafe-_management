from django.contrib import admin

from .models import (
    SubscriptionEvent,
    LoyaltySettings,
    OTPVerification,
    PointsTransaction,
    Refund,
    Reward,
    RewardRedemption,
    StampTransaction,
    CafeSettings,
    CreditTransaction,
    CafeTable,
    Category,
    Customer,
    Employee,
    Expense,
    Ingredient,
    Order,
    OrderIngredient,
    OrderItem,
    Payment,
    Payslip,
    Product,
    ProductAddon,
    Purchase,
    Recipe,
    Restaurant,
    StaffProfile,
    StockMovement,
    Supplier,
)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ("product_name", "unit_price", "line_total")


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("number", "order_type", "status", "total", "created_at")
    list_filter = ("status", "order_type", "created_at")
    search_fields = ("number", "customer__name")
    inlines = [OrderItemInline]


@admin.register(Ingredient)
class IngredientAdmin(admin.ModelAdmin):
    list_display = ("name", "stock", "unit", "reorder_level", "is_active")
    list_filter = ("is_active",)


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")


admin.site.register(
    [
        CafeSettings,
        CreditTransaction,
        CafeTable,
        Category,
        Customer,
        Employee,
        Expense,
        Payment,
        Payslip,
        Product,
        ProductAddon,
        Purchase,
        Recipe,
        StaffProfile,
        StockMovement,
        Supplier,
    ]
)


class ReadOnlyLedgerAdmin(admin.ModelAdmin):
    """Loyalty ledgers are append-only: viewable in admin, never edited or deleted there."""

    list_display = ("created_at", "customer", "kind", "order", "balance_after", "note")
    list_filter = ("kind",)
    search_fields = ("customer__name", "customer__mobile", "order__number", "note")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PointsTransaction)
class PointsTransactionAdmin(ReadOnlyLedgerAdmin):
    list_display = ("created_at", "customer", "kind", "points", "balance_after", "order", "note")


@admin.register(StampTransaction)
class StampTransactionAdmin(ReadOnlyLedgerAdmin):
    list_display = ("created_at", "customer", "kind", "stamps", "balance_after", "order", "note")


@admin.register(OTPVerification)
class OTPVerificationAdmin(admin.ModelAdmin):
    list_display = ("created_at", "purpose", "attempts", "expires_at", "consumed_at")
    exclude = ("code_hash", "salt")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


admin.site.register([LoyaltySettings, Reward, RewardRedemption, Refund])


@admin.register(SubscriptionEvent)
class SubscriptionEventAdmin(admin.ModelAdmin):
    """Read-only history of owner-console changes to cafe subscriptions."""

    list_display = ("created_at", "restaurant", "kind", "note", "created_by")
    list_filter = ("kind",)
    search_fields = ("restaurant__name", "note")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
