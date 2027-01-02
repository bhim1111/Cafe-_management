"""Make stock: turn raw stock into prepared stock (flour + chicken -> frozen momo).

A batch recipe says what one batch uses and how many it gives. Making stock takes
the raw items out, adds the prepared item and works out its cost, all together.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import TemplateView

from .models import BatchIngredient, Ingredient, StockMovement
from .stock_views import MAX_LINES, MAX_QUANTITY, parse_lines
from .views import ManagerRequiredMixin

STEP = Decimal("0.001")
MAX_STOCK = Decimal("999999999.999")
MAX_COST = Decimal("99999999.99")


def parse_amount(raw, message):
    try:
        amount = Decimal((raw or "").strip())
        if amount.is_finite() and 0 < amount <= MAX_QUANTITY and amount == amount.quantize(STEP):
            return amount
    except InvalidOperation:
        pass
    raise ValidationError(message)


def _prepared():
    return (
        Ingredient.objects.filter(batch_size__isnull=False, batch_lines__isnull=False)
        .distinct()
        .prefetch_related(
            Prefetch(
                "batch_lines", queryset=BatchIngredient.objects.select_related("ingredient").order_by("ingredient__name")
            )
        )
    )


@transaction.atomic
def make_stock(pk, quantity, staff):
    """Make ``quantity`` of a prepared item. Returns (item, [(raw item, amount used)])."""
    lines = list(BatchIngredient.objects.filter(made_id=pk))
    # Lock everything in one fixed order, so two people making stock cannot block each other.
    stock = {
        item.pk: item
        for item in Ingredient.objects.filter(pk__in=[pk, *(line.ingredient_id for line in lines)])
        .select_for_update()
        .order_by("pk")
    }
    made = stock.get(pk)
    if made is None or not made.is_active or not made.batch_size or not lines:
        raise ValidationError("This item has no batch recipe. Add one first.")
    used, short = [], []
    for line in lines:
        item = stock[line.ingredient_id]
        amount = (line.quantity * quantity / made.batch_size).quantize(STEP, rounding=ROUND_HALF_UP)
        if amount > item.stock:
            short.append(f"{item.name} (need {amount.normalize():f} {item.unit}, have {item.stock.normalize():f})")
        used.append((item, amount))
    if short:
        raise ValidationError(f"Not enough stock to make this: {', '.join(short)}.")
    if made.stock + quantity > MAX_STOCK:
        raise ValidationError("That is more stock than the system can hold.")
    note = f"Made {quantity.normalize():f} {made.unit} {made.name}"[:255]
    cost = Decimal("0")
    for item, amount in used:
        cost += amount * item.unit_cost
        if not amount:
            continue
        item.stock -= amount
        item.save(update_fields=["stock"])
        StockMovement.objects.create(
            ingredient=item, kind=StockMovement.Kind.PRODUCTION, quantity=-amount, note=note, created_by=staff
        )
    made.stock += quantity
    if cost:
        made.unit_cost = min((cost / quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), MAX_COST)
    made.save(update_fields=["stock", "unit_cost"])
    StockMovement.objects.create(
        ingredient=made, kind=StockMovement.Kind.PRODUCTION, quantity=quantity, note=note, created_by=staff
    )
    return made, used


class BatchListView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/stock_make.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        items = list(_prepared())
        for item in items:
            item.lines = list(item.batch_lines.all())
            item.can_make = min(line.ingredient.stock * item.batch_size / line.quantity for line in item.lines)
            # Whole pieces read better; part amounts matter only for very small stock.
            item.can_make = int(item.can_make)
        context["items"] = items
        return context


class BatchMakeView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        try:
            quantity = parse_amount(request.POST.get("quantity"), "Enter how much you made (more than 0).")
            made, used = make_stock(pk, quantity, request.user)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            taken = ", ".join(f"{item.name} −{amount.normalize():f} {item.unit}" for item, amount in used)
            messages.success(
                request,
                f"Made {quantity.normalize():f} {made.unit} {made.name}. "
                f"Now {made.stock.normalize():f} in stock. Used: {taken}.",
            )
        return redirect("stock-make")


class BatchRecipeView(ManagerRequiredMixin, View):
    template_name = "cafe/stock_batch.html"

    def raw_items(self, made):
        wanted = Q(is_active=True)
        if made:
            wanted |= Q(used_in_batches__made=made)
        items = Ingredient.objects.filter(wanted).distinct()
        return list(items.exclude(pk=made.pk) if made else items)

    def page(self, request, made, rows, size, chosen="", status=200):
        return render(
            request,
            self.template_name,
            {
                "made": made,
                "choices": [] if made else Ingredient.objects.filter(is_active=True, batch_lines__isnull=True),
                "chosen": chosen,
                "size": size,
                "rows": rows or [{"ingredient_id": "", "quantity": ""}],
                "ingredients": self.raw_items(made),
                "max_lines": MAX_LINES,
            },
            status=status,
        )

    def get(self, request, pk=None):
        made = get_object_or_404(_prepared(), pk=pk) if pk else None
        rows = [
            {"ingredient_id": str(line.ingredient_id), "quantity": format(line.quantity.normalize(), "f")}
            for line in (made.batch_lines.all() if made else [])
        ]
        return self.page(request, made, rows, format(made.batch_size.normalize(), "f") if made else "")

    def post(self, request, pk=None):
        editing = get_object_or_404(_prepared(), pk=pk) if pk else None
        ids, quantities = request.POST.getlist("ingredient"), request.POST.getlist("quantity")
        chosen, raw_size = request.POST.get("made", ""), request.POST.get("batch_size", "")
        try:
            made = editing
            if made is None:
                options = Ingredient.objects.filter(is_active=True, batch_lines__isnull=True)
                made = {str(item.pk): item for item in options}.get(chosen)
                if made is None:
                    raise ValidationError("Choose the item you make. It must not have a batch recipe yet.")
            size = parse_amount(raw_size, f"Enter how many {made.unit} one batch makes (more than 0).")
            lines = parse_lines(ids, quantities, {str(item.pk): item for item in self.raw_items(editing)})
            if not lines:
                raise ValidationError("Choose at least one item that goes into the batch.")
            if any(ingredient.pk == made.pk for ingredient, _ in lines):
                raise ValidationError(f"{made.name} cannot be made from itself.")
            with transaction.atomic():
                locked = Ingredient.objects.select_for_update().get(pk=made.pk)
                current = BatchIngredient.objects.filter(made=locked)
                if editing is None and current.exists():
                    raise ValidationError(f"{made.name} was just given a batch recipe. Edit it from the list.")
                locked.batch_size = size
                locked.save(update_fields=["batch_size"])
                current.exclude(ingredient_id__in=[ingredient.pk for ingredient, _ in lines]).delete()
                for ingredient, quantity in lines:
                    BatchIngredient.objects.update_or_create(
                        made=locked, ingredient=ingredient, defaults={"quantity": quantity}
                    )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            rows = [{"ingredient_id": a, "quantity": b} for a, b in zip(ids, quantities)][:MAX_LINES]
            return self.page(request, editing, rows, raw_size, chosen, 400)
        messages.success(request, f"Batch recipe for {made.name} saved. Stock changes only when you press Make.")
        return redirect("stock-make")


class BatchRecipeDeleteView(ManagerRequiredMixin, View):
    """Remove the recipe only. Stock amounts and history stay."""

    def post(self, request, pk):
        made = get_object_or_404(Ingredient, pk=pk)
        with transaction.atomic():
            BatchIngredient.objects.filter(made=made).delete()
            made.batch_size = None
            made.save(update_fields=["batch_size"])
        messages.success(request, f"Batch recipe for {made.name} removed. Its stock has not changed.")
        return redirect("stock-make")
