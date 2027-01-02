import json
import logging
import secrets
import smtplib
from collections import Counter
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.conf import settings
from django.contrib.staticfiles import finders
from django.contrib.auth import get_user_model, login
from django.contrib.auth.forms import SetPasswordForm
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.db.models import Case, Count, F, IntegerField, Prefetch, ProtectedError, Q, Sum, When
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.urls import reverse, reverse_lazy
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView

import qrcode
from qrcode.image.svg import SvgPathImage

from .forms import (
    CafeSettingsForm,
    CategoryForm,
    CustomerForm,
    DailyCashClosingForm,
    EmailAddressForm,
    ExpenseForm,
    IngredientForm,
    MenuImportForm,
    OrderDetailsEditForm,
    ProductForm,
    RecipeForm,
    ProductAddonForm,
    ProductVariantFormSet,
    RestaurantSignupForm,
    StaffAccountForm,
    StaffEditForm,
    SupplierForm,
    TableForm,
)
from .models import (
    CafeSettings,
    CafeTable,
    Category,
    Customer,
    CreditTransaction,
    DailyCashClosing,
    Expense,
    Ingredient,
    Order,
    Payment,
    Product,
    ProductAddon,
    ProductVariant,
    OrderItem,
    Purchase,
    Recipe,
    Restaurant,
    RestaurantSubscription,
    RewardClaim,
    StaffAttendance,
    StockMovement,
    StaffProfile,
    Supplier,
)
from . import loyalty, menu_export, product_sizes
from .loyalty_payloads import loyalty_rules_payload
from .refunds import can_refund, refundable_items, refunds_between
from .services import (
    add_items_to_order,
    cancel_order_item,
    cash_credit_repayments_for_date,
    cash_sales_for_date,
    change_order_status,
    collect_order_payment,
    create_order_for_later_payment,
    create_paid_order,
    money,
    parse_split_parts,
    payment_method_totals,
    record_daily_cash_closing,
    set_order_discount,
    set_order_item_served,
)
from . import ratelimit
from .tenant_context import get_current_restaurant_id, restaurant_context


EMAIL_VERIFICATION_SALT = "cafe.restaurant-email-verification"
EMAIL_VERIFICATION_MAX_AGE = 60 * 60 * 24
STAFF_INVITATION_SALT = "cafe.staff-invitation"
STAFF_INVITATION_MAX_AGE = 60 * 60 * 24
logger = logging.getLogger(__name__)


def _rate_limited(request, scope, limit, value=None):
    return ratelimit.hit(scope, value if value is not None else ratelimit.client_ip(request), limit)


class RateLimitedLoginView(LoginView):
    """Sign-in that blocks repeated failed attempts per client IP and per username.

    Only failures are counted. The per-username limit cannot be dodged by
    changing IP address; the per-IP limit stops one client trying many
    usernames. A successful sign-in clears that username's failure count.
    """

    template_name = "cafe/login.html"
    blocked_message = "Too many failed sign-in attempts. Please wait 15 minutes and try again."

    def _username(self):
        return (self.request.POST.get("username") or "").strip().lower()[:150]

    def post(self, request, *args, **kwargs):
        ip = ratelimit.client_ip(request)
        username = self._username()
        if ratelimit.is_blocked("login-ip", ip, settings.LOGIN_FAILURE_LIMIT_PER_IP) or (
            username and ratelimit.is_blocked("login-user", username, settings.LOGIN_FAILURE_LIMIT_PER_USERNAME)
        ):
            logger.warning("Blocked sign-in attempt for username %r from %s after repeated failures.", username, ip)
            form = self.get_form()
            return self.render_to_response(
                self.get_context_data(form=form, login_blocked_message=self.blocked_message),
                status=429,
            )
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        window = settings.LOGIN_FAILURE_WINDOW_SECONDS
        ratelimit.hit("login-ip", ratelimit.client_ip(self.request), settings.LOGIN_FAILURE_LIMIT_PER_IP, window)
        username = self._username()
        if username:
            ratelimit.hit("login-user", username, settings.LOGIN_FAILURE_LIMIT_PER_USERNAME, window)
        return super().form_invalid(form)

    def form_valid(self, form):
        username = self._username()
        if username:
            ratelimit.reset("login-user", username)
        return super().form_valid(form)


def admin_login(request, extra_context=None):
    """Django admin sign-in with the same failure limits as the staff sign-in.

    It shares the staff sign-in's per-IP and per-username counters, so switching
    between /login/ and /admin/login/ gives no extra guesses.
    """
    from django.contrib import admin

    if request.method != "POST":
        return admin.site.login(request, extra_context)

    ip = ratelimit.client_ip(request)
    username = (request.POST.get("username") or "").strip().lower()[:150]
    if ratelimit.is_blocked("login-ip", ip, settings.LOGIN_FAILURE_LIMIT_PER_IP) or (
        username and ratelimit.is_blocked("login-user", username, settings.LOGIN_FAILURE_LIMIT_PER_USERNAME)
    ):
        logger.warning("Blocked admin sign-in attempt for username %r from %s after repeated failures.", username, ip)
        messages.error(request, RateLimitedLoginView.blocked_message)
        request.method = "GET"
        response = admin.site.login(request, extra_context)
        if hasattr(response, "render"):
            response.render()
        response.status_code = 429
        return response

    response = admin.site.login(request, extra_context)
    if request.user.is_authenticated and response.status_code == 302:
        if username:
            ratelimit.reset("login-user", username)
    else:
        window = settings.LOGIN_FAILURE_WINDOW_SECONDS
        ratelimit.hit("login-ip", ip, settings.LOGIN_FAILURE_LIMIT_PER_IP, window)
        if username:
            ratelimit.hit("login-user", username, settings.LOGIN_FAILURE_LIMIT_PER_USERNAME, window)
    return response


def _send_verification_email(request, user, restaurant):
    token = signing.dumps(
        {"user_id": user.pk, "restaurant_id": restaurant.pk, "email": user.email},
        salt=EMAIL_VERIFICATION_SALT,
    )
    link = request.build_absolute_uri(reverse("verify-email", kwargs={"token": token}))
    try:
        send_mail(
            "Verify your Bmestro POS account",
            (
                f"Hello {user.get_username()},\n\n"
                f"Verify your email address to activate your restaurant workspace:\n{link}\n\n"
                "This link expires in 24 hours. If you did not create this account, you can ignore this email."
            ),
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException):
        logger.exception("Could not send verification email for pending user %s.", user.pk)
        return False
    return True


def _send_staff_invitation_email(request, profile):
    user = profile.user
    token = signing.dumps(
        {"user_id": user.pk, "restaurant_id": profile.restaurant_id, "email": user.email},
        salt=STAFF_INVITATION_SALT,
    )
    link = request.build_absolute_uri(
        reverse("staff-invitation-accept", kwargs={"token": token})
    )
    try:
        sent = send_mail(
            f"Invitation to join {profile.restaurant.name} on Bmestro POS",
            (
                f"Hello {user.get_full_name() or user.get_username()},\n\n"
                f"You have been invited to join {profile.restaurant.name} as "
                f"{profile.get_role_display()}.\n\n"
                f"Your login username is: {user.get_username()}\n"
                f"Set your password using this link:\n{link}\n\n"
                "This invitation expires in 24 hours. If you were not expecting it, you can ignore this email."
            ),
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=False,
        )
    except (OSError, smtplib.SMTPException):
        logger.exception("Could not send staff invitation for pending user %s.", user.pk)
        return False
    if sent != 1:
        logger.error("Staff invitation email was not accepted for pending user %s.", user.pk)
        return False
    return True


def _staff_invitation_user(token, *, lock=False):
    try:
        data = signing.loads(
            token,
            salt=STAFF_INVITATION_SALT,
            max_age=STAFF_INVITATION_MAX_AGE,
        )
    except signing.SignatureExpired:
        return None, "This invitation link has expired. Ask an admin to resend it.", 410
    except signing.BadSignature:
        return None, "This invitation link is invalid. Ask an admin to resend it.", 400

    if not isinstance(data, dict):
        return None, "This invitation link is invalid. Ask an admin to resend it.", 400
    users = get_user_model().objects.filter(
        pk=data.get("user_id"),
        email__iexact=data.get("email", ""),
        is_active=False,
    )
    if lock:
        users = users.select_for_update()
    user = users.first()
    if not user or user.has_usable_password():
        return None, "This invitation is no longer active. If you already set your password, sign in.", 400

    profile = StaffProfile.all_objects.select_related("restaurant").filter(user_id=user.pk).first()
    if (
        not profile
        or profile.restaurant_id != data.get("restaurant_id")
        or not profile.restaurant.is_active
    ):
        return None, "This invitation is no longer active. Ask an admin to resend it.", 400
    return (user, profile), "", 200


def _create_restaurant_with_unique_slug(name):
    """Create an inactive restaurant, retrying if a concurrent signup takes the slug first."""
    base_slug = (slugify(name) or "restaurant")[:120]
    for attempt in range(20):
        slug = base_slug
        suffix = 2
        while Restaurant.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        if attempt >= 10:
            slug = f"{base_slug}-{secrets.token_hex(3)}"
        try:
            with transaction.atomic():
                return Restaurant.objects.create(name=name, slug=slug, is_active=False)
        except IntegrityError:
            if Restaurant.objects.filter(slug=slug).exists():
                continue
            raise
    raise IntegrityError("Could not allocate a unique restaurant slug.")


class RestaurantSignupView(View):
    template_name = "cafe/signup.html"

    def get(self, request):
        if request.user.is_authenticated:
            return redirect("dashboard")
        return render(request, self.template_name, {"form": RestaurantSignupForm()})

    def post(self, request):
        if request.user.is_authenticated:
            return redirect("dashboard")
        if _rate_limited(request, "signup-ip", 5):
            return HttpResponse("Too many signup attempts. Try again in an hour.", status=429)
        form = RestaurantSignupForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form}, status=400)

        with transaction.atomic():
            user = form.save(commit=False)
            user.is_active = False
            user.save()
            name = form.cleaned_data["restaurant_name"].strip()
            restaurant = _create_restaurant_with_unique_slug(name)
            with restaurant_context(restaurant.pk):
                CafeSettings.objects.create(restaurant=restaurant, name=name)
                StaffProfile.all_objects.create(
                    user=user,
                    restaurant=restaurant,
                    role=StaffProfile.Role.ADMIN,
                )

        email_sent = _send_verification_email(request, user, restaurant)
        if settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend":
            messages.warning(
                request,
                "Email delivery is not configured. The verification link is in the application logs, "
                "not your inbox.",
            )
        elif email_sent:
            messages.success(request, "Check your email for a verification link to activate your workspace.")
        else:
            messages.error(
                request,
                "Your workspace was created, but the verification email could not be sent. "
                "Check your email settings or try sending the verification link again.",
            )
        return redirect("signup-pending")


class SignupPendingView(View):
    def get(self, request):
        return render(
            request,
            "cafe/signup_pending.html",
            {"email_backend": settings.EMAIL_BACKEND},
        )


class EmailVerificationView(View):
    def get(self, request, token):
        try:
            data = signing.loads(
                token,
                salt=EMAIL_VERIFICATION_SALT,
                max_age=EMAIL_VERIFICATION_MAX_AGE,
            )
        except signing.SignatureExpired:
            messages.error(request, "That verification link has expired. Request a new one below.")
            return redirect("resend-verification")
        except signing.BadSignature:
            return HttpResponse("Invalid verification link.", status=400)

        user_model = get_user_model()
        user = user_model.objects.filter(
            pk=data.get("user_id"),
            email__iexact=data.get("email", ""),
        ).first()
        if not user:
            return HttpResponse("Invalid verification link.", status=400)
        if user.is_active:
            return render(request, "cafe/email_verified.html", {"already_verified": True})

        profile = StaffProfile.all_objects.select_related("restaurant").filter(user_id=user.pk).first()
        if not profile or profile.restaurant_id != data.get("restaurant_id"):
            return HttpResponse("Invalid verification link.", status=400)

        with transaction.atomic():
            user = user_model.objects.select_for_update().get(pk=user.pk, is_active=False)
            restaurant = Restaurant.objects.select_for_update().get(pk=profile.restaurant_id)
            user.is_active = True
            user.save(update_fields=["is_active"])
            restaurant.is_active = True
            restaurant.save(update_fields=["is_active"])
            with restaurant_context(restaurant.pk):
                RestaurantSubscription.all_objects.get_or_create(
                    restaurant_id=restaurant.pk,
                    defaults={"status": RestaurantSubscription.Status.ACTIVE},
                )

        login(request, user)
        messages.success(request, f"{restaurant.name} is ready to use.")
        return redirect("dashboard")


class EmailVerificationResendView(View):
    template_name = "cafe/resend_verification.html"

    def get(self, request):
        return render(request, self.template_name, {"form": EmailAddressForm()})

    def post(self, request):
        if _rate_limited(request, "verification-ip", 5):
            return HttpResponse("Too many requests. Try again in an hour.", status=429)
        form = EmailAddressForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form}, status=400)

        email = form.cleaned_data["email"].strip()
        if _rate_limited(request, "verification-email", 3, email):
            return HttpResponse("Too many requests. Try again in an hour.", status=429)

        user = get_user_model().objects.filter(email__iexact=email, is_active=False).first()
        email_sent = True
        if user:
            profile = StaffProfile.all_objects.select_related("restaurant").filter(user_id=user.pk).first()
            if profile and not profile.restaurant.is_active:
                email_sent = _send_verification_email(request, user, profile.restaurant)

        if settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend":
            messages.warning(
                request,
                "Email delivery is not configured. Any verification link is written to the application logs.",
            )
        elif email_sent:
            messages.success(request, "If a pending account matches that email, a verification link has been sent.")
        else:
            messages.error(
                request,
                "The verification email could not be sent. Please try again later or contact the site administrator.",
            )
        return redirect("signup-pending")


class StaffInvitationAcceptView(View):
    template_name = "cafe/staff_invitation_accept.html"

    def render_invalid(self, request, message, status):
        return render(
            request,
            self.template_name,
            {"invitation_error": message, "login_url": reverse("login")},
            status=status,
        )

    def get(self, request, token):
        invitation, error, status = _staff_invitation_user(token)
        if error:
            return self.render_invalid(request, error, status)
        user, profile = invitation
        form = SetPasswordForm(user)
        for field in form.fields.values():
            field.widget.attrs["class"] = "form-control"
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "username": user.get_username(),
                "restaurant_name": profile.restaurant.name,
            },
        )

    def post(self, request, token):
        with transaction.atomic():
            invitation, error, status = _staff_invitation_user(token, lock=True)
            if error:
                return self.render_invalid(request, error, status)
            user, profile = invitation
            form = SetPasswordForm(user, request.POST)
            for field in form.fields.values():
                field.widget.attrs["class"] = "form-control"
            if not form.is_valid():
                return render(
                    request,
                    self.template_name,
                    {
                        "form": form,
                        "username": user.get_username(),
                        "restaurant_name": profile.restaurant.name,
                    },
                    status=400,
                )
            user = form.save(commit=False)
            user.is_active = True
            user.save(update_fields=["password", "is_active"])

        login(request, user)
        messages.success(request, f"Your account for {profile.restaurant.name} is ready.")
        return redirect("dashboard")


class CafeRoleRequiredMixin(LoginRequiredMixin):
    allowed_roles = ()

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_superuser:
            role = getattr(getattr(request.user, "staffprofile", None), "role", None)
            if role not in self.allowed_roles:
                raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class ManagerRequiredMixin(CafeRoleRequiredMixin):
    allowed_roles = ("admin", "manager")


class AdminOnlyMixin(CafeRoleRequiredMixin):
    allowed_roles = ("admin",)


class TransactionStaffRequiredMixin(CafeRoleRequiredMixin):
    allowed_roles = ("admin", "manager", "cashier", "waiter")


class KitchenStaffRequiredMixin(CafeRoleRequiredMixin):
    allowed_roles = ("admin", "manager", "kitchen")


class StaffListView(AdminOnlyMixin, TemplateView):
    template_name = "cafe/staff.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["staff"] = (
            StaffProfile.objects.select_related("user").order_by("-user__is_active", "user__username")
        )
        return context


def _notify_staff_invitation(request, profile):
    if not _send_staff_invitation_email(request, profile):
        messages.error(
            request,
            f"The account was saved, but the invitation email to {profile.user.email} could not be sent. "
            "Check email delivery, then resend the invitation.",
        )
    elif settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend":
        messages.warning(
            request,
            "Email delivery is in console mode. The invitation link is in the application logs, not the recipient's inbox.",
        )
    else:
        messages.success(request, f"Invitation sent to {profile.user.email}.")


class StaffCreateView(AdminOnlyMixin, View):
    template_name = "cafe/staff_invitation_form.html"

    def get(self, request):
        return render(request, self.template_name, {"form": StaffAccountForm()})

    def post(self, request):
        form = StaffAccountForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form}, status=400)

        restaurant = Restaurant.objects.filter(
            pk=get_current_restaurant_id(),
            is_active=True,
        ).first()
        if not restaurant:
            raise Http404("The active restaurant workspace could not be found.")

        user_model = get_user_model()
        username = form.cleaned_data["username"]
        email = form.cleaned_data["email"]
        send_invitation = form.cleaned_data["send_invitation"]
        with transaction.atomic():
            if user_model.objects.filter(username__iexact=username).exists():
                form.add_error("username", "This username is already in use.")
                return render(request, self.template_name, {"form": form}, status=400)
            if email and user_model.objects.filter(email__iexact=email).exists():
                form.add_error("email", "An account with this email already exists.")
                return render(request, self.template_name, {"form": form}, status=400)

            user = user_model(
                username=username,
                email=email,
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
                is_active=not send_invitation,
            )
            if send_invitation:
                user.set_unusable_password()
            else:
                user.set_password(form.cleaned_data["password1"])
            user.save()
            profile = StaffProfile.objects.create(
                user=user,
                role=form.cleaned_data["role"],
            )

        if send_invitation:
            _notify_staff_invitation(request, profile)
        else:
            messages.success(
                request,
                f"Staff account {user.username} created. Share the password securely with the staff member.",
            )
        return redirect("staff")


class StaffInvitationResendView(AdminOnlyMixin, View):
    def post(self, request, pk):
        profile = get_object_or_404(
            StaffProfile.objects.select_related("user", "restaurant"),
            pk=pk,
        )
        if profile.user.is_active or profile.user.has_usable_password():
            messages.error(request, "Only pending invitations can be resent.")
            return redirect("staff")

        _notify_staff_invitation(request, profile)
        return redirect("staff")


class StaffEditView(AdminOnlyMixin, UpdateView):
    model = StaffProfile
    form_class = StaffEditForm
    template_name = "cafe/form.html"

    def get_queryset(self):
        profiles = StaffProfile.objects.select_related("user")
        # A cafe admin must not be able to take over the platform owner's account.
        return profiles if self.request.user.is_superuser else profiles.filter(user__is_superuser=False)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "editor": self.request.user}

    def get_context_data(self, **kwargs):
        return super().get_context_data(page_title=f"Edit {self.object.user.get_username()}", **kwargs)

    def form_valid(self, form):
        profile = form.save()
        message = f"{profile.user.get_username()} saved as {profile.get_role_display()}."
        if form.invitation_pending and "email" in form.changed_data:
            message += " The email changed, so press Resend invite."
        messages.success(self.request, message)
        return redirect("staff")


class StaffActiveUpdateView(AdminOnlyMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            role = getattr(getattr(request.user, "staffprofile", None), "role", None)
            if role != "admin":
                raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, pk):
        profile = get_object_or_404(StaffProfile.objects.select_related("user"), pk=pk)
        if profile.user == request.user:
            messages.error(request, "You cannot deactivate your own account.")
            return redirect("staff")
        if not profile.user.is_active and not profile.user.has_usable_password():
            messages.error(
                request,
                "This invitation has not been accepted yet. Resend the invite instead of activating it.",
            )
            return redirect("staff")
        profile.user.is_active = not profile.user.is_active
        profile.user.save(update_fields=["is_active"])
        messages.success(
            request,
            f"{profile.user.get_username()} is now {'active' if profile.user.is_active else 'inactive'}.",
        )
        return redirect("staff")


class AttendanceView(CafeRoleRequiredMixin, TemplateView):
    template_name = "cafe/attendance.html"
    allowed_roles = ("admin", "manager", "cashier", "waiter", "kitchen")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role = getattr(getattr(self.request.user, "staffprofile", None), "role", None)
        can_view_team = self.request.user.is_superuser or role in {"admin", "manager"}
        today = timezone.localdate()
        records = StaffAttendance.objects.select_related("user")
        if not can_view_team:
            records = records.filter(user=self.request.user)

        context["can_view_team"] = can_view_team
        context["current_shift"] = StaffAttendance.objects.filter(
            user=self.request.user,
            clock_out__isnull=True,
        ).first()
        context["on_shift_count"] = (
            StaffAttendance.objects.filter(clock_out__isnull=True).count()
            if can_view_team
            else int(context["current_shift"] is not None)
        )
        context["today_records"] = records.filter(clock_in__date=today)
        context["recent_records"] = records.filter(
            clock_in__date__gte=today - timedelta(days=13)
        )[:100]
        context["today_shift_count"] = records.filter(clock_in__date=today).count()
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        if action == "clock_in":
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=request.user.pk)
                current_shift = StaffAttendance.objects.filter(
                    user=request.user,
                    clock_out__isnull=True,
                ).first()
                if current_shift:
                    messages.info(request, "You are already clocked in.")
                else:
                    StaffAttendance.objects.create(user=request.user)
                    messages.success(request, "You are clocked in. Have a great shift!")
        elif action == "clock_out":
            with transaction.atomic():
                current_shift = StaffAttendance.objects.select_for_update().filter(
                    user=request.user,
                    clock_out__isnull=True,
                ).first()
                if current_shift:
                    current_shift.clock_out = timezone.now()
                    current_shift.save(update_fields=["clock_out"])
                    messages.success(request, "You are clocked out. Your shift has been recorded.")
                else:
                    messages.warning(request, "You are not currently clocked in.")
        else:
            return HttpResponse("Invalid attendance action.", status=400)
        return redirect("attendance")


class DashboardView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/dashboard.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_superuser:
            role = getattr(getattr(request.user, "staffprofile", None), "role", None)
            if role == StaffProfile.Role.CASHIER:
                return redirect("pos")
            if role == StaffProfile.Role.WAITER:
                return redirect("pos")
            if role == StaffProfile.Role.KITCHEN:
                return redirect("kitchen")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        start = today - timedelta(days=6)
        today_orders = Order.objects.filter(created_at__date=today).exclude(status=Order.Status.CANCELLED)
        sales = today_orders.filter(payment__is_settled=True)
        context.update(
            today_sales=(sales.aggregate(total=Sum("total"))["total"] or Decimal("0")) - refunds_between(today, today),
            today_orders=today_orders.count(),
            today_expenses=Expense.objects.filter(spent_at=today).aggregate(total=Sum("amount"))["total"] or Decimal("0"),
            stock_watch=Ingredient.objects.filter(is_active=True)
            .annotate(
                stock_priority=Case(
                    When(stock__lte=F("reorder_level"), then=0),
                    default=1,
                    output_field=IntegerField(),
                )
            )
            .order_by("stock_priority", "name")[:6],
            recent_orders=Order.objects.filter(created_at__date=today)
            .select_related("table", "customer")[:7],
            popular_products=Product.objects.select_related("category").annotate(
                sold=Sum(
                    "order_items__quantity",
                    filter=~Q(order_items__order__status=Order.Status.CANCELLED),
                )
            )
            .filter(sold__gt=0)
            .order_by(F("sold").desc(nulls_last=True), "name")[:5],
            chart_labels=[(start + timedelta(days=index)).strftime("%a") for index in range(7)],
            chart_sales=[
                float(
                    (
                        Order.objects.filter(created_at__date=start + timedelta(days=index))
                        .exclude(status=Order.Status.CANCELLED)
                        .filter(payment__is_settled=True)
                        .aggregate(total=Sum("total"))["total"]
                        or 0
                    )
                    - refunds_between(start + timedelta(days=index), start + timedelta(days=index))
                )
                for index in range(7)
            ],
        )
        context["estimated_profit"] = context["today_sales"] - context["today_expenses"]
        return context


def pos_menu_payload(products):
    """Sizes and add-ons per product, for the POS item picker."""
    menu = {}
    for product in products:
        sizes = product.active_variants()
        menu[str(product.pk)] = {
            "name": product.name,
            "category": product.category.name,
            "image": product.image.url if product.image else "",
            "description": product.description,
            "price": str(product.price),
            "sizes": [
                {"id": size.pk, "name": size.name, "price": str(size.price), "default": size.is_default}
                for size in sizes
            ],
            "addons": [
                {"id": addon.pk, "name": addon.name, "price": str(addon.price)}
                for addon in product.addons.all()
                if addon.is_available
            ],
        }
    return menu


def open_order_payload(order):
    """An open order as the POS shows it while more items are added to it."""
    return {
        "url": reverse("order-add-items", args=[order.pk]),
        "name": order.display_name,
        "number": order.short_number,
        "total": str(order.total),
        "items": [
            {"quantity": item.quantity, "name": item.display_name, "total": str(item.line_total)}
            for item in order.items.all()
        ],
    }


class POSView(CafeRoleRequiredMixin, TemplateView):
    template_name = "cafe/pos.html"
    allowed_roles = ("admin", "manager", "cashier", "waiter")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role = getattr(getattr(self.request.user, "staffprofile", None), "role", None)
        is_waiter = role == StaffProfile.Role.WAITER
        requested_table = self.request.GET.get("table", "")
        selected_table = None
        add_to_order = None
        requested_order = self.request.GET.get("add_to", "")
        if requested_order.isdigit():
            add_to_order = (
                Order.objects.select_related("table", "customer", "payment")
                .prefetch_related("items")
                .filter(pk=int(requested_order))
                .first()
            )
        if requested_table.isdigit():
            selected_table = CafeTable.objects.filter(pk=int(requested_table), is_active=True).first()
        if add_to_order and (add_to_order.status == Order.Status.CANCELLED or add_to_order.payment.is_settled):
            add_to_order = None
        products = list(
            Product.objects.filter(is_available=True, category__is_active=True)
            .filter(Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0))
            .select_related("category")
            .prefetch_related("addons", "variants")
        )
        open_orders = (
            Order.objects.filter(status__in=Order.OPEN_STATUSES)
            .select_related("table", "customer", "payment")
            .prefetch_related("items")
        )
        tables = list(
            CafeTable.objects.filter(is_active=True).prefetch_related(
                Prefetch("orders", queryset=open_orders, to_attr="active_orders")
            )
        )
        # A busy table can be chosen too: its items then join the order it already has.
        # Not while serving a reward claim: the free item needs an order of its own.
        pos_claim = self.claim_payload(is_waiter)
        table_orders = {}
        for table in tables:
            order = table.active_order
            table.can_add = bool(order and not order.payment.is_settled and not pos_claim)
            if table.can_add:
                table_orders[table.pk] = open_order_payload(order)
            elif order and selected_table == table:
                selected_table = None
        categories = list(Category.objects.filter(is_active=True))
        from .main_category import pos_groups

        context.update(
            categories=categories,
            main_categories=pos_groups(categories),
            products=products,
            pos_menu=pos_menu_payload(products),
            tables=tables,
            is_waiter=is_waiter,
            cafe_settings=CafeSettings.current(),
            loyalty_rules=loyalty_rules_payload(loyalty.get_settings()),
            selected_table_id=selected_table.pk if selected_table else "",
            # Dine-in orders need a table, so a cafe without tables starts on takeaway.
            initial_order_type=Order.Type.DINE_IN if tables else Order.Type.TAKEAWAY,
            pos_claim=pos_claim,
            add_to_order=add_to_order,
            open_orders={
                "tables": table_orders,
                "fixed": open_order_payload(add_to_order) if add_to_order else None,
            },
        )
        return context

    def claim_payload(self, is_waiter):
        """?claim=<id>: open the POS ready to serve a customer's reward claim."""
        claim_id = self.request.GET.get("claim", "")
        if is_waiter or not claim_id.isdigit():
            return None
        claim = RewardClaim.objects.select_related("customer", "reward").filter(pk=int(claim_id)).first()
        if claim is None:
            return None
        from .loyalty_views import customer_payload

        return {
            "id": claim.pk,
            "code": claim.code,
            "status": claim.status,
            "status_label": claim.get_status_display(),
            "reward_id": claim.reward_id,
            "reward": claim.reward.name,
            "product_id": claim.product_id,
            "product": claim.product_name,
            "note": claim.note,
            "customer": customer_payload(claim.customer),
        }


class ProductListView(ManagerRequiredMixin, ListView):
    model = Product
    template_name = "cafe/products.html"
    context_object_name = "products"
    paginate_by = 30

    def get_queryset(self):
        queryset = (
            Product.objects.select_related("category")
            .prefetch_related("variants")
            .annotate(times_sold=Count("order_items"))
            # The pk keeps same-named items from repeating or going missing between pages.
            .order_by("category__name", "name", "pk")
        )
        query = self.request.GET.get("q", "").strip()[:120]
        return queryset.filter(match_words(query, "name", "category__name"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        page = context["page_obj"]
        context["size_group_count"] = len(product_sizes.find_groups())
        context["page_numbers"] = list(page.paginator.get_elided_page_range(page.number, on_each_side=2, on_ends=1))
        return context


class CombineSizesView(ManagerRequiredMixin, View):
    """Merge "Brown Bread (Small)" and "Brown Bread (Big)" into one product with two sizes."""

    def get(self, request):
        return render(request, "cafe/combine_sizes.html", {"groups": product_sizes.find_groups()})

    def post(self, request):
        made, archived = product_sizes.combine(request.POST.getlist("group"))
        if not made:
            messages.error(request, "Nothing was combined. Tick at least one item and try again.")
            return redirect("combine-sizes")
        messages.success(
            request,
            f"Made {made} product{'s' if made != 1 else ''} with sizes."
            + (f" Archived {archived} old item{'s' if archived != 1 else ''} kept for past orders." if archived else ""),
        )
        return redirect("products")


class MenuExportView(ManagerRequiredMixin, View):
    """Download everything on sale as an Excel file or a printable PDF menu."""

    def get(self, request, file_type):
        products = menu_export.menu_products()
        if not products:
            messages.error(request, "There are no items on sale to export yet.")
            return redirect("products")
        cafe = CafeSettings.current()
        if file_type == "pdf":
            content, content_type = menu_export.menu_pdf(products, cafe), "application/pdf"
        else:
            content = menu_export.menu_excel(products)
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{slugify(cafe.name) or 'cafe'}-menu-{timezone.localdate():%Y-%m-%d}.{file_type}"
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        return response


class MenuImportView(ManagerRequiredMixin, View):
    template_name = "cafe/menu_import.html"
    review_template_name = "cafe/menu_import_review.html"
    token_max_age = 30 * 60

    def get(self, request):
        return render(request, self.template_name, {"form": MenuImportForm()})

    def post(self, request):
        if request.POST.get("action") == "confirm":
            return self.confirm_import(request)

        form = MenuImportForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form}, status=400)

        items = form.cleaned_data["items"]
        category_names = {item["category"].casefold(): item["category"] for item in items}
        categories = {
            category.name.casefold(): category
            for category in Category.objects.filter(
                name__in=list(category_names.values()),
            )
        }
        for key, name in category_names.items():
            if key not in categories:
                categories[key] = Category.objects.filter(name__iexact=name).first()

        review_items = []
        for item in items:
            category = categories.get(item["category"].casefold())
            action, _product, sizes = product_sizes.plan_import(item, category)
            review_items.append(
                {
                    **item,
                    "already_exists": action == "skip",
                    "new_size_count": len(sizes) if action == "add_sizes" else 0,
                }
            )

        token = signing.dumps(
            {
                "restaurant_id": get_current_restaurant_id(),
                "user_id": request.user.pk,
                "items": items,
            },
            salt="cafe.menu-import",
        )
        return render(
            request,
            self.review_template_name,
            {"items": review_items, "token": token},
        )

    def confirm_import(self, request):
        try:
            payload = signing.loads(
                request.POST.get("token", ""),
                salt="cafe.menu-import",
                max_age=self.token_max_age,
            )
        except signing.SignatureExpired:
            messages.error(request, "This menu review expired. Please upload the spreadsheet and review it again.")
            return redirect("menu-import")
        except signing.BadSignature:
            messages.error(request, "The menu review could not be verified. Please review your menu again.")
            return redirect("menu-import")

        restaurant_id = get_current_restaurant_id()
        if (
            payload.get("restaurant_id") != restaurant_id
            or payload.get("user_id") != request.user.pk
            or not isinstance(payload.get("items"), list)
        ):
            raise PermissionDenied

        created_count = 0
        skipped_count = 0
        added_size_count = 0
        with transaction.atomic():
            categories = {}
            for item in payload["items"]:
                category_name = item["category"]
                key = category_name.casefold()
                if key not in categories:
                    categories[key] = Category.objects.filter(name__iexact=category_name).first()
                    if categories[key] is None:
                        categories[key] = Category.objects.create(name=category_name)
                category = categories[key]
                action, product, sizes = product_sizes.plan_import(item, category)
                sizes = [{"name": size["name"], "price": Decimal(size["price"])} for size in sizes]
                if action == "skip":
                    skipped_count += 1
                    continue
                if action == "add_sizes":
                    product_sizes.add_sizes(product, sizes)
                    added_size_count += len(sizes)
                    continue
                product = Product.objects.create(
                    category=category,
                    name=item["name"],
                    price=Decimal(item["price"]),
                )
                product_sizes.add_sizes(product, sizes)
                created_count += 1

        messages.success(
            request,
            f"Added {created_count} menu item{'s' if created_count != 1 else ''}."
            + (f" Added {added_size_count} new size{'s' if added_size_count != 1 else ''}." if added_size_count else "")
            + (f" Skipped {skipped_count} existing item{'s' if skipped_count != 1 else ''}." if skipped_count else ""),
        )
        return redirect("products")


class ProductEditorMixin:
    """Product create/edit with sizes (variants) managed on the same page."""

    model = Product
    form_class = ProductForm
    template_name = "cafe/product_form.html"
    success_url = "/products/"

    def get_variant_formset(self):
        kwargs = {"instance": self.object if self.object else Product(), "prefix": "sizes"}
        if self.request.method == "POST":
            kwargs.update(data=self.request.POST)
        kwargs["queryset"] = ProductVariant.objects.filter(product=self.object) if self.object else ProductVariant.objects.none()
        return ProductVariantFormSet(**kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("variant_formset", self.get_variant_formset())
        recipe = []
        if self.object:
            recipe = [
                {"name": line.ingredient.name, "quantity": str(line.quantity.normalize()), "unit": line.ingredient.unit}
                for line in self.object.recipe.select_related("ingredient")
            ]
        context["recipe_lines"] = recipe
        context["times_sold_by_size"] = (
            dict(
                OrderItem.objects.filter(product=self.object)
                .exclude(variant_name="")
                .values_list("variant_name")
                .annotate(total=Sum("quantity"))
            )
            if self.object
            else {}
        )
        return context

    def form_valid(self, form):
        formset = self.get_variant_formset()
        has_sizes = form.cleaned_data.get("has_sizes")
        if has_sizes and not formset.is_valid():
            return self.render_to_response(self.get_context_data(form=form, variant_formset=formset))
        kept = getattr(formset, "kept_forms", []) if has_sizes else []
        if has_sizes and not kept:
            form.add_error("has_sizes", "Add at least one size, or switch sizes off.")
            return self.render_to_response(self.get_context_data(form=form, variant_formset=formset))
        original_object = self.object
        try:
            product = self._save_product(form, formset, has_sizes, kept)
        except Exception as exc:
            # A photo that cannot be stored (for example wrong Cloudinary keys) used
            # to end in a plain "Server Error" page. Show the reason on the form instead.
            if "image" not in form.changed_data:
                raise
            logger.exception("Product photo upload failed")
            self.object = original_object
            reason = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else exc.__class__.__name__
            form.add_error(
                "image",
                f"The photo could not be uploaded ({reason}). Everything else is fine: "
                "save without a photo, or ask the admin to check the photo storage (CLOUDINARY_URL on Render).",
            )
            return self.render_to_response(self.get_context_data(form=form, variant_formset=formset))
        sizes = product.variants.count()
        messages.success(
            self.request,
            f"{product.name} saved" + (f" with {sizes} size{'s' if sizes != 1 else ''}." if sizes else "."),
        )
        if self.request.GET.get("from") == "category":
            return redirect(f"{reverse('categories')}?open={product.category_id}#category{product.category_id}")
        return redirect(self.success_url)

    def _save_product(self, form, formset, has_sizes, kept):
        with transaction.atomic():
            product = form.save(commit=False)
            if has_sizes:
                ordered = sorted(kept, key=lambda f: (f.cleaned_data.get("ORDER") or 0, kept.index(f)))
                default_form = next((f for f in ordered if f.cleaned_data.get("is_default")), None)
                available = [f for f in ordered if f.cleaned_data.get("is_available")]
                default_form = default_form or (available[0] if available else ordered[0])
                product.price = default_form.cleaned_data["price"]
            product.save()
            self.object = product
            if has_sizes:
                formset.instance = product
                for position, variant_form in enumerate(ordered):
                    variant = variant_form.save(commit=False)
                    variant.product = product
                    variant.name = variant.name.strip()
                    variant.sort_order = position
                    variant.is_default = variant_form is default_form
                    variant.save()
                for variant_form in formset.deleted_forms:
                    if variant_form.instance.pk:
                        variant_form.instance.delete()
                for variant_form in formset.forms:
                    if variant_form not in kept and variant_form not in formset.deleted_forms and variant_form.instance.pk:
                        variant_form.instance.delete()
            else:
                ProductVariant.objects.filter(product=product).delete()
        return product


class ProductCreateView(ManagerRequiredMixin, ProductEditorMixin, CreateView):
    extra_context = {"page_title": "Add product"}

    def get_object(self, queryset=None):
        return None


class ProductUpdateView(ManagerRequiredMixin, ProductEditorMixin, UpdateView):
    extra_context = {"page_title": "Edit product"}


class ProductArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        product.is_available = False
        product.save(update_fields=["is_available"])
        messages.success(request, f"{product.name} is no longer available on the POS.")
        return redirect("products")


class ProductQRMenuToggleView(ManagerRequiredMixin, View):
    """Show or hide one item on the table QR menu. The POS is not affected."""

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        product.show_on_qr_menu = request.POST.get("show") == "1"
        product.save(update_fields=["show_on_qr_menu"])
        if product.show_on_qr_menu:
            messages.success(request, f"{product.name} is shown on the QR menu again.")
        else:
            messages.success(request, f"{product.name} is hidden from the QR menu. Staff can still sell it in the POS.")
        return redirect("products")


class ProductDeleteView(ManagerRequiredMixin, View):
    """Delete a product that was never sold. Sold products are kept for order history (archive them)."""

    def post(self, request, pk):
        product = get_object_or_404(Product, pk=pk)
        sold = product.order_items.count()
        if sold:
            messages.error(
                request,
                f"{product.name} can't be deleted because it appears on {sold} past order item"
                f"{'s' if sold != 1 else ''}. Use Archive to hide it from the POS instead.",
            )
            return redirect("products")
        name = product.name
        try:
            with transaction.atomic():
                product.delete()
        except ProtectedError:
            messages.error(request, f"{name} is used by other records and can't be deleted. Archive it instead.")
        else:
            messages.success(request, f"{name} was deleted.")
        return redirect("products")


class SavedMessageMixin:
    """After an add or edit form is saved, tell the user what happened."""

    def saved_name(self, obj):
        for attr in ("display_name", "name", "title", "description"):
            value = getattr(obj, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()[:60]
        return str(obj)[:60]

    def form_valid(self, form):
        adding = getattr(self, "object", None) is None or not getattr(self.object, "pk", None)
        response = super().form_valid(form)
        label = self.model._meta.verbose_name.capitalize()
        name = self.saved_name(self.object)
        verb = "added" if adding else "saved"
        messages.success(self.request, f"{label} “{name}” {verb}." if name else f"{label} {verb}.")
        return response


class SafeDeleteView(View):
    """Delete a record only when nothing else refers to it.

    Anything linked to sales, stock, payroll or loyalty history is kept, and the
    message tells staff to archive it instead. Subclasses set ``model``,
    ``success_url_name`` and optionally ``keep_hint`` or ``extra_blockers``.
    """

    model = None
    success_url_name = ""
    keep_hint = "Archive it instead to hide it."
    ignore_relations = ()

    def label(self, obj):
        return str(obj)

    def extra_blockers(self, obj):
        return []

    def blockers(self, obj):
        found = list(self.extra_blockers(obj))
        for relation in obj._meta.related_objects:
            accessor = relation.get_accessor_name()
            if accessor in self.ignore_relations:
                continue
            related = relation.related_model
            manager = related._base_manager if not hasattr(related, "all_objects") else related.all_objects
            if relation.many_to_many:
                count = getattr(obj, accessor).count()
            else:
                count = manager.filter(**{relation.field.name: obj}).count()
            if count:
                name = related._meta.verbose_name if count == 1 else related._meta.verbose_name_plural
                found.append(f"{count} {name}")
        return found

    def post(self, request, pk):
        obj = get_object_or_404(self.model, pk=pk)
        name = self.label(obj)
        blockers = self.blockers(obj)
        if blockers:
            messages.error(
                request, f"{name} can't be deleted because it is linked to {', '.join(blockers)}. {self.keep_hint}"
            )
            return redirect(self.success_url_name)
        try:
            with transaction.atomic():
                obj.delete()
        except ProtectedError:
            messages.error(request, f"{name} is used by other records and can't be deleted. {self.keep_hint}")
        else:
            messages.success(request, f"{name} was deleted.")
        return redirect(self.success_url_name)


class RestoreView(View):
    """Bring an archived record back (sets its active flag again)."""

    model = None
    success_url_name = ""
    flag = "is_active"

    def post(self, request, pk):
        obj = get_object_or_404(self.model, pk=pk)
        setattr(obj, self.flag, True)
        obj.save(update_fields=[self.flag])
        messages.success(request, f"{getattr(obj, 'display_name', obj)} has been restored.")
        return redirect(self.success_url_name)


class CategoryRestoreView(ManagerRequiredMixin, RestoreView):
    model = Category
    success_url_name = "categories"


class TableRestoreView(ManagerRequiredMixin, RestoreView):
    model = CafeTable
    success_url_name = "tables"


class IngredientRestoreView(ManagerRequiredMixin, RestoreView):
    model = Ingredient
    success_url_name = "inventory"


class SupplierRestoreView(ManagerRequiredMixin, RestoreView):
    model = Supplier
    success_url_name = "inventory"


class CategoryDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Category
    success_url_name = "categories"
    keep_hint = "Move or delete its products first, or archive the category."


class ProductAddonDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = ProductAddon
    success_url_name = "addons"

    def label(self, obj):
        return f"{obj.name} ({obj.product.name})"


class TableDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = CafeTable
    success_url_name = "tables"
    keep_hint = "Tables with past orders are kept for the order history. Archive it instead."

    def label(self, obj):
        return obj.display_name

    def extra_blockers(self, obj):
        return ["a reservation"] if obj.is_reserved else []


class IngredientDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Ingredient
    success_url_name = "inventory"
    keep_hint = "Stock items with history are kept for your stock records. Archive it instead."


class SupplierDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Supplier
    success_url_name = "inventory"
    keep_hint = "Suppliers with purchases are kept for your purchase records. Archive it instead."


class ExpenseDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Expense
    success_url_name = "expenses"
    ignore_relations = ("purchase",)  # the stock purchase itself stays
    keep_hint = "It was recorded by payroll. Reopen or edit the payslip instead."

    def label(self, obj):
        return f"Expense “{obj.description}” ({obj.amount:,.2f})"


class CustomerDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Customer
    success_url_name = "customers"
    keep_hint = "Customers with orders, credit or loyalty history are kept for your records. Edit their details instead."


class ProductAddonListView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/addons.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["addons"] = ProductAddon.objects.select_related("product").order_by("product__name", "name")
        return context


class ProductAddonCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = ProductAddon
    form_class = ProductAddonForm
    template_name = "cafe/form.html"
    success_url = "/addons/"
    extra_context = {"page_title": "Add product option"}


class ProductAddonUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = ProductAddon
    form_class = ProductAddonForm
    template_name = "cafe/form.html"
    success_url = "/addons/"
    extra_context = {"page_title": "Edit product option"}


class ProductAddonArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        addon = get_object_or_404(ProductAddon, pk=pk)
        addon.is_available = False
        addon.save(update_fields=["is_available"])
        messages.success(request, f"{addon.name} is no longer available.")
        return redirect("addons")


class CategoryListView(ManagerRequiredMixin, ListView):
    model = Category
    template_name = "cafe/categories.html"
    context_object_name = "categories"

    def get_queryset(self):
        items = Product.objects.prefetch_related("variants").order_by("-is_available", "name", "pk")
        return Category.objects.prefetch_related(Prefetch("products", queryset=items, to_attr="items"))

    def get_context_data(self, **kwargs):
        # After an item is edited from here, its category opens again.
        return super().get_context_data(open_category=self.request.GET.get("open", ""), **kwargs)


class CategoryCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Category
    form_class = CategoryForm
    template_name = "cafe/form.html"
    success_url = "/categories/"
    extra_context = {"page_title": "Add category"}


class CategoryUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Category
    form_class = CategoryForm
    template_name = "cafe/form.html"
    success_url = "/categories/"
    extra_context = {"page_title": "Edit category"}


class CategoryArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        category.is_active = False
        category.save(update_fields=["is_active"])
        messages.success(request, f"{category.name} has been archived.")
        return redirect("categories")


class OrderListView(TransactionStaffRequiredMixin, ListView):
    model = Order
    template_name = "cafe/orders.html"
    context_object_name = "orders"
    paginate_by = 30

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filter_query = self.request.GET.copy()
        filter_query.pop("order", None)
        filter_query.pop("page", None)
        context["filter_query"] = filter_query.urlencode()
        context["order_tabs"] = self.order_tabs()
        clear_search = filter_query.copy()
        clear_search.pop("q", None)
        context["clear_search_query"] = clear_search.urlencode()
        context["search_term"] = self.request.GET.get("q", "").strip()[:120]
        context["date_filter"] = "today" if self.request.GET.get("date") == "today" else ""
        context["status_choices"] = Order.Status.choices
        role = getattr(getattr(self.request.user, "staffprofile", None), "role", None)
        context["can_record_payment"] = self.request.user.is_superuser or role in {
            "admin",
            "manager",
            "cashier",
        }
        context["can_cancel_items"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_add_items"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_mark_served"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_update_status"] = self.request.user.is_superuser or role in {"admin", "manager"}
        context["can_edit_order"] = self.request.user.is_superuser or role in {"admin", "manager"}
        context["customers"] = (
            Customer.objects.none() if role == StaffProfile.Role.WAITER else Customer.objects.all()
        )
        unpaid_orders = Order.objects.filter(payment__is_settled=False).exclude(status=Order.Status.CANCELLED)
        context["unpaid_count"] = unpaid_orders.count()
        context["unpaid_total"] = unpaid_orders.aggregate(total=Sum("payment__amount"))["total"] or Decimal("0")
        context["open_count"] = Order.objects.filter(status__in=Order.OPEN_STATUSES).count()
        context["today_sales"] = (
            Order.objects.filter(created_at__date=timezone.localdate(), payment__is_settled=True)
            .exclude(status=Order.Status.CANCELLED)
            .aggregate(total=Sum("total"))["total"]
            or Decimal("0")
        ) - refunds_between(timezone.localdate(), timezone.localdate())

        selected_id = self.request.GET.get("order")
        visible_orders = self.get_queryset()
        selected_order = None
        if selected_id and selected_id.isdecimal():
            selected_order = visible_orders.filter(pk=int(selected_id)).first()
        # Phones show the list first, and the bill only after an order is chosen.
        context["order_chosen"] = selected_order is not None
        if selected_order is None:
            selected_order = visible_orders.first()
        context["selected_order"] = selected_order
        context["can_refund_order"] = bool(
            selected_order and context["can_update_status"] and can_refund(selected_order)
        )
        if context["can_refund_order"]:
            refundable_items(selected_order)  # sets refundable_quantity on each item for the buttons
        context["status_steps"] = self.status_steps(selected_order)
        return context

    # Tabs shown above the order queue: (key, label, query parameters).
    TABS = (
        ("all", "All", {}),
        ("active", "Active", {"status": "active"}),
        ("unpaid", "Needs payment", {"payment": "unpaid"}),
        ("paid", "Paid", {"payment": "paid"}),
        ("cancelled", "Cancelled", {"status": "cancelled"}),
    )

    def current_tab(self):
        params = self.request.GET
        for key, _label, query in self.TABS[1:]:
            if all(params.get(name) == value for name, value in query.items()):
                return key
        return "all"

    def order_tabs(self):
        """Tabs with counts; each link keeps the current search and date filter."""
        base = self.filtered_by_search_and_date(Order.objects.all())
        counts = base.aggregate(
            all=Count("pk"),
            active=Count("pk", filter=Q(status__in=Order.OPEN_STATUSES)),
            unpaid=Count("pk", filter=Q(payment__is_settled=False) & ~Q(status=Order.Status.CANCELLED)),
            paid=Count("pk", filter=Q(payment__is_settled=True) & ~Q(status=Order.Status.CANCELLED)),
            cancelled=Count("pk", filter=Q(status=Order.Status.CANCELLED)),
        )
        current = self.current_tab()
        tabs = []
        for key, label, query in self.TABS:
            params = self.request.GET.copy()
            for name in ("status", "payment", "order", "page"):
                params.pop(name, None)
            params.update(query)
            tabs.append({"key": key, "label": label, "count": counts[key], "query": params.urlencode(), "selected": key == current})
        return tabs

    @staticmethod
    def status_steps(order):
        if order is None or order.status == Order.Status.CANCELLED:
            return []
        flow = [Order.Status.PENDING, Order.Status.PREPARING, Order.Status.READY, Order.Status.COMPLETED]
        position = flow.index(order.status)
        return [
            {
                "label": Order.Status(status).label,
                "state": "done" if index < position else "current" if index == position else "todo",
            }
            for index, status in enumerate(flow)
        ]

    def filtered_by_search_and_date(self, queryset):
        if self.request.GET.get("date") == "today":
            queryset = queryset.filter(created_at__date=timezone.localdate())
        search_term = self.request.GET.get("q", "").strip()[:120]
        if search_term:
            search_filter = (
                Q(number__icontains=search_term)
                | Q(customer__name__icontains=search_term)
                | Q(customer__phone__icontains=search_term)
                | Q(table__name__icontains=search_term)
            )
            if search_term.isdecimal():
                search_filter |= Q(table__number=int(search_term))
            queryset = queryset.filter(search_filter)
        return queryset

    def get_queryset(self):
        queryset = (
            Order.objects.select_related("table", "customer", "staff", "payment")
            .prefetch_related("items__addons")
            .order_by("-created_at")
        )
        status = self.request.GET.get("status")
        if status == "active":
            queryset = queryset.filter(status__in=Order.OPEN_STATUSES)
        elif status in Order.Status.values:
            queryset = queryset.filter(status=status)
        payment_status = self.request.GET.get("payment")
        if payment_status == "unpaid":
            queryset = queryset.filter(payment__is_settled=False).exclude(status=Order.Status.CANCELLED)
        elif payment_status == "paid":
            queryset = queryset.filter(payment__is_settled=True).exclude(status=Order.Status.CANCELLED)
        return self.filtered_by_search_and_date(queryset)


class OrderDetailView(TransactionStaffRequiredMixin, DetailView):
    model = Order
    template_name = "cafe/order_detail.html"
    context_object_name = "order"

    def get_queryset(self):
        return Order.objects.select_related("table", "customer", "staff", "payment").prefetch_related(
            "items__addons"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role = getattr(getattr(self.request.user, "staffprofile", None), "role", None)
        context["can_record_payment"] = self.request.user.is_superuser or role in {
            "admin",
            "manager",
            "cashier",
        }
        context["can_cancel_items"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_add_items"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_mark_served"] = self.request.user.is_superuser or role in {"admin", "manager", "cashier", "waiter"}
        context["can_update_status"] = self.request.user.is_superuser or role in {"admin", "manager"}
        context["can_edit_order"] = self.request.user.is_superuser or role in {"admin", "manager"}
        context["customers"] = Customer.objects.all()
        context["can_refund_order"] = (self.request.user.is_superuser or role in {"admin", "manager"}) and can_refund(
            self.object
        )
        if context["can_refund_order"]:
            refundable_items(self.object)  # sets refundable_quantity on each item for the buttons
        return context


class OrderEditView(ManagerRequiredMixin, UpdateView):
    model = Order
    form_class = OrderDetailsEditForm
    template_name = "cafe/form.html"
    extra_context = {"page_title": "Edit order details"}

    def get_queryset(self):
        return Order.objects.select_related("payment")

    def can_edit_order(self, order):
        return order.status == Order.Status.PENDING and not order.payment.is_settled

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit_order(self.object):
            messages.error(request, "Only unpaid pending orders can be edited.")
            return redirect("order-detail", pk=self.object.pk)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit_order(self.object):
            messages.error(request, "Only unpaid pending orders can be edited.")
            return redirect("order-detail", pk=self.object.pk)
        return super().post(request, *args, **kwargs)

    @transaction.atomic
    def form_valid(self, form):
        order = Order.objects.select_for_update(of=("self",)).select_related("payment").get(pk=self.object.pk)
        if not self.can_edit_order(order):
            form.add_error(None, "Only unpaid pending orders can be edited.")
            self.object = order
            return self.form_invalid(form)
        order_type = form.cleaned_data["order_type"]
        table = form.cleaned_data.get("table")
        if order_type == Order.Type.DINE_IN:
            if not table:
                form.add_error("table", "Choose a table for dine-in orders.")
                self.object = order
                return self.form_invalid(form)
            table = get_object_or_404(CafeTable.objects.select_for_update(), pk=table.pk, is_active=True)
            if table.orders.filter(status__in=Order.OPEN_STATUSES).exclude(pk=order.pk).exists():
                form.add_error("table", "That table already has an active order.")
                self.object = order
                return self.form_invalid(form)
        else:
            table = None
        order.order_type = order_type
        order.table = table
        order.customer = form.cleaned_data.get("customer")
        order.notes = form.cleaned_data.get("notes", "")
        order.save(update_fields=["order_type", "table", "customer", "notes"])
        if table and table.is_reserved:
            table.is_reserved = False
            table.save(update_fields=["is_reserved"])
        messages.success(self.request, f"Order {order.number} updated.")
        return redirect("order-detail", pk=order.pk)


class TableListView(TransactionStaffRequiredMixin, ListView):
    model = CafeTable
    template_name = "cafe/tables.html"
    context_object_name = "tables"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["archived_tables"] = CafeTable.objects.filter(is_active=False)
        states = Counter(
            "occupied" if table.active_order else "reserved" if table.is_reserved else "available"
            for table in context["tables"]
        )
        context["table_states"] = [
            (key, label, states[key])
            for key, label in (("occupied", "Occupied"), ("reserved", "Reserved"), ("available", "Available"))
        ]
        context["table_areas"] = sorted({table.area for table in context["tables"] if table.area})
        context["orders_today"] = (
            Order.objects.filter(created_at__date=timezone.localdate()).exclude(status=Order.Status.CANCELLED).count()
        )
        return context

    def get_queryset(self):
        active_orders = Order.objects.filter(status__in=Order.OPEN_STATUSES).select_related("table")
        return CafeTable.objects.filter(is_active=True).prefetch_related(
            Prefetch("orders", queryset=active_orders, to_attr="active_orders")
        )


def qr_code_svg(url):
    code = qrcode.QRCode(version=None, box_size=8, border=2)
    code.add_data(url)
    code.make(fit=True)
    output = BytesIO()
    code.make_image(image_factory=SvgPathImage).save(output)
    return output.getvalue()


class TableQRCodeView(TransactionStaffRequiredMixin, View):
    def get(self, request, token):
        table = get_object_or_404(CafeTable.objects.filter(is_active=True), qr_token=token)
        menu_url = request.build_absolute_uri(reverse("qr-menu", kwargs={"token": table.qr_token}))
        response = HttpResponse(qr_code_svg(menu_url), content_type="image/svg+xml")
        response["Cache-Control"] = "private, no-store"
        return response


class QRGuestOrderView(View):
    template_name = "cafe/qr_guest_order.html"

    @staticmethod
    def get_table(token):
        table = CafeTable.all_objects.select_related("restaurant").filter(
            qr_token=token,
            is_active=True,
            restaurant__is_active=True,
        ).first()
        if not table:
            raise Http404("This table's menu is unavailable.")
        return table

    def render_menu(self, request, table, *, error="", initial_cart=None, initial_notes=""):
        with restaurant_context(table.restaurant_id):
            addon_options = Prefetch(
                "addons",
                queryset=ProductAddon.objects.filter(is_available=True),
            )
            products = (
                Product.objects.filter(is_available=True, show_on_qr_menu=True)
                .filter(Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0))
                .prefetch_related(addon_options, "variants")
            )
            categories = (
                Category.objects.filter(
                    is_active=True,
                    products__is_available=True,
                    products__show_on_qr_menu=True,
                )
                .filter(
                    Q(products__stock_quantity__isnull=True)
                    | Q(products__stock_quantity__gt=0)
                )
                .distinct()
                .prefetch_related(Prefetch("products", queryset=products, to_attr="menu_products"))
            )
            return render(
                request,
                self.template_name,
                {
                    "table": table,
                    "cafe_settings": CafeSettings.current(),
                    "categories": categories,
                    "error_message": error,
                    "initial_cart": initial_cart or [],
                    "initial_notes": initial_notes,
                },
            )

    def get(self, request, token):
        return self.render_menu(request, self.get_table(token))

    @staticmethod
    def _product_id(row):
        try:
            return int(row["product_id"])
        except (KeyError, TypeError, ValueError):
            return None  # create_order_for_later_payment reports malformed rows

    @classmethod
    def hidden_items_in(cls, table, cart):
        """{product id: name} for basket items the cafe keeps off the QR menu."""
        if not isinstance(cart, list):
            return {}
        product_ids = {cls._product_id(row) for row in cart} - {None}
        if not product_ids:
            return {}
        with restaurant_context(table.restaurant_id):
            return dict(
                Product.objects.filter(pk__in=product_ids, show_on_qr_menu=False)
                .order_by("name")
                .values_list("pk", "name")
            )

    def post(self, request, token):
        table = self.get_table(token)
        if _rate_limited(request, "qr-order", 30):
            return HttpResponse("Too many orders from this connection. Please ask a staff member for help.", status=429)

        notes = request.POST.get("notes", "").strip()
        try:
            cart = json.loads(request.POST.get("items", ""))
        except (json.JSONDecodeError, TypeError):
            return self.render_menu(
                request,
                table,
                error="Your basket could not be read. Please try again.",
                initial_notes=notes,
            )

        if len(notes) > 450:
            return self.render_menu(
                request,
                table,
                error="Order notes must be 450 characters or fewer.",
                initial_cart=cart if isinstance(cart, list) else [],
                initial_notes=notes,
            )

        order_notes = "QR guest order" + (f": {notes}" if notes else "")
        hidden = self.hidden_items_in(table, cart)
        if hidden:
            names = ", ".join(hidden.values())
            return self.render_menu(
                request,
                table,
                error=f"{names} can't be ordered from the QR menu, so we took it out of your basket. Please ask your server.",
                initial_cart=[row for row in cart if self._product_id(row) not in hidden],
                initial_notes=notes,
            )
        try:
            with restaurant_context(table.restaurant_id):
                order = create_order_for_later_payment(
                    cart=cart,
                    order_type=Order.Type.DINE_IN,
                    discount="0",
                    notes=order_notes,
                    staff=None,
                    table_id=table.pk,
                    allow_active_table_orders=True,
                )
        except ValidationError as exc:
            return self.render_menu(
                request,
                table,
                error=" ".join(exc.messages),
                initial_cart=cart if isinstance(cart, list) else [],
                initial_notes=notes,
            )

        messages.success(
            request,
            f"Order {order.number} has been sent to the kitchen. Please pay your server when you're ready.",
        )
        return redirect("qr-menu", token=table.qr_token)


class QRGuestManifestView(View):
    def get(self, request, token):
        table = QRGuestOrderView.get_table(token)
        with restaurant_context(table.restaurant_id):
            cafe_settings = CafeSettings.current()

        menu_path = reverse("qr-menu", kwargs={"token": table.qr_token})
        response = JsonResponse(
            {
                "id": menu_path,
                "name": cafe_settings.name,
                "short_name": cafe_settings.name[:12] or "Menu",
                "start_url": menu_path,
                "scope": menu_path,
                "display": "standalone",
                "background_color": "#f5f5db",
                "theme_color": "#630132",
                "icons": _pwa_icons(),
            }
        )
        response["Content-Type"] = "application/manifest+json"
        response["Cache-Control"] = "no-cache"
        return response


def _pwa_icons(name="cafe-app"):
    static_root = settings.STATIC_URL.rstrip("/")
    return [
        {
            "src": f"{static_root}/cafe/icons/{name}.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any",
        },
        {
            "src": f"{static_root}/cafe/icons/{name}-192.png",
            "sizes": "192x192",
            "type": "image/png",
        },
        {
            "src": f"{static_root}/cafe/icons/{name}-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "any maskable",
        },
    ]


class POSManifestView(View):
    def get(self, request):
        start_url = reverse("dashboard")
        response = JsonResponse(
            {
                "id": start_url,
                "name": "Bmestro POS",
                "short_name": "Bmestro POS",
                "start_url": start_url,
                "scope": "/",
                "display": "standalone",
                "background_color": "#ffffff",
                "theme_color": "#003bdd",
                "orientation": "any",
                "description": "Point of sale, orders, kitchen and billing for your cafe.",
                "icons": _pwa_icons("bmestro-app"),
                "shortcuts": [
                    {"name": "New order", "short_name": "POS", "url": reverse("pos")},
                    {"name": "Orders & billing", "short_name": "Orders", "url": reverse("orders")},
                    {"name": "Kitchen display", "short_name": "Kitchen", "url": reverse("kitchen")},
                ],
            }
        )
        response["Content-Type"] = "application/manifest+json"
        response["Cache-Control"] = "no-cache"
        return response


class QRGuestServiceWorkerView(View):
    def get(self, request, token):
        QRGuestOrderView.get_table(token)
        worker_path = finders.find("cafe/customer-service-worker.js")
        if not worker_path:
            raise Http404("The customer menu service worker is unavailable.")
        response = FileResponse(
            open(worker_path, "rb"),
            content_type="application/javascript",
        )
        response["Cache-Control"] = "no-cache"
        return response


class POSServiceWorkerView(View):
    def get(self, request):
        worker_path = finders.find("cafe/pos-service-worker.js")
        if not worker_path:
            raise Http404("The POS service worker is unavailable.")
        response = FileResponse(
            open(worker_path, "rb"),
            content_type="application/javascript",
        )
        response["Cache-Control"] = "no-cache"
        response["Service-Worker-Allowed"] = "/"
        return response


class TableCreateView(TransactionStaffRequiredMixin, SavedMessageMixin, CreateView):
    """Waiters and cashiers can add tables too; editing and removing them stays with managers."""

    model = CafeTable
    form_class = TableForm
    template_name = "cafe/form.html"
    success_url = "/tables/"
    extra_context = {"page_title": "Add table"}


class TableUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = CafeTable
    form_class = TableForm
    template_name = "cafe/form.html"
    success_url = "/tables/"
    extra_context = {"page_title": "Edit table"}


class TableArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        table = get_object_or_404(CafeTable, pk=pk)
        if table.orders.filter(status__in=Order.OPEN_STATUSES).exists():
            messages.error(request, "Complete or transfer the table's active order before archiving it.")
            return redirect("tables")
        if table.is_reserved:
            messages.error(request, "Release the reservation before archiving this table.")
            return redirect("tables")
        table.is_active = False
        table.save(update_fields=["is_active"])
        messages.success(request, f"{table.display_name} has been archived.")
        return redirect("tables")


class TableReservationView(CafeRoleRequiredMixin, View):
    allowed_roles = ("admin", "manager", "cashier", "waiter")

    @transaction.atomic
    def post(self, request, pk):
        table = get_object_or_404(CafeTable.objects.select_for_update(), pk=pk, is_active=True)
        action = request.POST.get("action")
        if action == "reserve":
            if table.orders.filter(status__in=Order.OPEN_STATUSES).exists():
                messages.error(request, "An occupied table cannot be reserved.")
                return redirect("tables")
            table.is_reserved = True
        elif action == "release":
            table.is_reserved = False
        else:
            messages.error(request, "Choose a valid table action.")
            return redirect("tables")
        table.save(update_fields=["is_reserved"])
        message = "reserved" if table.is_reserved else "available"
        messages.success(request, f"{table.display_name} is now {message}.")
        return redirect("tables")


class KitchenView(KitchenStaffRequiredMixin, ListView):
    template_name = "cafe/kitchen.html"
    context_object_name = "orders"

    def get_queryset(self):
        # The kitchen board starts fresh every day (cafe's local date) and shows
        # the newest ticket first. Open orders from earlier days stay available
        # on the Orders page.
        return (
            Order.objects.filter(
                status__in=Order.OPEN_STATUSES,
                created_at__date=timezone.localdate(),
            )
            .select_related("table", "customer", "payment")
            .prefetch_related("items__addons")
            .order_by("-created_at", "-pk")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["earlier_open_count"] = Order.objects.filter(
            status__in=Order.OPEN_STATUSES,
            created_at__date__lt=timezone.localdate(),
        ).count()
        return context


def match_words(query, *fields):
    """Every word typed must be in one of the fields, in any order: "momo steam" finds Steam momo."""
    found = Q()
    for word in query.split()[:8]:
        found &= Q(*((f"{field}__icontains", word) for field in fields), _connector=Q.OR)
    return found


class InventoryView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/inventory.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        stock_filter = self.request.GET.get("stock_status", "all")
        if stock_filter not in {"all", "low_stock", "out_of_stock", "in_stock"}:
            stock_filter = "all"

        ingredient_options = Ingredient.objects.all()
        ingredients = ingredient_options
        if stock_filter == "low_stock":
            ingredients = ingredients.filter(
                is_active=True,
                stock__lte=F("reorder_level"),
            )
        elif stock_filter == "out_of_stock":
            ingredients = ingredients.filter(is_active=True, stock__lte=0)
        elif stock_filter == "in_stock":
            ingredients = ingredients.filter(
                is_active=True,
                stock__gt=F("reorder_level"),
            )

        context.update(
            ingredients=ingredients,
            ingredient_options=ingredient_options,
            stock_filter=stock_filter,
            movements=StockMovement.objects.select_related("ingredient", "created_by")[:20],
            recipes=Recipe.objects.select_related("product", "ingredient"),
            suppliers=Supplier.objects.filter(is_active=True),
            archived_suppliers=Supplier.objects.filter(is_active=False),
            purchases=Purchase.objects.select_related("supplier", "ingredient")[:10],
        )
        return context


class IngredientCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Ingredient
    form_class = IngredientForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Add ingredient"}


class IngredientUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Ingredient
    form_class = IngredientForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Edit ingredient"}


class IngredientArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        ingredient = get_object_or_404(Ingredient, pk=pk)
        ingredient.is_active = False
        ingredient.save(update_fields=["is_active"])
        messages.success(request, f"{ingredient.name} has been archived.")
        return redirect("inventory")


class RecipeCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Recipe
    form_class = RecipeForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Add recipe"}


class RecipeUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Recipe
    form_class = RecipeForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Edit recipe"}


class RecipeDeleteView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        recipe = get_object_or_404(Recipe, pk=pk)
        recipe.delete()
        messages.success(request, "Recipe line removed.")
        return redirect("inventory")


class SupplierCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Supplier
    form_class = SupplierForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Add supplier"}


class SupplierUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Supplier
    form_class = SupplierForm
    template_name = "cafe/form.html"
    success_url = "/inventory/"
    extra_context = {"page_title": "Edit supplier"}


class SupplierArchiveView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        supplier = get_object_or_404(Supplier, pk=pk)
        supplier.is_active = False
        supplier.save(update_fields=["is_active"])
        messages.success(request, f"{supplier.name} has been archived.")
        return redirect("inventory")


class ExpenseListView(ManagerRequiredMixin, ListView):
    model = Expense
    template_name = "cafe/expenses.html"
    context_object_name = "expenses"
    paginate_by = 30

    def get_queryset(self):
        queryset = Expense.objects.select_related("created_by", "supplier")
        if self.request.GET.get("date") == "today":
            queryset = queryset.filter(spent_at=timezone.localdate())
        category = self.request.GET.get("category", "")
        if category:
            queryset = queryset.filter(category=category)
        vendor = self.request.GET.get("vendor", "")
        if vendor.isascii() and vendor.isdigit() and len(vendor) < 19:
            queryset = queryset.filter(supplier_id=int(vendor))
        query = self.request.GET.get("q", "").strip()[:120]
        return queryset.filter(match_words(query, "description", "category", "supplier__name"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["date_filter"] = "today" if self.request.GET.get("date") == "today" else ""
        filter_query = self.request.GET.copy()
        filter_query.pop("page", None)
        context["filter_query"] = filter_query.urlencode()
        context["category_filter"] = self.request.GET.get("category", "")
        context["vendor_filter"] = self.request.GET.get("vendor", "")
        context["search_term"] = self.request.GET.get("q", "").strip()[:120]
        context["is_filtered"] = any(
            context[key] for key in ("date_filter", "category_filter", "vendor_filter", "search_term")
        )
        context["categories"] = Expense.objects.order_by("category").values_list("category", flat=True).distinct()
        context["vendors"] = Supplier.objects.filter(expenses__isnull=False).distinct().order_by("name")
        context["filtered_total"] = self.get_queryset().aggregate(total=Sum("amount"))["total"] or Decimal("0")
        return context


class ExpenseCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Expense
    form_class = ExpenseForm
    template_name = "cafe/form.html"
    success_url = "/expenses/"
    extra_context = {"page_title": "Record expense"}

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        return super().form_valid(form)


class ExpenseUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Expense
    form_class = ExpenseForm
    template_name = "cafe/form.html"
    success_url = "/expenses/"
    extra_context = {"page_title": "Edit expense"}


class CustomerListView(ManagerRequiredMixin, ListView):
    model = Customer
    template_name = "cafe/customers.html"
    context_object_name = "customers"

    def get_queryset(self):
        return Customer.objects.annotate(
            order_count=Count("orders"),
            lifetime_spend=Sum(
                "orders__total",
                filter=~Q(orders__status=Order.Status.CANCELLED),
            ),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["credit_transactions"] = (
            CreditTransaction.objects.select_related("customer", "created_by", "order")
            .order_by("-created_at")[:25]
        )
        return context


class CustomerRecordView(ManagerRequiredMixin, DetailView):
    """Everything about one customer: visits, spending, favourite items, credit and loyalty."""

    model = Customer
    template_name = "cafe/customer_record.html"
    context_object_name = "customer"
    orders_per_page = 25

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator
        from django.db.models import Avg, Max, Min

        from .models import Refund

        context = super().get_context_data(**kwargs)
        customer = self.object
        orders = Order.objects.filter(customer=customer).select_related("payment", "table").prefetch_related("items")
        kept = orders.exclude(status=Order.Status.CANCELLED)
        stats = kept.aggregate(
            count=Count("pk"),
            spend=Sum("total"),
            average=Avg("total"),
            first=Min("created_at"),
            last=Max("created_at"),
            discounts=Sum("discount"),
        )
        refunded = Refund.objects.filter(order__customer=customer).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        order_search = self.request.GET.get("q", "").strip()[:120]
        listed = orders.order_by("-created_at")
        if order_search:
            # A separate lookup, so an order with two matching items is listed once.
            matching = Order.objects.filter(customer=customer)
            for word in order_search.split()[:8]:
                matching = matching.filter(match_words(word, "number", "items__product_name", "items__variant_name"))
            listed = listed.filter(pk__in=matching.values("pk"))
        page = Paginator(listed, self.orders_per_page).get_page(self.request.GET.get("page"))
        favourites = (
            OrderItem.objects.filter(order__customer=customer)
            .exclude(order__status=Order.Status.CANCELLED)
            .values("product_name")
            .annotate(quantity=Sum("quantity"), spent=Sum("line_total"))
            .order_by("-quantity", "product_name")[:6]
        )
        visits_by_type = dict(kept.values_list("order_type").annotate(n=Count("pk")))
        context.update(
            stats={
                "count": stats["count"] or 0,
                "spend": stats["spend"] or Decimal("0"),
                "average": money(stats["average"] or 0),
                "first": stats["first"],
                "last": stats["last"],
                "discounts": stats["discounts"] or Decimal("0"),
                "refunded": refunded,
                "cancelled": orders.filter(status=Order.Status.CANCELLED).count(),
                "open": orders.filter(status__in=Order.OPEN_STATUSES).count(),
            },
            order_page=page,
            order_search=order_search,
            orders_page_list=page.object_list,
            favourites=list(favourites),
            top_quantity=max([row["quantity"] for row in favourites] or [1]),
            visit_types=[
                (label, visits_by_type.get(value, 0)) for value, label in Order.Type.choices if visits_by_type.get(value)
            ],
            credit_transactions=customer.credit_transactions.select_related("order", "created_by")[:30],
            claims=customer.reward_claims.select_related("reward")[:5],
            days_since_last=(timezone.localdate() - timezone.localtime(stats["last"]).date()).days if stats["last"] else None,
            record_url=reverse("customer-record", args=[customer.pk]),
        )
        return context


class CustomerCreateView(ManagerRequiredMixin, SavedMessageMixin, CreateView):
    model = Customer
    form_class = CustomerForm
    template_name = "cafe/form.html"
    success_url = "/customers/"
    extra_context = {"page_title": "Add customer"}


class CustomerUpdateView(ManagerRequiredMixin, SavedMessageMixin, UpdateView):
    model = Customer
    form_class = CustomerForm
    template_name = "cafe/form.html"
    success_url = "/customers/"
    extra_context = {"page_title": "Edit customer"}


class CreditManagementView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/credits.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            creditors=Customer.objects.filter(allows_credit=True).order_by("-credit_balance", "name"),
            credit_outstanding=(
                Customer.objects.filter(allows_credit=True).aggregate(total=Sum("credit_balance"))["total"]
                or Decimal("0")
            ),
            credit_limit=(
                Customer.objects.filter(allows_credit=True).aggregate(total=Sum("credit_limit"))["total"]
                or Decimal("0")
            ),
            credit_transactions=(
                CreditTransaction.objects.select_related("customer", "created_by", "order")
                .order_by("-created_at")[:100]
            ),
        )
        return context


class CustomerCreditLimitView(ManagerRequiredMixin, View):
    """Turn on customer credit, or change the limit, straight from the bill (JSON)."""

    @transaction.atomic
    def post(self, request, pk):
        customer = get_object_or_404(Customer.objects.select_for_update(), pk=pk)
        try:
            limit = Decimal(str(request.POST.get("credit_limit", "")).replace(",", "").strip())
        except (InvalidOperation, ValueError):
            return JsonResponse({"error": "Enter the credit limit as a number."}, status=400)
        if not limit.is_finite() or limit <= 0 or limit > Decimal("99999999.99"):
            return JsonResponse({"error": "The credit limit must be more than zero."}, status=400)
        limit = limit.quantize(Decimal("0.01"))
        if limit < customer.credit_balance:
            return JsonResponse(
                {"error": f"{customer.name} already owes {customer.credit_balance}. The limit can't be lower than that."},
                status=400,
            )
        customer.allows_credit = True
        customer.credit_limit = limit
        customer.save(update_fields=["allows_credit", "credit_limit"])
        return JsonResponse(
            {
                "id": customer.pk,
                "name": customer.name,
                "allows_credit": True,
                "credit_limit": str(customer.credit_limit),
                "credit_balance": str(customer.credit_balance),
                "available_credit": str(customer.available_credit),
            }
        )


class CreditRepaymentView(ManagerRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        customer = get_object_or_404(Customer.objects.select_for_update(), pk=pk)
        try:
            amount = Decimal(request.POST.get("amount", ""))
            method = request.POST.get("method", "cash")
            if (
                not amount.is_finite()
                or amount <= 0
                or amount > Decimal("99999999.99")
                or method not in {"cash", "card", "digital"}
            ):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, "Enter a valid repayment amount and method.")
            return redirect("customers")
        amount = amount.quantize(Decimal("0.01"))
        if customer.credit_balance <= 0:
            messages.info(request, f"{customer.name} has no outstanding credit balance.")
            return redirect("customers")
        if amount > customer.credit_balance:
            messages.error(request, f"The repayment cannot exceed the outstanding balance.")
            return redirect("customers")
        customer.credit_balance = money(customer.credit_balance - amount)
        customer.save(update_fields=["credit_balance"])
        CreditTransaction.objects.create(
            customer=customer,
            kind=CreditTransaction.Kind.PAYMENT,
            amount=-amount,
            balance_after=customer.credit_balance,
            method=method,
            note=f"Customer credit repayment received",
            created_by=request.user,
        )
        messages.success(request, f"{customer.name} repaid {cafe_currency(request)} {amount:.2f}.")
        next_url = request.POST.get("next", "")
        if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("credits")


class CreditAdjustmentView(ManagerRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        customer = get_object_or_404(Customer.objects.select_for_update(), pk=pk)
        try:
            amount = Decimal(request.POST.get("amount", ""))
            note = request.POST.get("note", "").strip()[:255]
            if not amount.is_finite() or amount == 0 or abs(amount) > Decimal("99999999.99"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, "Enter a non-zero valid adjustment amount.")
            return redirect("credits")
        amount = amount.quantize(Decimal("0.01"))
        new_balance = money(customer.credit_balance + amount)
        if new_balance < 0:
            messages.error(request, "Credit balance cannot be adjusted below zero.")
            return redirect("credits")
        if amount > 0 and new_balance > customer.credit_limit:
            messages.error(request, "Credit adjustment would exceed the customer's credit limit.")
            return redirect("credits")
        customer.credit_balance = new_balance
        customer.save(update_fields=["credit_balance"])
        CreditTransaction.objects.create(
            customer=customer,
            kind=CreditTransaction.Kind.ADJUSTMENT,
            amount=amount,
            balance_after=new_balance,
            note=note or "Manual credit balance adjustment",
            created_by=request.user,
        )
        messages.success(request, f"{customer.name}'s credit balance was adjusted.")
        return redirect("credits")


def cafe_currency(request):
    return CafeSettings.current().currency


class SettingsView(ManagerRequiredMixin, UpdateView):
    model = CafeSettings
    form_class = CafeSettingsForm
    template_name = "cafe/form.html"
    success_url = "/settings/"
    extra_context = {"page_title": "Cafe settings"}

    def get_object(self, queryset=None):
        return CafeSettings.objects.first() or CafeSettings.objects.create()

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, "Settings saved.")
        return response


class DailyCashClosingView(CafeRoleRequiredMixin, View):
    allowed_roles = ("admin", "manager", "cashier")
    template_name = "cafe/cash_closing.html"

    def get_context_data(self, form=None):
        today = timezone.localdate()
        closing = DailyCashClosing.objects.filter(business_date=today).first()
        if form is None:
            initial = {}
            if closing:
                initial = {
                    "opening_cash": closing.opening_cash,
                    "cash_paid_out": closing.cash_paid_out,
                    "actual_cash": closing.actual_cash,
                    "note": closing.note,
                }
            form = DailyCashClosingForm(initial=initial)
        cash_sales = cash_sales_for_date(today)
        cash_credit_repayments = cash_credit_repayments_for_date(today)
        cash_inflows = cash_sales + cash_credit_repayments
        actual_value = form["actual_cash"].value()
        has_actual_cash = actual_value not in (None, "")
        try:
            opening_cash = Decimal(form["opening_cash"].value() or "0")
            cash_paid_out = Decimal(form["cash_paid_out"].value() or "0")
            actual_cash = Decimal(actual_value or "0")
        except (InvalidOperation, TypeError, ValueError):
            opening_cash = cash_paid_out = actual_cash = Decimal("0")
        expected_cash = opening_cash + cash_inflows - cash_paid_out
        return {
            "business_date": today,
            "cash_sales": cash_sales,
            "cash_credit_repayments": cash_credit_repayments,
            "cash_inflows": cash_inflows,
            "expected_cash": expected_cash,
            "variance_preview": actual_cash - expected_cash if has_actual_cash else None,
            "has_actual_cash": has_actual_cash,
            "form": form,
            "closing": closing,
            "closing_is_stale": bool(
                closing
                and (
                    closing.cash_sales != cash_sales
                    or closing.cash_credit_repayments != cash_credit_repayments
                )
            ),
            "closing_history": DailyCashClosing.objects.select_related("closed_by")[:30],
        }

    def get(self, request):
        return render(request, self.template_name, self.get_context_data())

    def post(self, request):
        form = DailyCashClosingForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, self.get_context_data(form), status=400)
        try:
            closing = record_daily_cash_closing(
                business_date=timezone.localdate(),
                opening_cash=form.cleaned_data["opening_cash"],
                cash_paid_out=form.cleaned_data["cash_paid_out"],
                actual_cash=form.cleaned_data["actual_cash"],
                note=form.cleaned_data["note"],
                staff=request.user,
            )
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
            return render(request, self.template_name, self.get_context_data(form), status=400)
        messages.success(
            request,
            f"Cash closing saved. Expected {CafeSettings.current().currency} "
            f"{closing.expected_cash:.2f}; variance {CafeSettings.current().currency} "
            f"{closing.variance:+.2f}.",
        )
        return redirect("cash-closing")


REPORT_PRESETS = [
    ("today", "Today"),
    ("yesterday", "Yesterday"),
    ("week", "This week"),
    ("last7", "Last 7 days"),
    ("month", "This month"),
    ("last_month", "Last month"),
    ("last30", "Last 30 days"),
]
REPORT_MAX_DAYS = 366


def _parse_report_date(value):
    from datetime import date

    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def report_range(params, today):
    """Work out the report period from the query string.

    Returns (period, start, end, note). ``note`` explains any change made to
    what was asked for (bad date, future date, range too long).
    """
    period = params.get("period") or ""
    raw_from, raw_to = params.get("from", ""), params.get("to", "")
    if not period and (raw_from or raw_to):
        period = "custom"
    note = ""
    if period == "custom":
        start, end = _parse_report_date(raw_from), _parse_report_date(raw_to)
        if (raw_from and not start) or (raw_to and not end) or not (start or end):
            return "today", today, today, "That date could not be read, so today is shown. Use the date boxes to pick a day."
        start = start or end
        end = end or start
        if start > end:
            start, end = end, start
        if end > today:
            end = today
            note = "Reports can't show the future, so the range ends today."
        if start > today:
            start = today
        if (end - start).days + 1 > REPORT_MAX_DAYS:
            start = end - timedelta(days=REPORT_MAX_DAYS - 1)
            note = "Reports cover up to one year at a time, so the last 12 months of your range are shown."
        return "custom", start, end, note
    if period == "yesterday":
        day = today - timedelta(days=1)
        return period, day, day, note
    if period == "week":
        return period, today - timedelta(days=today.weekday()), today, note
    if period == "last7":
        return period, today - timedelta(days=6), today, note
    if period == "month":
        return period, today.replace(day=1), today, note
    if period == "last_month":
        last_day = today.replace(day=1) - timedelta(days=1)
        return period, last_day.replace(day=1), last_day, note
    if period == "last30":
        return period, today - timedelta(days=29), today, note
    return "today", today, today, note


def _report_orders(start, end):
    return Order.objects.filter(created_at__date__gte=start, created_at__date__lte=end).exclude(status=Order.Status.CANCELLED)


def _report_totals(start, end):
    orders = _report_orders(start, end)
    settled = orders.filter(payment__is_settled=True).aggregate(total=Sum("total"), count=Count("id"))
    gross = settled["total"] or Decimal("0")
    refunds = refunds_between(start, end)
    return {
        "orders": orders,
        "order_count": orders.count(),
        "paid_count": settled["count"] or 0,
        "gross_revenue": gross,
        "refunds_total": refunds,
        "revenue": gross - refunds,
    }


def _percent_change(now, before):
    if not before:
        return None
    return round((Decimal(now) - Decimal(before)) * 100 / abs(Decimal(before)))


def _daily_breakdown(start, end, orders):
    from django.db.models.functions import TruncDate

    from .models import Refund

    by_day = {}
    for row in orders.annotate(day=TruncDate("created_at")).values("day").annotate(count=Count("id")):
        by_day.setdefault(row["day"], {})["orders"] = row["count"]
    settled = orders.filter(payment__is_settled=True).annotate(day=TruncDate("created_at")).values("day").annotate(total=Sum("total"))
    for row in settled:
        by_day.setdefault(row["day"], {})["gross"] = row["total"] or Decimal("0")
    refunds = (
        Refund.objects.filter(created_at__date__gte=start, created_at__date__lte=end)
        .annotate(day=TruncDate("created_at")).values("day").annotate(total=Sum("amount"))
    )
    for row in refunds:
        by_day.setdefault(row["day"], {})["refunds"] = row["total"] or Decimal("0")
    for row in Expense.objects.filter(spent_at__gte=start, spent_at__lte=end).values("spent_at").annotate(total=Sum("amount")):
        by_day.setdefault(row["spent_at"], {})["expenses"] = row["total"] or Decimal("0")

    days = []
    day = end
    while day >= start:
        values = by_day.get(day, {})
        revenue = values.get("gross", Decimal("0")) - values.get("refunds", Decimal("0"))
        expenses = values.get("expenses", Decimal("0"))
        days.append({
            "date": day,
            "orders": values.get("orders", 0),
            "revenue": revenue,
            "expenses": expenses,
            "profit": revenue - expenses,
        })
        day -= timedelta(days=1)
    best = max((row["revenue"] for row in days), default=Decimal("0"))
    for row in days:
        row["bar"] = int(row["revenue"] * 100 / best) if best > 0 and row["revenue"] > 0 else 0
    return days


class ReportsView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/reports.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        period, start, end, note = report_range(self.request.GET, today)
        totals = _report_totals(start, end)
        orders = totals["orders"]
        days = (end - start).days + 1
        previous_end = start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=days - 1)
        previous = _report_totals(previous_start, previous_end)
        context.update(
            period=period,
            presets=REPORT_PRESETS,
            range_note=note,
            start_date=start,
            end_date=end,
            today=today,
            day_count=days,
            order_count=totals["order_count"],
            gross_revenue=totals["gross_revenue"],
            refunds_total=totals["refunds_total"],
            expenses=Expense.objects.filter(spent_at__gte=start, spent_at__lte=end).aggregate(total=Sum("amount"))["total"] or Decimal("0"),
            expense_types=(
                Expense.objects.filter(spent_at__gte=start, spent_at__lte=end)
                .order_by()
                .values("category")
                .annotate(total=Sum("amount"), count=Count("id"))
                .order_by("-total", "category")
            ),
            best_sellers=(
                Product.objects.filter(order_items__order__in=orders)
                .annotate(units=Sum("order_items__quantity"))
                .order_by("-units", "name")[:10]
            ),
            payments=payment_method_totals(Payment.objects.filter(order__in=orders)),
            inventory=Ingredient.objects.filter(is_active=True),
            credit_outstanding=Customer.objects.aggregate(total=Sum("credit_balance"))["total"] or Decimal("0"),
            previous_start=previous_start,
            previous_end=previous_end,
            revenue_change=_percent_change(totals["revenue"], previous["revenue"]),
            orders_change=_percent_change(totals["order_count"], previous["order_count"]),
            daily=_daily_breakdown(start, end, orders) if days > 1 else [],
        )
        context["revenue"] = context["gross_revenue"] - context["refunds_total"]
        context["estimated_profit"] = context["revenue"] - context["expenses"]
        context["paid_count"] = totals["paid_count"]
        context["average_order"] = (context["gross_revenue"] / totals["paid_count"]) if totals["paid_count"] else Decimal("0")
        return context


def receipt(request, pk):
    if not request.user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())
    if not request.user.is_superuser:
        role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        if role not in TransactionStaffRequiredMixin.allowed_roles:
            raise PermissionDenied
    return render(request, "cafe/receipt.html", _receipt_context(pk))


def _receipt_context(pk):
    order = get_object_or_404(
        Order.objects.select_related("payment", "table", "customer", "staff").prefetch_related("items__addons", "refunds"),
        pk=pk,
    )
    cafe_settings = CafeSettings.current()
    return {
        "order": order,
        "cafe_settings": cafe_settings,
        "paper_mm": cafe_settings.receipt_paper_width or CafeSettings.PaperWidth.MM80,
        "loyalty_rules": loyalty.get_settings(),
        "reward_redemption": order.reward_redemptions.filter(status="redeemed").first(),
        "unlocked_rewards": loyalty.unlocked_rewards(order.customer) if order.customer_id else [],
    }


@xframe_options_sameorigin
def receipt_print(request, pk):
    """Bare receipt sized for a 58/80 mm thermal printer.

    ``?embed=1`` is used by the hidden print frame (no buttons, prints at once);
    ``?autoprint=1`` opens the print window when the page is opened directly.
    """
    if not request.user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())
    if not request.user.is_superuser:
        role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        if role not in TransactionStaffRequiredMixin.allowed_roles:
            raise PermissionDenied
    context = _receipt_context(pk)
    embedded = request.GET.get("embed") == "1"
    context.update({"embedded": embedded, "auto_print": embedded or request.GET.get("autoprint") == "1"})
    return render(request, "cafe/receipt_thermal.html", context)


KOT_ROLES = ("admin", "manager", "cashier", "waiter", "kitchen")


@xframe_options_sameorigin
def kot_print(request, pk):
    """Kitchen order ticket for a thermal printer: items, add-ons and notes, no prices.

    Each real print (``?embed=1``, from the print frame) is counted, so a
    second copy is marked REPRINT and the kitchen does not cook it twice.
    """
    if not request.user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())
    if not request.user.is_superuser:
        role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        if role not in KOT_ROLES:
            raise PermissionDenied
    order = get_object_or_404(
        Order.objects.select_related("table", "staff").prefetch_related("items__addons"), pk=pk
    )
    embedded = request.GET.get("embed") == "1"
    items = list(order.items.all())
    round_number = request.GET.get("round", "")
    added_round = None
    if round_number.isdigit() and int(round_number) > 1:
        round_items = [item for item in items if item.round == int(round_number)]
        if round_items:
            items, added_round = round_items, int(round_number)
    previous_prints = order.kot_print_count
    if embedded and not added_round:
        Order.objects.filter(pk=order.pk).update(kot_print_count=F("kot_print_count") + 1)
    cafe_settings = CafeSettings.current()
    return render(
        request,
        "cafe/kot_thermal.html",
        {
            "order": order,
            "paper_mm": cafe_settings.receipt_paper_width or CafeSettings.PaperWidth.MM80,
            # Each added round is its own ticket, so it is never marked as a reprint of the first.
            "is_reprint": previous_prints > 0 and not added_round,
            "copy_number": previous_prints + 1,
            "item_count": sum(item.quantity for item in items),
            "items": items,
            "added_round": added_round,
            "printed_at": timezone.localtime(),
            "embedded": embedded,
            "auto_print": embedded or request.GET.get("autoprint") == "1",
        },
    )


class CheckoutView(CafeRoleRequiredMixin, View):
    allowed_roles = ("admin", "manager", "cashier")

    def post(self, request):
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValidationError("Checkout data must be an object.")
            order = create_paid_order(
                cart=payload.get("items"),
                order_type=payload.get("order_type", ""),
                payment_method=payload.get("payment_method", ""),
                amount_received=payload.get("amount_received", "0"),
                discount=payload.get("discount", "0"),
                notes=payload.get("notes", ""),
                staff=request.user,
                table_id=payload.get("table_id"),
                customer_id=payload.get("customer_id"),
                loyalty_points_to_redeem=payload.get("loyalty_points_to_redeem", 0),
                allow_partial_credit=payload.get("allow_partial_credit", False),
                stamp_reward=payload.get("stamp_reward") or None,
            )
        except (ValueError, TypeError, ValidationError) as exc:
            message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Invalid checkout request."
            return JsonResponse({"error": message}, status=400)
        return JsonResponse({"order_id": order.pk, "order_number": order.number, "receipt_url": f"/orders/{order.pk}/receipt/"}, status=201)


class CreateOrderView(CafeRoleRequiredMixin, View):
    allowed_roles = ("admin", "manager", "cashier", "waiter")

    def post(self, request):
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValidationError("Order data must be an object.")
            role = getattr(getattr(request.user, "staffprofile", None), "role", None)
            if role == StaffProfile.Role.WAITER:
                if payload.get("customer_id") not in (None, "") or payload.get("stamp_reward") or payload.get(
                    "loyalty_points_to_redeem"
                ):
                    raise PermissionDenied
                try:
                    if Decimal(str(payload.get("discount", "0"))) != 0:
                        raise PermissionDenied
                except InvalidOperation:
                    pass
            order = create_order_for_later_payment(
                cart=payload.get("items"),
                order_type=payload.get("order_type", ""),
                discount=payload.get("discount", "0"),
                notes=payload.get("notes", ""),
                staff=request.user,
                table_id=payload.get("table_id"),
                customer_id=payload.get("customer_id"),
                loyalty_points_to_redeem=payload.get("loyalty_points_to_redeem", 0),
                stamp_reward=payload.get("stamp_reward") or None,
            )
        except (ValueError, TypeError, ValidationError) as exc:
            message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Invalid order request."
            return JsonResponse({"error": message}, status=400)
        if CafeSettings.current().auto_print_kot:
            request.session["auto_print_url"] = reverse("kot-print", args=[order.pk]) + "?embed=1"
        messages.success(request, f"Order {order.number} sent to the kitchen.")
        return JsonResponse(
            {
                "order_id": order.pk,
                "order_number": order.number,
                "order_url": reverse("order-detail", args=[order.pk]),
            },
            status=201,
        )


class OrderPaymentView(CafeRoleRequiredMixin, View):
    allowed_roles = ("admin", "manager", "cashier")

    def post(self, request, pk):
        try:
            order = collect_order_payment(
                order_id=pk,
                payment_method=request.POST.get("payment_method", ""),
                amount_received=request.POST.get("amount_received", "0"),
                customer_id=request.POST.get("customer_id") or None,
                allow_partial_credit=request.POST.get("allow_partial_credit") == "on",
                splits=parse_split_parts(request.POST.getlist("split_method"), request.POST.getlist("split_amount"))
                if request.POST.get("payment_method") == Payment.Method.SPLIT
                else None,
                staff=request.user,
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            earned = []
            if getattr(order, "loyalty_points_awarded_now", 0):
                earned.append(f"{order.loyalty_points_awarded_now} points")
            if getattr(order, "stamps_awarded_now", 0):
                earned.append(f"{order.stamps_awarded_now} stamp{'s' if order.stamps_awarded_now != 1 else ''}")
            suffix = f" {order.customer.name} earned {' and '.join(earned)}." if earned and order.customer else ""
            ready = loyalty.unlocked_rewards(order.customer) if order.customer_id else []
            if ready:
                suffix += f" Reward ready to claim: {', '.join(reward.name for reward in ready)}."
            messages.success(request, f"Payment for order {order.number} recorded.{suffix}")
            if CafeSettings.current().auto_print_receipt:
                request.session["auto_print_url"] = reverse("receipt-print", args=[order.pk]) + "?embed=1"
        next_url = request.POST.get("next", "")
        if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("order-detail", pk=pk)


def _back_to_order(request, order_id):
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("order-detail", pk=order_id)


class OrderItemServedView(CafeRoleRequiredMixin, View):
    """Tick an item as served (or untick it). Answers fetch calls with JSON."""

    allowed_roles = ("admin", "manager", "cashier", "waiter", "kitchen")

    def post(self, request, pk):
        item = get_object_or_404(OrderItem, pk=pk)
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        try:
            item = set_order_item_served(item.pk, request.POST.get("served") == "on")
        except ValidationError as exc:
            if wants_json:
                return JsonResponse({"error": "; ".join(exc.messages)}, status=400)
            messages.error(request, "; ".join(exc.messages))
        else:
            if wants_json:
                return JsonResponse({"served": item.served})
        return _back_to_order(request, item.order_id)


class AddOrderItemsView(CafeRoleRequiredMixin, View):
    """POS "add items" mode: put another round of items on an open, unpaid order."""

    allowed_roles = ("admin", "manager", "cashier", "waiter")

    def post(self, request, pk):
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValidationError("Order data must be an object.")
            order, round_number = add_items_to_order(
                order_id=pk,
                cart=payload.get("items"),
                notes=payload.get("notes", ""),
                staff=request.user,
            )
        except (ValueError, TypeError, ValidationError) as exc:
            message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Invalid order request."
            return JsonResponse({"error": message}, status=400)
        if CafeSettings.current().auto_print_kot:
            request.session["auto_print_url"] = reverse("kot-print", args=[order.pk]) + f"?embed=1&round={round_number}"
        messages.success(
            request,
            f"Added items to {order.display_name} (order {order.short_number}) and sent them to the kitchen. "
            f"New total {cafe_currency(request)} {order.total:.2f}.",
        )
        return JsonResponse(
            {"order_id": order.pk, "order_url": reverse("order-detail", args=[order.pk]), "round": round_number},
            status=201,
        )


class OrderItemCancelView(CafeRoleRequiredMixin, View):
    """Take an item that was not served off an unpaid order (front-of-house staff)."""

    allowed_roles = ("admin", "manager", "cashier", "waiter")

    def post(self, request, pk):
        item = get_object_or_404(OrderItem, pk=pk)
        try:
            order, label = cancel_order_item(item.pk, request.user)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(
                request,
                f"Cancelled {label}. New total {cafe_currency(request)} {order.total:.2f}.",
            )
        return _back_to_order(request, item.order_id)


class OrderDiscountView(CafeRoleRequiredMixin, View):
    """Give, change or remove the discount on an unpaid order from the payment box."""

    allowed_roles = ("admin", "manager", "cashier")

    def post(self, request, pk):
        try:
            percent = request.POST.get("percent")
            # A percentage button ignores whatever is typed in the amount box.
            order = set_order_discount(pk, "0" if percent else request.POST.get("discount", "0"), percent)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            currency = cafe_currency(request)
            given = f"Discount of {currency} {order.manual_discount:.2f} applied." if order.manual_discount else "Discount removed."
            messages.success(request, f"{given} Amount due is now {currency} {order.total:.2f}.")
        return _back_to_order(request, pk)


class StatusUpdateView(KitchenStaffRequiredMixin, View):
    def post(self, request, pk):
        role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        if not (request.user.is_superuser or role in {"admin", "manager", "kitchen"}):
            raise PermissionDenied
        order = get_object_or_404(Order, pk=pk)
        target_status = request.POST.get("status", "")
        if role == "kitchen" and target_status not in {Order.Status.PREPARING, Order.Status.READY}:
            raise PermissionDenied
        try:
            order = change_order_status(order, target_status)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, f"Order {order.number} updated.")
            if order.credit_refund_due:
                messages.warning(
                    request,
                    f"The customer had already repaid {cafe_currency(request)} {order.credit_refund_due:.2f} "
                    f"of this order's credit. Refund it and record it as cash paid out at closing.",
                )
        next_url = request.POST.get("next", "")
        if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("orders")


class StockAdjustmentView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        try:
            adjustment = Decimal(request.POST.get("quantity", ""))
            if (
                not adjustment.is_finite()
                or adjustment == 0
                or abs(adjustment) > Decimal("999999999.999")
                or adjustment != adjustment.quantize(Decimal("0.001"))
            ):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, "Enter a non-zero valid stock adjustment.")
            return redirect("inventory")
        with transaction.atomic():
            ingredient = get_object_or_404(Ingredient.objects.select_for_update(), pk=pk)
            if ingredient.stock + adjustment < 0:
                messages.error(request, "Stock cannot be adjusted below zero.")
                return redirect("inventory")
            if ingredient.stock + adjustment > Decimal("999999999.999"):
                messages.error(request, "The adjusted stock would exceed the supported limit.")
                return redirect("inventory")
            ingredient.stock += adjustment
            ingredient.save(update_fields=["stock"])
            StockMovement.objects.create(
                ingredient=ingredient,
                kind=StockMovement.Kind.ADJUSTMENT,
                quantity=adjustment,
                note=request.POST.get("note", "Manual adjustment")[:255],
                created_by=request.user,
            )
        messages.success(request, f"{ingredient.name} stock updated.")
        return redirect("inventory")


class PurchaseCreateView(ManagerRequiredMixin, View):
    def post(self, request):
        try:
            supplier_id = int(request.POST.get("supplier_id", ""))
            ingredient_id = int(request.POST.get("ingredient_id", ""))
            quantity = Decimal(request.POST.get("quantity", ""))
            cost = Decimal(request.POST.get("unit_cost", ""))
            if (
                not quantity.is_finite()
                or not cost.is_finite()
                or quantity <= 0
                or quantity > Decimal("999999999.999")
                or quantity != quantity.quantize(Decimal("0.001"))
                or cost < 0
                or cost > Decimal("99999999.99")
                or cost != cost.quantize(Decimal("0.01"))
            ):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            messages.error(request, "Enter valid purchase details.")
            return redirect("inventory")
        total = money(quantity * cost)
        add_expense = request.POST.get("add_expense") == "on" and total > 0
        if add_expense and total > Decimal("99999999.99"):
            messages.error(request, "This purchase total is too large to add to expenses.")
            return redirect("inventory")
        with transaction.atomic():
            supplier = get_object_or_404(Supplier, pk=supplier_id, is_active=True)
            ingredient = get_object_or_404(Ingredient.objects.select_for_update(), pk=ingredient_id, is_active=True)
            if ingredient.stock + quantity > Decimal("999999999.999"):
                messages.error(request, "The purchase would exceed the supported stock limit.")
                return redirect("inventory")
            purchase = Purchase.objects.create(
                supplier=supplier,
                ingredient=ingredient,
                quantity=quantity,
                unit_cost=cost,
                confirmed_at=timezone.now(),
            )
            if add_expense:
                purchase.expense = Expense.objects.create(
                    category=Expense.STOCK_CATEGORY,
                    description=f"{ingredient.name} · {quantity.normalize():f} {ingredient.unit}",
                    amount=total,
                    supplier=supplier,
                    created_by=request.user,
                )
                purchase.save(update_fields=["expense"])
            ingredient.stock += quantity
            ingredient.unit_cost = cost
            ingredient.save(update_fields=["stock", "unit_cost"])
            StockMovement.objects.create(
                ingredient=ingredient,
                kind=StockMovement.Kind.PURCHASE,
                quantity=quantity,
                note=f"Purchase #{purchase.pk} · {supplier.name}",
                created_by=request.user,
            )
        messages.success(
            request,
            f"Purchase recorded, stock updated and {total:,.2f} added to expenses."
            if add_expense
            else "Purchase recorded and stock updated.",
        )
        return redirect("inventory")


class TableTransferView(TransactionStaffRequiredMixin, View):
    """Move an open dine-in order to a free table (any front-of-house staff)."""

    @transaction.atomic
    def post(self, request, pk):
        order = get_object_or_404(
            Order.objects.select_for_update(),
            pk=pk,
            order_type=Order.Type.DINE_IN,
            status__in=Order.OPEN_STATUSES,
        )
        try:
            table_id = int(request.POST.get("table_id", ""))
        except (TypeError, ValueError):
            messages.error(request, "Choose a valid table.")
            return redirect("tables")
        table = get_object_or_404(CafeTable.objects.select_for_update(), pk=table_id, is_active=True)
        if table.is_reserved:
            messages.error(request, "The selected table is reserved.")
        elif table.orders.filter(status__in=Order.OPEN_STATUSES).exclude(pk=order.pk).exists():
            messages.error(request, "The selected table is already occupied.")
        else:
            order.table = table
            order.save(update_fields=["table"])
            messages.success(request, f"Order {order.number} moved to {table}.")
        return redirect("tables")
