"""Global search for staff: orders, customers, menu, stock, people and pages.

Results are limited to what the signed-in role may open, and every query runs
inside the current cafe (tenant-scoped managers).
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views import View

from .models import CafeTable, Customer, Employee, Ingredient, Order, Product, Supplier, normalize_mobile

PER_GROUP = 6
MIN_LENGTH = 2

MANAGERS = {"admin", "manager"}
TRANSACTION_STAFF = {"admin", "manager", "cashier", "waiter"}

# (label, url name, roles allowed, extra words that should find it)
PAGES = [
    ("Overview", "dashboard", MANAGERS, "dashboard home sales today"),
    ("Point of sale", "pos", TRANSACTION_STAFF, "pos new order sell cart"),
    ("Orders & Billing", "orders", TRANSACTION_STAFF, "bills payment invoice receipt"),
    ("Tables", "tables", TRANSACTION_STAFF, "floor qr seats reservation"),
    ("Kitchen display", "kitchen", {"admin", "manager", "kitchen"}, "kot tickets cook"),
    ("Staff attendance", "attendance", {"admin", "manager", "cashier", "waiter", "kitchen"}, "clock in out shift"),
    ("Cash closing", "cash-closing", {"admin", "manager", "cashier"}, "drawer day end close"),
    ("Products", "products", MANAGERS, "menu items price"),
    ("Categories", "categories", MANAGERS, "menu groups"),
    ("Main categories", "main-categories", MANAGERS, "food drinks pos menu groups"),
    ("Product options", "addons", MANAGERS, "addons extras modifiers"),
    ("Inventory", "inventory", MANAGERS, "stock ingredients suppliers purchase recipe"),
    ("Assign stock", "stock-assign", MANAGERS, "inventory recipe ingredients menu item link"),
    ("Make stock", "stock-make", MANAGERS, "inventory batch production prepare frozen momo"),
    ("Expenses", "expenses", MANAGERS, "spending costs"),
    ("HR · Employees", "hr", MANAGERS, "staff people hr"),
    ("Payroll", "payroll", MANAGERS, "salary payslip wages"),
    ("Customers", "customers", MANAGERS, "guests clients"),
    ("Credit accounts", "credits", MANAGERS, "due udharo khata"),
    ("Sales by category", "category-report", MANAGERS, "report items sold food drinks excel pdf"),
    ("Reports", "reports", MANAGERS, "analytics profit sales report"),
    ("Settings", "settings", MANAGERS, "cafe settings tax printer receipt pan"),
    ("Loyalty", "loyalty", {"admin"}, "points stamps rewards"),
    ("Staff & roles", "staff", {"admin"}, "users invite permissions"),
]


def _role(user):
    if user.is_superuser:
        return "admin"
    return getattr(getattr(user, "staffprofile", None), "role", None)


def search(user, query):
    """Return a list of result groups: {"title", "icon", "items": [{"label", "meta", "url"}]}."""
    role = _role(user)
    query = (query or "").strip()[:80]
    if not role or len(query) < MIN_LENGTH:
        return []
    groups = []
    q_lower = query.lower()

    pages = [
        {"label": label, "meta": "Go to page", "url": reverse(name)}
        for label, name, roles, words in PAGES
        if role in roles and (q_lower in label.lower() or q_lower in words)
    ][:PER_GROUP]
    if pages:
        groups.append({"title": "Pages", "icon": "fa-compass", "items": pages})

    mobile = normalize_mobile(query)
    digits = "".join(ch for ch in query if ch.isdigit())

    if role in TRANSACTION_STAFF:
        order_filter = (
            Q(number__icontains=query)
            | Q(customer__name__icontains=query)
            | Q(customer__phone__icontains=query)
            | Q(table__name__icontains=query)
            | Q(notes__icontains=query)
        )
        if mobile:
            order_filter |= Q(customer__mobile=mobile)
        orders = (
            Order.objects.filter(order_filter)
            .select_related("customer", "table", "payment")
            .order_by("-created_at")[:PER_GROUP]
        )
        items = []
        for order in orders:
            who = order.table.display_name if order.table else order.get_order_type_display()
            if order.customer:
                who += f" · {order.customer.name}"
            paid = "Paid" if getattr(getattr(order, "payment", None), "is_settled", False) else "Unpaid"
            items.append(
                {
                    "label": f"#{order.number}",
                    "meta": f"{who} · {order.get_status_display()} · {paid} · {order.total:,.2f}",
                    "url": reverse("order-detail", args=[order.pk]),
                }
            )
        if items:
            groups.append({"title": "Orders", "icon": "fa-receipt", "items": items})

        tables = CafeTable.objects.filter(is_active=True).filter(
            Q(name__icontains=query) | (Q(number=int(digits)) if digits and len(digits) < 6 else Q(pk__in=[]))
        )[:PER_GROUP]
        if tables:
            groups.append(
                {
                    "title": "Tables",
                    "icon": "fa-chair",
                    "items": [
                        {"label": table.display_name, "meta": f"{table.seats} seats · start an order", "url": f"{reverse('pos')}?table={table.pk}"}
                        for table in tables
                    ],
                }
            )

    if role in MANAGERS:
        customer_filter = Q(name__icontains=query) | Q(phone__icontains=query) | Q(email__icontains=query)
        if mobile:
            customer_filter |= Q(mobile=mobile)
        elif digits and len(digits) >= 4:
            customer_filter |= Q(mobile__icontains=digits)
        customers = Customer.objects.filter(customer_filter).order_by("name")[:PER_GROUP]
        if customers:
            groups.append(
                {
                    "title": "Customers",
                    "icon": "fa-users",
                    "items": [
                        {
                            "label": customer.name,
                            "meta": " · ".join(
                                part
                                for part in [customer.mobile or customer.phone, f"{customer.loyalty_points} points"]
                                if part
                            ),
                            "url": reverse("customer-record", args=[customer.pk]),
                        }
                        for customer in customers
                    ],
                }
            )

        products = (
            Product.objects.filter(Q(name__icontains=query) | Q(category__name__icontains=query))
            .select_related("category")
            .order_by("-is_available", "name")[:PER_GROUP]
        )
        if products:
            groups.append(
                {
                    "title": "Menu items",
                    "icon": "fa-mug-hot",
                    "items": [
                        {
                            "label": product.name,
                            "meta": f"{product.category.name} · {product.price:,.2f}"
                            + ("" if product.is_available else " · archived"),
                            "url": reverse("product-edit", args=[product.pk]),
                        }
                        for product in products
                    ],
                }
            )

        stock = list(Ingredient.objects.filter(name__icontains=query)[:PER_GROUP])
        suppliers = list(Supplier.objects.filter(Q(name__icontains=query) | Q(phone__icontains=query))[:PER_GROUP])
        stock_items = [
            {"label": item.name, "meta": f"Stock {item.stock} {item.unit}", "url": reverse("ingredient-edit", args=[item.pk])}
            for item in stock
        ] + [
            {"label": supplier.name, "meta": f"Supplier {supplier.phone}".strip(), "url": reverse("supplier-edit", args=[supplier.pk])}
            for supplier in suppliers
        ]
        if stock_items:
            groups.append({"title": "Inventory", "icon": "fa-boxes-stacked", "items": stock_items[:PER_GROUP]})

        employees = Employee.objects.filter(
            Q(full_name__icontains=query) | Q(phone__icontains=query) | Q(position__icontains=query)
        )[:PER_GROUP]
        if employees:
            groups.append(
                {
                    "title": "Employees",
                    "icon": "fa-id-card",
                    "items": [
                        {"label": employee.full_name, "meta": employee.position or "Employee", "url": reverse("employee-edit", args=[employee.pk])}
                        for employee in employees
                    ],
                }
            )
    return groups


class GlobalSearchView(LoginRequiredMixin, View):
    def get(self, request):
        if not _role(request.user):
            raise PermissionDenied
        query = request.GET.get("q", "").strip()[:80]
        groups = search(request.user, query)
        if request.GET.get("format") == "json":
            return JsonResponse({"query": query, "groups": groups})
        return render(
            request,
            "cafe/search.html",
            {
                "query": query,
                "groups": groups,
                "too_short": 0 < len(query) < MIN_LENGTH,
                "result_count": sum(len(group["items"]) for group in groups),
            },
        )
