import re
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.db.models import Q
from decimal import Decimal

from .models import (
    CafeSettings,
    CafeTable,
    Category,
    Customer,
    Expense,
    Ingredient,
    Order,
    Product,
    ProductAddon,
    Recipe,
    StaffProfile,
    Supplier,
)


class DailyCashClosingForm(forms.Form):
    opening_cash = forms.DecimalField(
        label="Opening cash float",
        min_value=Decimal("0"),
        max_digits=10,
        decimal_places=2,
        initial=Decimal("0"),
    )
    cash_paid_out = forms.DecimalField(
        label="Cash paid out",
        min_value=Decimal("0"),
        max_digits=10,
        decimal_places=2,
        initial=Decimal("0"),
        help_text="Cash expenses, refunds, or petty cash paid from the drawer.",
    )
    actual_cash = forms.DecimalField(
        label="Actual cash counted",
        min_value=Decimal("0"),
        max_digits=10,
        decimal_places=2,
    )
    note = forms.CharField(max_length=255, required=False, label="Note")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")


class BootstrapModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")


class StaffRoleForm(forms.ModelForm):
    class Meta:
        model = StaffProfile
        fields = ["role"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].widget.attrs["class"] = "form-select"


class ProductForm(BootstrapModelForm):
    class Meta:
        model = Product
        fields = ["name", "category", "description", "price", "image", "is_available"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        categories = Category.objects.filter(is_active=True)
        if self.instance.pk:
            categories = Category.objects.filter(Q(is_active=True) | Q(pk=self.instance.category_id))
        self.fields["category"].queryset = categories

    def clean_image(self):
        image = self.cleaned_data.get("image")
        if image and image.size > 5 * 1024 * 1024:
            raise ValidationError("Product images must be no larger than 5 MB.")
        return image


class ProductAddonForm(BootstrapModelForm):
    class Meta:
        model = ProductAddon
        fields = ["product", "name", "price", "is_available"]


class CategoryForm(BootstrapModelForm):
    class Meta:
        model = Category
        fields = ["name", "description", "is_active"]


class TableForm(BootstrapModelForm):
    class Meta:
        model = CafeTable
        fields = ["number", "seats", "is_active"]

    def clean_is_active(self):
        is_active = self.cleaned_data["is_active"]
        if self.instance.pk and not is_active and self.instance.active_order:
            raise ValidationError("Move or complete the active order before deactivating this table.")
        if self.instance.pk and not is_active and self.instance.is_reserved:
            raise ValidationError("Release the table reservation before deactivating this table.")
        return is_active


class OrderDetailsEditForm(BootstrapModelForm):
    class Meta:
        model = Order
        fields = ["order_type", "table", "customer", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["table"].queryset = CafeTable.objects.filter(is_active=True)
        self.fields["customer"].queryset = Customer.objects.all()
        self.fields["table"].required = False
        self.fields["customer"].required = False
        self.fields["notes"].required = False

    def clean(self):
        cleaned_data = super().clean()
        order_type = cleaned_data.get("order_type")
        table = cleaned_data.get("table")
        if order_type == Order.Type.DINE_IN:
            if not table:
                self.add_error("table", "Choose a table for dine-in orders.")
            elif table.active_order and table.pk != self.instance.table_id:
                self.add_error("table", "That table already has an active order.")
        else:
            cleaned_data["table"] = None
        return cleaned_data


class IngredientForm(BootstrapModelForm):
    class Meta:
        model = Ingredient
        fields = ["name", "unit", "stock", "reorder_level", "unit_cost", "is_active"]


class RecipeForm(BootstrapModelForm):
    class Meta:
        model = Recipe
        fields = ["product", "ingredient", "quantity"]


class SupplierForm(BootstrapModelForm):
    class Meta:
        model = Supplier
        fields = ["name", "phone", "email", "is_active"]


class ExpenseForm(BootstrapModelForm):
    class Meta:
        model = Expense
        fields = ["category", "description", "amount", "spent_at"]
        widgets = {"spent_at": forms.DateInput(attrs={"type": "date"})}


class CustomerForm(BootstrapModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "allows_credit", "credit_limit"]
        widgets = {"credit_limit": forms.NumberInput(attrs={"step": "0.01", "min": "0"})}

    def clean(self):
        cleaned = super().clean()
        limit = cleaned.get("credit_limit") or Decimal("0")
        if not cleaned.get("allows_credit"):
            cleaned["credit_limit"] = Decimal("0")
        elif limit < 0:
            raise ValidationError("Credit limit cannot be negative.")
        return cleaned


class CafeSettingsForm(BootstrapModelForm):
    class Meta:
        model = CafeSettings
        fields = [
            "name", "logo", "phone", "address", "currency", "tax_rate",
            "receipt_footer", "accept_cash", "accept_card", "accept_digital", "accept_credit",
        ]

    def clean_logo(self):
        logo = self.cleaned_data.get("logo")
        if logo and logo.size > 5 * 1024 * 1024:
            raise ValidationError("Cafe logos must be no larger than 5 MB.")
        return logo

    def clean(self):
        cleaned_data = super().clean()
        if not any(cleaned_data.get(field) for field in ("accept_cash", "accept_card", "accept_digital", "accept_credit")):
            raise ValidationError("Enable at least one payment method.")
        return cleaned_data


class RestaurantSignupForm(UserCreationForm):
    restaurant_name = forms.CharField(max_length=120, label="Restaurant name")
    email = forms.EmailField(required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email")


class MenuImportForm(forms.Form):
    menu_text = forms.CharField(
        label="Menu text",
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 14,
                "placeholder": "Category: Drinks\nMilk tea - 120\nLemon soda - 180\n\nCategory: Momo\nChicken momo - 250",
            }
        ),
        help_text=(
            "Use one item per line in the format Item name - Price. "
            "Add categories with a line like Category: Drinks. Items before a category "
            "heading go into the Menu category."
        ),
    )

    def clean_menu_text(self):
        text = self.cleaned_data["menu_text"].strip()
        if len(text) > 10_000:
            raise ValidationError("Menu text cannot be longer than 10,000 characters.")

        items = []
        errors = []
        category = "Menu"
        seen = set()
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            category_match = re.fullmatch(r"Category:\s*(.+)", line, flags=re.IGNORECASE)
            if category_match:
                category = category_match.group(1).strip()
                if not category or len(category) > 80:
                    errors.append(f"Line {line_number}: category names must be 1–80 characters.")
                continue

            item_match = re.fullmatch(r"(.+?)\s*(?:-|–|—|,)\s*(\d+(?:\.\d{1,2})?)", line)
            if not item_match:
                errors.append(f"Line {line_number}: use Item name - Price or Category: Name.")
                continue

            name = item_match.group(1).strip()
            if not name or len(name) > 120:
                errors.append(f"Line {line_number}: item names must be 1–120 characters.")
                continue
            if not category or len(category) > 80:
                continue

            price = Decimal(item_match.group(2))
            if price <= 0 or price >= Decimal("100000000"):
                errors.append(f"Line {line_number}: price must be greater than 0 and fit a menu price.")
                continue
            key = (category.casefold(), name.casefold())
            if key in seen:
                errors.append(f"Line {line_number}: {name} is listed more than once in {category}.")
                continue
            seen.add(key)
            items.append(
                {
                    "category": category,
                    "name": name,
                    "price": format(price, ".2f"),
                }
            )
            if len(items) > 100:
                errors.append("A single import can contain at most 100 menu items.")
                break

        if not items and not errors:
            errors.append("Add at least one menu item.")
        if errors:
            raise ValidationError(errors)
        return items

    def clean(self):
        cleaned_data = super().clean()
        if "menu_text" in cleaned_data:
            cleaned_data["items"] = cleaned_data["menu_text"]
        return cleaned_data

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if get_user_model().objects.filter(email__iexact=email).exists():
            raise ValidationError("An account with this email already exists.")
        return email


class EmailAddressForm(forms.Form):
    email = forms.EmailField(required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs["class"] = "form-control"
