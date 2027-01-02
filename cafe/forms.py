import csv
import io
import re
import zipfile
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import transaction
from django.db.models import Q

from .product_sizes import split_name
from .tenant_context import get_current_restaurant_id, restaurant_context_is_unset
from .models import (
    pin_problem,
    LoyaltySettings,
    Reward,
    normalize_mobile,
    Employee,
    Payslip,
    CafeSettings,
    CafeTable,
    Category,
    Customer,
    Expense,
    Ingredient,
    Order,
    Product,
    ProductAddon,
    ProductVariant,
    Recipe,
    StaffProfile,
    Supplier,
    TenantOwnedModel,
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
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs.setdefault("class", "form-control")

    def _is_tenant_model(self):
        return issubclass(self._meta.model, TenantOwnedModel)

    def _get_validation_exclusions(self):
        # Tenant-owned models carry per-restaurant unique constraints such as
        # (restaurant, name). "restaurant" is never a form field, so Django would
        # skip those constraints and the duplicate would only fail at the
        # database with an IntegrityError. Fill in the current restaurant and
        # validate the constraints in the form instead.
        exclude = super()._get_validation_exclusions()
        if self._is_tenant_model() and "restaurant" in exclude:
            if self.instance.restaurant_id is None and not restaurant_context_is_unset():
                self.instance.restaurant_id = get_current_restaurant_id()
            if self.instance.restaurant_id is not None:
                exclude.discard("restaurant")
        return exclude

    def validate_constraints(self):
        try:
            self.instance.validate_constraints(exclude=self._get_validation_exclusions())
        except ValidationError as exc:
            self._update_errors(self._attach_tenant_unique_errors(exc))

    def _attach_tenant_unique_errors(self, exc):
        """Report a (restaurant, field) clash on the field instead of naming the restaurant."""
        if not self._is_tenant_model() or not hasattr(exc, "error_dict"):
            return exc
        error_dict = {}
        for field_name, errors in exc.error_dict.items():
            for error in errors:
                unique_check = (error.params or {}).get("unique_check") or ()
                other_fields = [name for name in unique_check if name != "restaurant"]
                if (
                    field_name == NON_FIELD_ERRORS
                    and error.code == "unique_together"
                    and "restaurant" in unique_check
                    and len(other_fields) == 1
                    and other_fields[0] in self.fields
                ):
                    target = other_fields[0]
                    label = self._meta.model._meta.get_field(target).verbose_name
                    error = ValidationError(
                        f"A {self._meta.model._meta.verbose_name} with this {label} already exists.",
                        code="unique",
                    )
                    error_dict.setdefault(target, []).append(error)
                else:
                    error_dict.setdefault(field_name, []).append(error)
        return ValidationError(error_dict)


class StaffEditForm(forms.ModelForm):
    first_name = forms.CharField(max_length=150, required=False, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    email = forms.EmailField(max_length=254, required=False)

    class Meta:
        model = StaffProfile
        fields = ["role"]

    field_order = ["first_name", "last_name", "email", "role"]

    def __init__(self, *args, editor, **kwargs):
        super().__init__(*args, **kwargs)
        user = self.instance.user
        for name in ("first_name", "last_name", "email"):
            self.fields[name].initial = getattr(user, name)
            self.fields[name].widget.attrs["class"] = "form-control"
        self.fields["role"].widget.attrs["class"] = "form-select"
        self.fields["role"].help_text = "Decides which pages this person can open."
        if user == editor:
            # Also keeps at least one admin in the cafe.
            self.fields["role"].disabled = True
            self.fields["role"].help_text = "You cannot change your own role. Ask another admin."
        self.invitation_pending = not user.is_active and not user.has_usable_password()
        if self.invitation_pending:
            self.fields["email"].required = True
            self.fields["email"].help_text = "If you correct this, press Resend invite afterwards."

    def clean_email(self):
        email = self.cleaned_data.get("email", "").strip().lower()
        if email and get_user_model().objects.filter(email__iexact=email).exclude(pk=self.instance.user_id).exists():
            raise ValidationError("An account with this email already exists.")
        return email

    @transaction.atomic
    def save(self, commit=True):
        user = self.instance.user
        for name in ("first_name", "last_name", "email"):
            setattr(user, name, self.cleaned_data[name])
        user.save(update_fields=["first_name", "last_name", "email"])
        return super().save(commit=commit)


class StaffAccountForm(forms.Form):
    username = forms.CharField(max_length=150)
    first_name = forms.CharField(max_length=150, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    email = forms.EmailField(
        max_length=254,
        required=False,
        help_text="Optional for direct account creation; required for email invitations.",
    )
    send_invitation = forms.BooleanField(
        required=False,
        label="Email an invitation so they can set their password",
    )
    password1 = forms.CharField(
        max_length=128,
        required=False,
        label="Password",
        strip=False,
        widget=forms.PasswordInput,
        help_text="Share this password securely with the staff member.",
    )
    password2 = forms.CharField(
        max_length=128,
        required=False,
        label="Confirm password",
        strip=False,
        widget=forms.PasswordInput,
    )
    role = forms.ChoiceField(
        choices=StaffProfile.Role.choices,
        initial=StaffProfile.Role.CASHIER,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name == "send_invitation":
                field.widget.attrs["class"] = "form-check-input"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "form-select"
            else:
                field.widget.attrs["class"] = "form-control"

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if get_user_model().objects.filter(username__iexact=username).exists():
            raise ValidationError("This username is already in use.")
        return username

    def clean_email(self):
        email = self.cleaned_data.get("email", "").strip().lower()
        if email and get_user_model().objects.filter(email__iexact=email).exists():
            raise ValidationError("An account with this email already exists.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        send_invitation = cleaned_data.get("send_invitation")
        email = cleaned_data.get("email")
        password1 = cleaned_data.get("password1")
        password2 = cleaned_data.get("password2")

        if send_invitation:
            if not email and "email" not in self.errors:
                self.add_error("email", "Enter an email address to send the invitation.")
            return cleaned_data

        if not password1:
            self.add_error("password1", "Enter a password or choose email invitation.")
        if not password2:
            self.add_error("password2", "Confirm the password.")
        if password1 and password2 and password1 != password2:
            self.add_error("password2", "The passwords do not match.")

        if password1 and cleaned_data.get("username"):
            user = get_user_model()(
                username=cleaned_data["username"],
                email=email or "",
                first_name=cleaned_data.get("first_name", ""),
                last_name=cleaned_data.get("last_name", ""),
            )
            try:
                validate_password(password1, user=user)
            except ValidationError as error:
                self.add_error("password1", error)
        return cleaned_data


class ProductForm(BootstrapModelForm):
    has_sizes = forms.BooleanField(
        required=False,
        label="This item comes in sizes",
        help_text="For example Small / Medium / Large, Half / Full, or 60 ml / 180 ml.",
    )

    class Meta:
        model = Product
        fields = ["name", "category", "description", "price", "stock_quantity", "image", "is_available", "show_on_qr_menu"]
        labels = {"is_available": "On the menu (shown in the POS)"}
        help_texts = {
            "stock_quantity": "Leave blank for products without a tracked stock count.",
            "price": "Used when the item has no sizes.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        categories = Category.objects.filter(is_active=True)
        if self.instance.pk:
            categories = Category.objects.filter(Q(is_active=True) | Q(pk=self.instance.category_id))
        self.fields["category"].queryset = categories
        self.fields["price"].required = False
        self.fields["has_sizes"].widget.attrs.update({"class": "form-check-input", "role": "switch"})
        self.fields["show_on_qr_menu"].widget.attrs.update({"class": "form-check-input", "role": "switch"})
        if self.instance.pk and not self.is_bound:
            self.fields["has_sizes"].initial = self.instance.variants.exists()

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("has_sizes") and not cleaned.get("price"):
            self.add_error("price", "Enter a price, or switch on sizes and add them.")
        return cleaned

    def clean_image(self):
        image = self.cleaned_data.get("image")
        if image and image.size > 5 * 1024 * 1024:
            raise ValidationError("Product images must be no larger than 5 MB.")
        return image


class ProductVariantForm(forms.ModelForm):
    class Meta:
        model = ProductVariant
        fields = ["name", "price", "stock_multiplier", "is_default", "is_available"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Medium", "maxlength": 60}),
            "price": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0.01", "placeholder": "0.00"}),
            "stock_multiplier": forms.NumberInput(attrs={"class": "form-control", "step": "0.001", "min": "0.001"}),
            "is_default": forms.CheckboxInput(attrs={"class": "variant-default-input"}),
            "is_available": forms.CheckboxInput(attrs={"class": "form-check-input", "role": "switch"}),
        }

    def has_changed(self):
        # A new size row left with no name and no price is ignored, not an error.
        if not self.instance.pk and self.is_bound:
            name = (self.data.get(self.add_prefix("name")) or "").strip()
            price = (self.data.get(self.add_prefix("price")) or "").strip()
            if not name and not price:
                return False
        return super().has_changed()


class BaseProductVariantFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        names = set()
        kept = []
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get("DELETE"):
                continue
            name = (form.cleaned_data.get("name") or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in names:
                raise ValidationError(f"The size “{name}” is listed twice.")
            names.add(key)
            kept.append(form)
        self.kept_forms = kept
        defaults = [form for form in kept if form.cleaned_data.get("is_default")]
        if len(defaults) > 1:
            raise ValidationError("Choose only one default size.")


ProductVariantFormSet = forms.inlineformset_factory(
    Product,
    ProductVariant,
    form=ProductVariantForm,
    formset=BaseProductVariantFormSet,
    extra=0,
    can_delete=True,
    can_order=True,
    max_num=12,
    validate_max=True,
)


class ProductAddonForm(BootstrapModelForm):
    class Meta:
        model = ProductAddon
        fields = ["product", "name", "price", "is_available"]


class CategoryForm(BootstrapModelForm):
    class Meta:
        model = Category
        fields = ["name", "main_category", "description", "is_active"]
        help_texts = {"main_category": "Food, Drinks or your own name. The point of sale shows these first."}

    def clean_main_category(self):
        from .main_category import clean_name, used_names

        return clean_name(self.cleaned_data["main_category"], used_names())


class TableForm(BootstrapModelForm):
    class Meta:
        model = CafeTable
        fields = ["name", "number", "seats", "area", "is_active"]
        help_texts = {
            "name": "Optional label such as Patio, Window, or VIP. Leave blank to use the table number.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.areas = sorted(set(CafeTable.objects.exclude(area="").values_list("area", flat=True)))
        help_text = "Optional. Where the table is, such as Ground floor, Garden or Rooftop."
        if self.areas:
            help_text += f" Already used: {', '.join(self.areas)}."
        self.fields["area"].help_text = help_text

    def clean_area(self):
        # "garden" and "Garden" are one area.
        area = " ".join(self.cleaned_data["area"].split())
        return next((known for known in self.areas if known.lower() == area.lower()), area)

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
        customer = cleaned_data.get("customer")
        if (
            self.instance.loyalty_points_redeemed
            and "customer" not in self.errors
            and getattr(customer, "pk", None) != self.instance.customer_id
        ):
            self.add_error(
                "customer",
                "This order used the customer's loyalty points, so its customer cannot be changed. "
                "Cancel it and create a new order instead.",
            )
        return cleaned_data


class IngredientForm(BootstrapModelForm):
    class Meta:
        model = Ingredient
        fields = ["name", "unit", "stock", "reorder_level", "unit_cost", "is_active"]


class RecipeForm(BootstrapModelForm):
    class Meta:
        model = Recipe
        fields = ["product", "ingredient", "quantity"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = Product.objects.all()
        self.fields["ingredient"].queryset = Ingredient.objects.all()


class SupplierForm(BootstrapModelForm):
    class Meta:
        model = Supplier
        fields = ["name", "phone", "email", "is_active"]


class ExpenseForm(BootstrapModelForm):
    class Meta:
        model = Expense
        fields = ["category", "description", "supplier", "amount", "spent_at"]
        widgets = {"spent_at": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["supplier"].queryset = Supplier.objects.filter(
            Q(is_active=True) | Q(pk=self.instance.supplier_id)
        ).order_by("name")
        self.fields["supplier"].empty_label = "No vendor"


class CustomerForm(BootstrapModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "allows_credit", "credit_limit"]
        widgets = {"credit_limit": forms.NumberInput(attrs={"step": "0.01", "min": "0"})}
        help_texts = {"phone": "A Nepali mobile number (98XXXXXXXX) lets the customer sign in to the loyalty portal."}

    def clean_phone(self):
        phone = self.cleaned_data.get("phone", "").strip()
        mobile = normalize_mobile(phone)
        if mobile and Customer.objects.filter(mobile=mobile).exclude(pk=self.instance.pk).exists():
            raise ValidationError("Another customer is already registered with this mobile number.")
        return phone


class QuickCustomerForm(forms.Form):
    """Cashier registration from the POS, and customer self-registration."""

    name = forms.CharField(max_length=120)
    mobile = forms.CharField(max_length=20, label="Mobile number")

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if len(name) < 2:
            raise ValidationError("Enter the customer's name.")
        return name

    def clean_mobile(self):
        mobile = normalize_mobile(self.cleaned_data["mobile"])
        if not mobile:
            raise ValidationError("Enter a valid 10-digit mobile number, e.g. 98XXXXXXXX.")
        if Customer.objects.filter(mobile=mobile).exists():
            raise ValidationError("This mobile number is already registered.")
        return mobile

    def clean(self):
        cleaned = super().clean()
        limit = cleaned.get("credit_limit") or Decimal("0")
        if not cleaned.get("allows_credit"):
            cleaned["credit_limit"] = Decimal("0")
        elif limit < 0:
            raise ValidationError("Credit limit cannot be negative.")
        return cleaned


def _pin_widget():
    return forms.PasswordInput(
        attrs={
            "class": "form-control portal-pin-input",
            "inputmode": "numeric",
            "pattern": "[0-9]*",
            "maxlength": "4",
            "autocomplete": "off",
            "placeholder": "••••",
        }
    )


class PortalJoinForm(QuickCustomerForm):
    """Customer self-registration on the portal with a 4-digit PIN."""

    pin = forms.CharField(label="Choose a 4-digit PIN", widget=_pin_widget())
    pin_confirm = forms.CharField(label="Type the PIN again", widget=_pin_widget())

    def clean_mobile(self):
        mobile = normalize_mobile(self.cleaned_data["mobile"])
        if not mobile:
            raise ValidationError("Enter a valid 10-digit mobile number, e.g. 98XXXXXXXX.")
        if Customer.objects.filter(mobile=mobile).exists():
            raise ValidationError(
                "This number is already a member. Sign in, or if you joined at the counter, ask the staff to set your PIN."
            )
        return mobile

    def clean_pin(self):
        pin = self.cleaned_data["pin"].strip()
        problem = pin_problem(pin)
        if problem:
            raise ValidationError(problem)
        return pin

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("pin") and cleaned.get("pin") != (cleaned.get("pin_confirm") or "").strip():
            self.add_error("pin_confirm", "The two PINs do not match.")
        return cleaned


class PortalPinChangeForm(forms.Form):
    current_pin = forms.CharField(label="Current PIN", widget=_pin_widget())
    new_pin = forms.CharField(label="New PIN", widget=_pin_widget())
    new_pin_confirm = forms.CharField(label="Type the new PIN again", widget=_pin_widget())

    def __init__(self, *args, customer=None, **kwargs):
        self.customer = customer
        super().__init__(*args, **kwargs)

    def clean_current_pin(self):
        pin = self.cleaned_data["current_pin"].strip()
        if not self.customer.check_portal_pin(pin):
            raise ValidationError("Your current PIN is not right.")
        return pin

    def clean_new_pin(self):
        pin = self.cleaned_data["new_pin"].strip()
        problem = pin_problem(pin)
        if problem:
            raise ValidationError(problem)
        return pin

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("new_pin") and cleaned.get("new_pin") != (cleaned.get("new_pin_confirm") or "").strip():
            self.add_error("new_pin_confirm", "The two PINs do not match.")
        return cleaned


class CafeSettingsForm(BootstrapModelForm):
    class Meta:
        model = CafeSettings
        fields = [
            "name", "logo", "phone", "address", "currency", "tax_rate",
            "receipt_footer", "pan_number", "receipt_paper_width", "auto_print_kot", "auto_print_receipt", "accept_cash", "accept_card", "accept_digital", "accept_credit",
            "payment_qr",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["receipt_paper_width"].required = False

    def clean_receipt_paper_width(self):
        return self.cleaned_data.get("receipt_paper_width") or CafeSettings.PaperWidth.MM80

    def clean_logo(self):
        logo = self.cleaned_data.get("logo")
        if logo and logo.size > 5 * 1024 * 1024:
            raise ValidationError("Cafe logos must be no larger than 5 MB.")
        return logo

    def clean_payment_qr(self):
        payment_qr = self.cleaned_data.get("payment_qr")
        if payment_qr and payment_qr.size > 5 * 1024 * 1024:
            raise ValidationError("Payment QR images must be no larger than 5 MB.")
        return payment_qr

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

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if get_user_model().objects.filter(email__iexact=email).exists():
            raise ValidationError("An account with this email already exists.")
        return email


class MenuImportForm(forms.Form):
    menu_file = forms.FileField(
        label="Menu spreadsheet",
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control", "accept": ".csv,.xlsx"}
        ),
    )

    def clean_menu_file(self):
        upload = self.cleaned_data["menu_file"]
        extension = upload.name.rsplit(".", 1)[-1].lower() if "." in upload.name else ""
        if extension not in {"csv", "xlsx"}:
            raise ValidationError("Upload a CSV or Excel .xlsx menu file.")
        if upload.size > 2 * 1024 * 1024:
            raise ValidationError("Menu files must be no larger than 2 MB.")
        return upload

    def clean(self):
        cleaned_data = super().clean()
        upload = cleaned_data.get("menu_file")
        if upload is None:
            return cleaned_data

        extension = upload.name.rsplit(".", 1)[-1].lower()
        try:
            rows = self._read_csv(upload) if extension == "csv" else self._read_xlsx(upload)
        except (UnicodeDecodeError, csv.Error, zipfile.BadZipFile, OSError, ValueError) as exc:
            raise ValidationError("This file could not be read. Upload a valid UTF-8 CSV or .xlsx file.") from exc

        cleaned_data["items"] = self._parse_rows(rows)
        return cleaned_data

    @staticmethod
    def _read_csv(upload):
        try:
            text = upload.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise
        return list(csv.reader(io.StringIO(text, newline="")))

    @staticmethod
    def _read_xlsx(upload):
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            workbook = load_workbook(upload, read_only=True, data_only=True)
        except InvalidFileException as exc:
            raise ValueError("Invalid Excel workbook.") from exc
        try:
            if not workbook.worksheets:
                raise ValueError("Excel workbook contains no sheets.")
            return list(
                workbook.worksheets[0].iter_rows(
                    min_row=1,
                    max_row=102,
                    max_col=10,
                    values_only=True,
                )
            )
        finally:
            workbook.close()

    ITEM_HEADINGS = {"item", "items", "item name", "name", "product", "product name", "menu item", "dish", "dish name"}
    CURRENCY_WORDS = {"npr", "rs", "nrs", "rupees"}

    @classmethod
    def _heading(cls, value):
        """Simplify a heading for matching: "Price (NPR)" and "PRICE Rs." both become "price".

        Only currency words are dropped, so "Price (Half)" is never mistaken for the price.
        """
        words = re.findall(r"[^\W_]+", str(value or "").casefold())
        return " ".join(word for word in words if word not in cls.CURRENCY_WORDS)

    @staticmethod
    def _group_sizes(items):
        """Turn "Bread (Small)" and "Bread (Big)" rows into one "Bread" item with two sizes.

        A single row with a size, or a file that also lists plain "Bread", is left as it is.
        """
        plain = {(item["category"].casefold(), item["name"].casefold()) for item in items}
        members = {}
        for item in items:
            base, size = split_name(item["name"])
            key = (item["category"].casefold(), base.casefold())
            if size and key not in plain:
                members.setdefault(key, []).append((base, size, item))
        grouped = []
        done = set()
        for item in items:
            base, size = split_name(item["name"])
            key = (item["category"].casefold(), base.casefold())
            rows = members.get(key, []) if size else []
            if len(rows) < 2:
                grouped.append(item)
            elif key not in done:
                done.add(key)
                sizes = [{"name": row_size, "price": row["price"]} for _base, row_size, row in rows]
                grouped.append({"category": item["category"], "name": base, "price": sizes[0]["price"], "sizes": sizes})
        return grouped

    @staticmethod
    def _parse_rows(rows):
        if not rows:
            raise ValidationError("The spreadsheet is empty.")
        headers = [MenuImportForm._heading(value) for value in rows[0]]

        def find_column(*names):
            # Earlier names win, so "Price" is used even when a "Rate" column comes first.
            return next((headers.index(name) for name in names if name in headers), None)

        item_column = next(
            (index for index, value in enumerate(headers) if value in MenuImportForm.ITEM_HEADINGS), None
        )
        price_column = find_column("price", "selling price", "unit price", "rate", "mrp")
        category_column = find_column("category", "categories")
        detail_columns = [
            column for column in (find_column("variant", "variants"), find_column("size", "sizes")) if column is not None
        ]
        if item_column is None or price_column is None:
            found = ", ".join(str(value).strip()[:40] for value in rows[0] if str(value or "").strip())
            raise ValidationError(
                "The first row must have an Item (or Name) column and a Price column. "
                "Category is optional. "
                + (f"The first row of this file has: {found}." if found else "The first row of this file is blank.")
            )

        items = []
        errors = []
        seen = set()
        for row_number, row in enumerate(rows[1:], start=2):
            if not any(str(value or "").strip() for value in row):
                continue
            name = str(row[item_column] or "").strip() if item_column < len(row) else ""
            details = [str(row[column] or "").strip() for column in detail_columns if column < len(row)]
            details = ", ".join(detail for detail in details if detail)
            if name and details:
                name = f"{name} ({details})"
            raw_price = row[price_column] if price_column < len(row) else ""
            category_value = row[category_column] if category_column is not None and category_column < len(row) else ""
            category = str(category_value or "Menu").strip()
            if not name or len(name) > 120:
                errors.append(f"Row {row_number}: item names must be 1–120 characters.")
                continue
            if not category or len(category) > 80:
                errors.append(f"Row {row_number}: category names must be 1–80 characters.")
                continue

            try:
                price = Decimal(str(raw_price).strip())
            except (InvalidOperation, ValueError):
                errors.append(f"Row {row_number}: enter a valid numeric price.")
                continue
            if not price.is_finite():
                errors.append(f"Row {row_number}: enter a valid numeric price.")
                continue
            if price <= 0 or price >= Decimal("100000000"):
                errors.append(f"Row {row_number}: price must be greater than 0 and fit a menu price.")
                continue
            key = (category.casefold(), name.casefold())
            if key in seen:
                errors.append(f"Row {row_number}: {name} is listed more than once in {category}.")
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

        items = MenuImportForm._group_sizes(items)
        if not items and not errors:
            errors.append("The spreadsheet does not contain any menu item rows.")
        if errors:
            raise ValidationError(errors)
        return items


class EmailAddressForm(forms.Form):
    email = forms.EmailField(required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs["class"] = "form-control"


class EmployeeForm(BootstrapModelForm):
    class Meta:
        model = Employee
        fields = [
            "full_name",
            "position",
            "phone",
            "address",
            "joined_on",
            "user",
            "pay_type",
            "pay_rate",
            "bank_account",
            "is_active",
            "notes",
        ]
        widgets = {
            "joined_on": forms.DateInput(attrs={"type": "date"}),
            "pay_rate": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        staff_users = get_user_model().objects.filter(
            pk__in=StaffProfile.objects.values("user_id")
        ).order_by("username")
        self.fields["user"].queryset = staff_users
        self.fields["user"].label_from_instance = lambda user: (
            f"{user.get_full_name()} ({user.get_username()})" if user.get_full_name() else user.get_username()
        )
        self.fields["user"].empty_label = "No staff login"

    def clean_user(self):
        user = self.cleaned_data.get("user")
        if user and Employee.objects.filter(user=user).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("This staff login is already linked to another employee.")
        return user

    def validate_constraints(self):
        # clean_user() reports duplicate logins with a friendly message.
        if "user" in self.errors:
            return
        super().validate_constraints()


class PayslipForm(BootstrapModelForm):
    class Meta:
        model = Payslip
        fields = ["days_worked", "hours_worked", "base_pay", "allowances", "deductions", "note"]
        widgets = {
            "hours_worked": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "base_pay": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "allowances": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "deductions": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }
        help_texts = {
            "days_worked": "Taken from attendance. Change it if a shift was missed on the time clock.",
            "hours_worked": "Taken from attendance.",
            "base_pay": "Worked out from the pay rate. If you only change days or hours, this is recalculated for you.",
        }

    def clean(self):
        cleaned_data = super().clean()
        base = cleaned_data.get("base_pay")
        if base is not None and base < 0:
            self.add_error("base_pay", "Base pay cannot be negative.")
        hours = cleaned_data.get("hours_worked")
        if hours is not None and hours < 0:
            self.add_error("hours_worked", "Hours cannot be negative.")
        # Deductions are checked against gross pay in the view, after base pay
        # may have been recalculated from corrected days or hours.
        return cleaned_data


class PortalProfileForm(BootstrapModelForm):
    """What a customer may change about themselves. Mobile number and balances are not editable."""

    class Meta:
        model = Customer
        fields = ["name", "email"]
        labels = {"name": "Your name", "email": "Email (optional)"}

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if len(name) < 2:
            raise ValidationError("Enter your name.")
        return name


def product_choice_label(product):
    """Tell look-alike products apart in tick lists: name, category, price and whether it's archived."""
    label = f"{product.name} — {product.category.name} · {product.price:,.2f}"
    if not product.is_available:
        label += " (archived, not on the POS)"
    return label


class LoyaltySettingsForm(BootstrapModelForm):
    stamp_products = forms.ModelMultipleChoiceField(
        queryset=Product.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Products that earn a stamp",
        help_text="Each unit of these products a customer pays for adds one stamp.",
    )

    class Meta:
        model = LoyaltySettings
        fields = [
            "is_enabled",
            "portal_enabled",
            "earn_spend_amount",
            "earn_points",
            "redeem_points",
            "redeem_value",
            "min_redeem_points",
            "stamps_enabled",
            "stamp_card_size",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["stamp_products"].queryset = Product.objects.select_related("category").order_by(
            "category__name", "name"
        )
        self.fields["stamp_products"].label_from_instance = product_choice_label
        self.fields["stamp_products"].initial = Product.objects.filter(earns_stamp=True)
        self.fields["stamp_products"].widget.attrs.pop("class", None)

    def clean(self):
        cleaned = super().clean()
        minimum = cleaned.get("min_redeem_points")
        if minimum is not None and minimum < 1:
            self.add_error("min_redeem_points", "Use at least 1.")
        if cleaned.get("stamps_enabled") and not cleaned.get("stamp_products"):
            self.add_error("stamp_products", "Tick at least one product that earns a stamp, or switch stamps off.")
        return cleaned

    def save(self, commit=True):
        settings_row = super().save(commit=commit)
        if commit:
            chosen = {product.pk for product in self.cleaned_data["stamp_products"]}
            Product.objects.filter(pk__in=chosen).update(earns_stamp=True)
            Product.objects.exclude(pk__in=chosen).update(earns_stamp=False)
        return settings_row


class RewardForm(BootstrapModelForm):
    class Meta:
        model = Reward
        fields = ["name", "description", "stamps_required", "products", "is_active"]
        widgets = {"products": forms.CheckboxSelectMultiple}
        labels = {
            "name": "Reward name",
            "products": "Free item choices",
            "is_active": "Active (customers can claim it)",
        }
        help_texts = {
            "name": "The name of the reward, not a customer. Example: Free Coffee.",
            "description": "Optional. Shown to customers in the portal.",
            "stamps_required": "How many stamps a customer needs to claim this reward.",
            "products": "Tick the items the customer may choose for free.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].widget.attrs["placeholder"] = "e.g. Free Coffee"
        self.fields["description"].widget.attrs["placeholder"] = "e.g. Any hot coffee on us after 10 stamps"
        self.fields["stamps_required"].widget.attrs["placeholder"] = "e.g. 10"
        self.fields["products"].queryset = Product.objects.select_related("category").order_by(
            "-is_available", "category__name", "name"
        )
        self.fields["products"].label_from_instance = product_choice_label
        self.fields["products"].widget.attrs.pop("class", None)

    def clean(self):
        cleaned = super().clean()
        products = cleaned.get("products")
        if cleaned.get("is_active") and products is not None and not any(p.is_available for p in products):
            self.add_error(
                "products",
                "Tick at least one product that is on the menu (not archived), or customers can't claim this reward.",
            )
        return cleaned


class LoyaltyAdjustmentForm(forms.Form):
    points = forms.IntegerField(required=False, initial=0, min_value=-1_000_000, max_value=1_000_000, label="Points (+/−)")
    stamps = forms.IntegerField(required=False, initial=0, min_value=-1000, max_value=1000, label="Stamps (+/−)")
    reason = forms.CharField(max_length=200, label="Reason (kept in the audit log)")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("points") and not cleaned.get("stamps"):
            raise ValidationError("Enter a points or stamps change.")
        return cleaned
