"""Keep sizes of one item in one product: "Brown Bread" with Small and Big,
not "Brown Bread (Small)" and "Brown Bread (Big)".

Used by the menu import and by the Combine sizes page, which merges products
that were already added separately.
"""

import re

from django.db import transaction
from django.db.models import Count

from .models import Product, ProductVariant

SIZE_MAX_LENGTH = ProductVariant._meta.get_field("name").max_length
_NAME_WITH_SIZE = re.compile(r"^(?P<base>.*\S)\s*\((?P<size>[^()]+)\)$")


def split_name(name):
    """("Brown Bread", "Big") for "Brown Bread (Big)"; (name, "") when there is no size."""
    match = _NAME_WITH_SIZE.match(name.strip())
    if match:
        size = match["size"].strip()
        if size and len(size) <= SIZE_MAX_LENGTH:
            return match["base"].strip(), size
    return name, ""


# --------------------------------------------------------------------- import


def plan_import(item, category):
    """What importing this item will do: ("new" | "skip" | "add_sizes", product, sizes to add)."""
    sizes = item.get("sizes") or []
    if category is None:
        return "new", None, sizes
    in_category = Product.objects.filter(category=category)
    existing = in_category.filter(name__iexact=item["name"]).first()
    if existing:
        current = {name.casefold() for name in existing.variants.values_list("name", flat=True)}
        missing = [size for size in sizes if size["name"].casefold() not in current]
        if current and missing:
            return "add_sizes", existing, missing
        return "skip", existing, []
    # The same sizes may already be there as separate products.
    if any(in_category.filter(name__iexact=f"{item['name']} ({size['name']})").exists() for size in sizes):
        return "skip", None, []
    # A lone "Brown Bread (Big)" row whose size is already inside "Brown Bread".
    base, size = split_name(item["name"])
    if size and ProductVariant.objects.filter(
        product__category=category, product__name__iexact=base, name__iexact=size
    ).exists():
        return "skip", None, []
    return "new", None, sizes


def add_sizes(product, sizes):
    """Append sizes ({"name", "price"}) to a product. The first size of a product is its default."""
    start = product.variants.count()
    for position, size in enumerate(sizes, start=start):
        ProductVariant.objects.create(
            product=product,
            name=size["name"],
            price=size["price"],
            sort_order=position,
            is_default=position == 0,
        )


# --------------------------------------------------------------------- combine


def find_groups(for_update=False):
    """Separate products that are sizes of one item, as [{"name", "category", "products", "key"}].

    Left out, because combining them would lose something: products with their own
    sizes, options, recipe, tracked stock or loyalty reward, groups whose stamp or
    QR menu settings differ, and names already used by another product.
    """
    names = {(category_id, name.casefold()) for category_id, name in Product.objects.values_list("category_id", "name")}
    linked = set(
        Product.objects.annotate(
            links=Count("variants", distinct=True)
            + Count("addons", distinct=True)
            + Count("recipe", distinct=True)
            + Count("rewards", distinct=True)
        )
        .filter(links__gt=0)
        .values_list("pk", flat=True)
    )
    products = Product.objects.filter(is_available=True, stock_quantity__isnull=True, name__endswith=")")
    if for_update:
        products = products.select_for_update(of=("self",))
    groups = {}
    for product in products.select_related("category").order_by("category__name", "pk"):
        base, size = split_name(product.name)
        if not size or product.pk in linked or (product.category_id, base.casefold()) in names:
            continue
        product.size_name = size
        groups.setdefault((product.category_id, base.casefold()), {"name": base, "products": []})["products"].append(product)

    result = []
    for group in groups.values():
        members = group["products"]
        if (
            len(members) < 2
            or len({product.size_name.casefold() for product in members}) != len(members)
            or len({(product.earns_stamp, product.show_on_qr_menu) for product in members}) != 1
        ):
            continue
        group["category"] = members[0].category
        group["key"] = "-".join(str(product.pk) for product in members)
        result.append(group)
    return result


def combine(keys):
    """Combine the chosen groups. Returns (products made, old products archived).

    Never-sold products are deleted. Sold ones are archived so past orders keep them.
    """
    keys = set(keys)
    made = archived = 0
    with transaction.atomic():
        for group in find_groups(for_update=True):
            if group["key"] not in keys:
                continue
            members = group["products"]
            first = members[0]
            product = Product.objects.create(
                category=group["category"],
                name=group["name"],
                price=first.price,
                description=next((member.description for member in members if member.description), ""),
                image=next((member.image.name for member in members if member.image), ""),
                earns_stamp=first.earns_stamp,
                show_on_qr_menu=first.show_on_qr_menu,
            )
            add_sizes(product, [{"name": member.size_name, "price": member.price} for member in members])
            for member in members:
                if member.order_items.exists():
                    member.is_available = False
                    member.save(update_fields=["is_available"])
                    archived += 1
                else:
                    member.delete()
            made += 1
    return made, archived
