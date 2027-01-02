"""Main categories: Food, Drinks and so on, each holding many categories on the POS."""

import re

from django.contrib import messages
from django.shortcuts import redirect, render
from django.views import View

from .models import Category
from .views import ManagerRequiredMixin

USUAL = ("Food", "Drinks")
OTHER = "Other"
MAX_LENGTH = Category._meta.get_field("main_category").max_length

DRINK_WORDS = set(
    "tea coffee drink beverage juice shake milkshake smoothie lassi mojito mocktail cocktail beer wine whisky whiskey "
    "vodka rum gin tequila brandy liquor water soda coke espresso latte cappuccino americano mocha matcha frappe "
    "frappuccino lemonade chiya bar".split()
)
FOOD_WORDS = set(
    "food momo pizza burger chowmein chowmin noodle thukpa keema rice biryani pulao snack breakfast lunch dinner bread "
    "bakery cake pastry cookie dessert sandwich soup salad pasta spaghetti fries chicken mutton buff pork fish egg "
    "omelette sekuwa thali khana khaja roll wrap taco curry naan roti paratha sizzler waffle pancake croissant donut "
    "starter appetizer paneer mushroom potato wing sausage bbq grill".split()
)


def suggest(name):
    """Food or Drinks when the category's name makes it clear, otherwise blank."""
    words = set(re.findall(r"[a-z]+", name.lower()))
    words |= {word[:-1] for word in words if word.endswith("s")}
    food, drinks = bool(words & FOOD_WORDS), bool(words & DRINK_WORDS)
    return "" if food == drinks else "Food" if food else "Drinks"


def used_names():
    """Main categories this cafe already uses: Food, Drinks, then the rest by name."""
    names = set(Category.objects.exclude(main_category="").values_list("main_category", flat=True))
    return [name for name in USUAL if name in names] + sorted(names - set(USUAL), key=str.lower)


def clean_name(value, known):
    """One spelling for each name: "food" and "Food" are the same. Blank means Other."""
    value = " ".join(value.split())
    if value.lower() == OTHER.lower():
        return ""
    return next((name for name in (*known, *USUAL) if name.lower() == value.lower()), value)


def pos_groups(categories):
    """Main category names for the POS, with Other last. Empty until one is set."""
    names = {category.main_category for category in categories}
    if not names - {""}:
        return []
    ordered = [name for name in USUAL if name in names] + sorted(names - {"", *USUAL}, key=str.lower)
    return ordered + ([OTHER] if "" in names else [])


class MainCategoryView(ManagerRequiredMixin, View):
    """Set the main category of every category on one page."""

    template_name = "cafe/main_categories.html"

    def get(self, request):
        known = used_names()
        categories = list(Category.objects.all())
        for category in categories:
            category.suggested = "" if category.main_category else suggest(category.name)
            category.choice = category.main_category or category.suggested
        names = [*USUAL, *(name for name in known if name not in USUAL)]
        return render(
            request,
            self.template_name,
            {"categories": categories, "names": names, "max_length": MAX_LENGTH,
             "has_suggestions": any(category.suggested for category in categories)},
        )

    def post(self, request):
        known = used_names()
        changed = []
        for category in Category.objects.all():
            value = request.POST.get(f"main_{category.pk}")
            if value is None:
                continue
            value = clean_name(value, known)
            if len(value) > MAX_LENGTH:
                messages.error(request, f"Use up to {MAX_LENGTH} letters for a main category.")
                return redirect("main-categories")
            if value and value not in known:
                known.append(value)
            if value != category.main_category:
                category.main_category = value
                changed.append(category)
        Category.objects.bulk_update(changed, ["main_category"])
        messages.success(request, "Main categories saved. The point of sale now shows them.")
        return redirect("categories")
