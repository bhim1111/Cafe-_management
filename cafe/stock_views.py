"""Assign stock: choose which ingredients one menu item uses, all on one page.

Saved as Recipe lines, so every sale takes the assigned stock automatically.
"""

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import TemplateView

from .models import Ingredient, Product, ProductVariant, Recipe
from .views import ManagerRequiredMixin

MAX_LINES = 40
MAX_QUANTITY = Decimal("9999999.999")


def _with_stock(products):
    return products.select_related("category").prefetch_related(
        Prefetch("recipe", queryset=Recipe.objects.select_related("ingredient").order_by("ingredient__name"))
    )


def stock_summary(product):
    """Add ``stock_lines``, ``stock_cost`` and ``can_make`` (None without stock) to a product."""
    lines = list(product.recipe.all())
    product.stock_lines = lines
    product.stock_cost = sum((line.quantity * line.ingredient.unit_cost for line in lines), Decimal("0"))
    product.can_make = min((int(line.ingredient.stock // line.quantity) for line in lines), default=None)
    return product


def parse_lines(ingredient_ids, quantities, allowed):
    """[(ingredient, quantity)] from the form rows. Fully empty rows are skipped."""
    if len(ingredient_ids) != len(quantities) or len(ingredient_ids) > MAX_LINES:
        raise ValidationError(f"Assign up to {MAX_LINES} ingredients to one item.")
    lines = {}
    for raw_id, raw_quantity in zip(ingredient_ids, quantities):
        raw_id, raw_quantity = raw_id.strip(), raw_quantity.strip()
        if not raw_id and not raw_quantity:
            continue
        ingredient = allowed.get(raw_id)
        if ingredient is None:
            raise ValidationError("Choose an ingredient on every row, or remove the row.")
        if ingredient.pk in lines:
            raise ValidationError(f"{ingredient.name} is on the list twice. Keep one row.")
        try:
            quantity = Decimal(raw_quantity)
            valid = quantity.is_finite() and 0 < quantity <= MAX_QUANTITY and quantity == quantity.quantize(Decimal("0.001"))
        except InvalidOperation:
            valid = False
        if not valid:
            raise ValidationError(f"Enter how much {ingredient.name} one item uses (more than 0, up to 3 decimals).")
        lines[ingredient.pk] = (ingredient, quantity)
    return list(lines.values())


class StockAssignListView(ManagerRequiredMixin, TemplateView):
    """The "Assigned stock" tab: every menu item that uses stock."""

    template_name = "cafe/stock_assign_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        products = Product.objects.filter(recipe__isnull=False).distinct().order_by("name", "pk")
        context["products"] = [stock_summary(product) for product in _with_stock(products)]
        return context


class StockAssignView(ManagerRequiredMixin, View):
    """Assign stock to a menu item (no pk: choose the item first), or change what it uses."""

    template_name = "cafe/stock_assign.html"

    def ingredients(self, product):
        """Active ingredients, plus archived ones this item already uses."""
        wanted = Q(is_active=True)
        if product:
            wanted |= Q(recipes__product=product)
        return list(Ingredient.objects.filter(wanted).distinct())

    def unassigned(self):
        return Product.objects.filter(
            is_available=True, category__is_active=True, recipe__isnull=True
        ).select_related("category")

    def page(self, request, product, rows, status=200, chosen=""):
        return render(
            request,
            self.template_name,
            {
                "product": product,
                "products": [] if product else self.unassigned(),
                "chosen": chosen,
                "rows": rows,
                "ingredients": self.ingredients(product),
                "sizes": ProductVariant.objects.filter(product=product, is_available=True) if product else [],
                "max_lines": MAX_LINES,
            },
            status=status,
        )

    def get(self, request, pk=None):
        product = get_object_or_404(_with_stock(Product.objects.all()), pk=pk) if pk else None
        rows = [
            {"ingredient_id": str(line.ingredient_id), "quantity": format(line.quantity.normalize(), "f")}
            for line in (product.recipe.all() if product else [])
        ]
        return self.page(request, product, rows or [{"ingredient_id": "", "quantity": ""}])

    def post(self, request, pk=None):
        editing = get_object_or_404(_with_stock(Product.objects.all()), pk=pk) if pk else None
        ids, quantities = request.POST.getlist("ingredient"), request.POST.getlist("quantity")
        chosen = request.POST.get("product", "")
        try:
            product = editing
            if product is None:
                product = {str(item.pk): item for item in self.unassigned()}.get(chosen)
                if product is None:
                    raise ValidationError("Choose a menu item that has no stock assigned yet.")
            lines = parse_lines(ids, quantities, {str(item.pk): item for item in self.ingredients(editing)})
            if not lines:
                raise ValidationError("Choose at least one inventory item and its quantity.")
            with transaction.atomic():
                # One save at a time per item, so two managers cannot mix their lists.
                Product.objects.select_for_update().get(pk=product.pk)
                if editing is None and Recipe.objects.filter(product=product).exists():
                    raise ValidationError(f"Stock was just assigned to {product.name}. Edit it from the list.")
                Recipe.objects.filter(product=product).exclude(
                    ingredient_id__in=[ingredient.pk for ingredient, _ in lines]
                ).delete()
                for ingredient, quantity in lines:
                    Recipe.objects.update_or_create(
                        product=product, ingredient=ingredient, defaults={"quantity": quantity}
                    )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            rows = [{"ingredient_id": a, "quantity": b} for a, b in zip(ids, quantities)][:MAX_LINES]
            return self.page(request, editing, rows or [{"ingredient_id": "", "quantity": ""}], 400, chosen)
        messages.success(request, f"Stock assigned to {product.name}. Each sale now takes it from your stock.")
        return redirect("stock-assign")


class StockAssignDeleteView(ManagerRequiredMixin, View):
    """Stop a menu item using stock. The item, the ingredients and past sales all stay."""

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        Recipe.objects.filter(product=product).delete()
        messages.success(request, f"{product.name} no longer uses stock.")
        return redirect("stock-assign")
