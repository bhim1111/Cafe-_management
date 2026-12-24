"""HR (employee records) and basic monthly payroll."""

from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views import View
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView

from .forms import EmployeeForm, PayslipForm
from .models import Employee, Payslip
from .payroll import (
    base_pay_for,
    generate_payslips,
    mark_payslip_paid,
    month_start,
    next_month,
    parse_month,
    refresh_from_attendance,
    undo_payslip_payment,
    update_net_pay,
)
from .views import ManagerRequiredMixin, SafeDeleteView


def _payroll_url(start):
    return f"{reverse('payroll')}?month={start:%Y-%m}"


class EmployeeListView(ManagerRequiredMixin, ListView):
    model = Employee
    template_name = "cafe/hr_employees.html"
    context_object_name = "employees"

    def get_queryset(self):
        queryset = Employee.objects.select_related("user")
        if self.request.GET.get("show") != "all":
            queryset = queryset.filter(is_active=True)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        current = month_start()
        everyone = Employee.objects.all()
        counts = everyone.aggregate(
            active=Count("pk", filter=Q(is_active=True)),
            former=Count("pk", filter=Q(is_active=False)),
            monthly_cost=Sum("pay_rate", filter=Q(is_active=True, pay_type=Employee.PayType.MONTHLY)),
        )
        context.update(
            show_all=self.request.GET.get("show") == "all",
            active_count=counts["active"],
            former_count=counts["former"],
            monthly_salaries=counts["monthly_cost"] or Decimal("0"),
            current_month=current,
            paid_this_month=set(
                Payslip.objects.filter(period_start=current, status=Payslip.Status.PAID).values_list(
                    "employee_id", flat=True
                )
            ),
        )
        return context


class EmployeeCreateView(ManagerRequiredMixin, CreateView):
    model = Employee
    form_class = EmployeeForm
    template_name = "cafe/form.html"
    extra_context = {"page_title": "Add employee"}

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f"{self.object.full_name} added to HR.")
        return response

    def get_success_url(self):
        return reverse("hr")


class EmployeeUpdateView(ManagerRequiredMixin, UpdateView):
    model = Employee
    form_class = EmployeeForm
    template_name = "cafe/form.html"
    extra_context = {"page_title": "Edit employee"}

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(
            self.request,
            f"{self.object.full_name} updated. Draft payslips use the new pay rate after you recalculate them.",
        )
        return response

    def get_success_url(self):
        return reverse("hr")


class PayrollView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/payroll.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        start = parse_month(self.request.GET.get("month"))
        previous = parse_month(f"{start.year - (start.month == 1)}-{(start.month - 2) % 12 + 1}")
        payslips = list(Payslip.objects.filter(period_start=start).select_related("employee", "paid_by"))
        totals = {
            "gross": sum((slip.gross_pay for slip in payslips), Decimal("0")),
            "deductions": sum((slip.deductions for slip in payslips), Decimal("0")),
            "net": sum((slip.net_pay for slip in payslips), Decimal("0")),
            "paid": sum((slip.net_pay for slip in payslips if slip.is_paid), Decimal("0")),
        }
        totals["unpaid"] = totals["net"] - totals["paid"]
        context.update(
            month=start,
            month_value=f"{start:%Y-%m}",
            previous_month=f"{previous:%Y-%m}",
            next_month=f"{next_month(start):%Y-%m}",
            is_current_or_past=start <= month_start(),
            payslips=payslips,
            totals=totals,
            draft_count=sum(1 for slip in payslips if not slip.is_paid),
            missing_employees=Employee.objects.filter(is_active=True, joined_on__lt=next_month(start)).exclude(
                pk__in=[slip.employee_id for slip in payslips]
            ),
            payment_methods=Payslip.Method.choices,
        )
        return context

    def post(self, request, *args, **kwargs):
        start = parse_month(request.POST.get("month"))
        if request.POST.get("action") != "generate":
            messages.error(request, "Unknown payroll action.")
            return redirect(_payroll_url(start))
        created = generate_payslips(start)
        if created:
            messages.success(request, f"Created {created} draft payslip{'s' if created != 1 else ''} for {start:%B %Y}.")
        else:
            messages.info(request, f"Every current employee already has a payslip for {start:%B %Y}.")
        return redirect(_payroll_url(start))


class PayslipDetailView(ManagerRequiredMixin, DetailView):
    model = Payslip
    template_name = "cafe/payslip.html"
    context_object_name = "payslip"

    def get_queryset(self):
        return Payslip.objects.select_related("employee", "paid_by")


class PayslipUpdateView(ManagerRequiredMixin, UpdateView):
    model = Payslip
    form_class = PayslipForm
    template_name = "cafe/form.html"

    def get_queryset(self):
        return Payslip.objects.select_related("employee")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"Payslip · {self.object.employee.full_name} · {self.object.period_start:%B %Y}"
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.is_paid:
            messages.error(request, "Paid payslips cannot be edited. Undo the payment first.")
            return redirect(_payroll_url(self.object.period_start))
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.is_paid:
            messages.error(request, "Paid payslips cannot be edited. Undo the payment first.")
            return redirect(_payroll_url(self.object.period_start))
        return super().post(request, *args, **kwargs)

    @transaction.atomic
    def form_valid(self, form):
        locked = Payslip.objects.select_for_update().get(pk=self.object.pk)
        if locked.is_paid:
            messages.error(self.request, "This payslip was paid while you were editing it.")
            return redirect(_payroll_url(locked.period_start))
        payslip = form.save(commit=False)
        if {"days_worked", "hours_worked"} & set(form.changed_data) and "base_pay" not in form.changed_data:
            # The manager corrected the time worked: work the pay out again from the rate.
            payslip.base_pay = base_pay_for(payslip.pay_type, payslip.pay_rate, payslip.days_worked, payslip.hours_worked)
        try:
            update_net_pay(payslip)
        except ValidationError as exc:
            form.add_error("deductions", exc)
            return self.form_invalid(form)
        payslip.save()
        messages.success(self.request, f"Payslip for {payslip.employee.full_name} saved.")
        return redirect(_payroll_url(payslip.period_start))


class PayslipActionView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        payslip = get_object_or_404(Payslip.objects.select_related("employee"), pk=pk)
        action = request.POST.get("action")
        name = payslip.employee.full_name
        try:
            if action == "pay":
                mark_payslip_paid(payslip.pk, request.POST.get("method", ""), request.user)
                messages.success(request, f"{name}'s salary is marked paid and recorded under Expenses.")
            elif action == "undo":
                undo_payslip_payment(payslip.pk)
                messages.success(request, f"Payment for {name} was undone and its expense removed.")
            elif action == "recalculate":
                with transaction.atomic():
                    locked = Payslip.objects.select_for_update().select_related("employee").get(pk=payslip.pk)
                    if locked.is_paid:
                        raise ValidationError("Paid payslips cannot be recalculated.")
                    refresh_from_attendance(locked)
                    locked.save()
                messages.success(request, f"{name}'s payslip was recalculated from the current rate and attendance.")
            elif action == "delete":
                with transaction.atomic():
                    locked = Payslip.objects.select_for_update().get(pk=payslip.pk)
                    if locked.is_paid:
                        raise ValidationError("Paid payslips cannot be deleted. Undo the payment first.")
                    locked.delete()
                messages.success(request, f"Draft payslip for {name} deleted.")
            else:
                messages.error(request, "Unknown payslip action.")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect(_payroll_url(payslip.period_start))


class EmployeeDeleteView(ManagerRequiredMixin, SafeDeleteView):
    model = Employee
    success_url_name = "hr"
    keep_hint = "Employees with payslips are kept for payroll records. Edit them and untick Active instead."

    def label(self, obj):
        return obj.full_name
