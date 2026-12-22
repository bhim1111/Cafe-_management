"""Basic HR payroll: monthly payslips worked out from pay rate and attendance."""

from datetime import date, datetime, time
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Employee, Expense, Payslip, StaffAttendance
from .services import money

SALARY_EXPENSE_CATEGORY = "Salaries & wages"


def month_start(value=None):
    value = value or timezone.localdate()
    return value.replace(day=1)


def next_month(start):
    return date(start.year + (start.month == 12), start.month % 12 + 1, 1)


def parse_month(raw):
    """Turn "2026-12" into date(2026, 12, 1); fall back to the current month."""
    try:
        year, month = (int(part) for part in str(raw or "").split("-"))
        if 2000 <= year <= 2100 and 1 <= month <= 12:
            return date(year, month, 1)
    except ValueError:
        pass
    return month_start()


def attendance_for_month(employee, start):
    """Return (days_worked, hours_worked) from completed shifts that began in the month."""
    if not employee.user_id:
        return 0, Decimal("0")
    tz = timezone.get_current_timezone()
    period_from = timezone.make_aware(datetime.combine(start, time.min), tz)
    period_to = timezone.make_aware(datetime.combine(next_month(start), time.min), tz)
    shifts = StaffAttendance.objects.filter(
        user_id=employee.user_id,
        clock_in__gte=period_from,
        clock_in__lt=period_to,
        clock_out__isnull=False,
    ).values_list("clock_in", "clock_out")
    days = set()
    seconds = 0
    for clock_in, clock_out in shifts:
        days.add(timezone.localtime(clock_in, tz).date())
        seconds += max((clock_out - clock_in).total_seconds(), 0)
    hours = (Decimal(int(seconds)) / Decimal(3600)).quantize(Decimal("0.01"))
    return len(days), hours


def base_pay_for(pay_type, pay_rate, days, hours):
    if pay_type == Employee.PayType.DAILY:
        return money(pay_rate * days)
    if pay_type == Employee.PayType.HOURLY:
        return money(pay_rate * hours)
    return money(pay_rate)


def refresh_from_attendance(payslip):
    """Recalculate a draft payslip from the employee's current rate and attendance."""
    employee = payslip.employee
    payslip.pay_type = employee.pay_type
    payslip.pay_rate = employee.pay_rate
    payslip.days_worked, payslip.hours_worked = attendance_for_month(employee, payslip.period_start)
    payslip.base_pay = base_pay_for(payslip.pay_type, payslip.pay_rate, payslip.days_worked, payslip.hours_worked)
    update_net_pay(payslip)


def update_net_pay(payslip):
    net = money(payslip.base_pay + payslip.allowances - payslip.deductions)
    if net < 0:
        raise ValidationError("Deductions cannot be more than the gross pay.")
    payslip.net_pay = net


@transaction.atomic
def generate_payslips(start):
    """Create a draft payslip for every current employee who has none for the month."""
    existing = set(Payslip.objects.filter(period_start=start).values_list("employee_id", flat=True))
    created = 0
    employees = Employee.objects.filter(is_active=True, joined_on__lt=next_month(start)).exclude(pk__in=existing)
    for employee in employees:
        payslip = Payslip(employee=employee, period_start=start)
        refresh_from_attendance(payslip)
        payslip.save()
        created += 1
    return created


@transaction.atomic
def mark_payslip_paid(payslip_id, method, staff):
    if method not in Payslip.Method.values:
        raise ValidationError("Choose how the salary was paid.")
    payslip = Payslip.objects.select_for_update().select_related("employee").get(pk=payslip_id)
    if payslip.is_paid:
        raise ValidationError("This payslip is already paid.")
    if payslip.net_pay > 0:
        payslip.expense = Expense.objects.create(
            category=SALARY_EXPENSE_CATEGORY,
            description=f"{payslip.employee.full_name} · {payslip.period_start:%B %Y} salary"[:255],
            amount=payslip.net_pay,
            spent_at=timezone.localdate(),
            created_by=staff,
        )
    payslip.status = Payslip.Status.PAID
    payslip.payment_method = method
    payslip.paid_at = timezone.now()
    payslip.paid_by = staff
    payslip.save(update_fields=["status", "payment_method", "paid_at", "paid_by", "expense"])
    return payslip


@transaction.atomic
def undo_payslip_payment(payslip_id):
    payslip = Payslip.objects.select_for_update().get(pk=payslip_id)
    if not payslip.is_paid:
        raise ValidationError("This payslip has not been paid.")
    expense = payslip.expense
    payslip.status = Payslip.Status.DRAFT
    payslip.payment_method = ""
    payslip.paid_at = None
    payslip.paid_by = None
    payslip.expense = None
    payslip.save(update_fields=["status", "payment_method", "paid_at", "paid_by", "expense"])
    if expense:
        expense.delete()
    return payslip
