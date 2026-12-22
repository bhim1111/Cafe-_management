from django.contrib import admin

from .models import (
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
