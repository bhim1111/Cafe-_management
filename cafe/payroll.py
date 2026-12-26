"""Basic HR payroll: monthly payslips worked out from pay rate and attendance."""

from datetime import date, datetime, time
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from .models import Employee, Expense, Payslip, PayslipPayment, StaffAttendance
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
    if net < payslip.amount_paid:
        raise ValidationError(
            f"{payslip.amount_paid:,.2f} has already been paid on this payslip, so net pay cannot be less than that. "
            "Undo a payment first."
        )
    payslip.net_pay = net
    sync_status(payslip)


def sync_status(payslip):
    """Draft, part paid or paid, from what has been paid against the net pay."""
    if payslip.amount_paid <= 0:
        payslip.status = Payslip.Status.DRAFT
    elif payslip.amount_paid >= payslip.net_pay:
        payslip.status = Payslip.Status.PAID
    else:
        payslip.status = Payslip.Status.PARTIAL


def parse_amount(raw):
    """Turn the typed amount into money; blank means "the whole balance"."""
    text = str(raw or "").replace(",", "").strip()
    if not text:
        return None
    try:
        amount = money(Decimal(text))
        if not amount.is_finite():
            raise ValueError
    except (ArithmeticError, ValueError):
        raise ValidationError("Enter the amount paid as a number.")
    if amount <= 0:
        raise ValidationError("The amount paid must be more than zero.")
    return amount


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
def mark_payslip_paid(payslip_id, method, staff, amount=None, note=""):
    """Record a salary payment. Leave amount out to pay everything still owed."""
    if method not in Payslip.Method.values:
        raise ValidationError("Choose how the salary was paid.")
    payslip = Payslip.objects.select_for_update().select_related("employee").get(pk=payslip_id)
    if payslip.is_paid:
        raise ValidationError("This payslip is already paid.")
    balance = payslip.balance
    amount = balance if amount is None else money(amount)
    if amount > balance:
        raise ValidationError(f"Only {balance:,.2f} is still owed on this payslip. Enter that amount or less.")
    payment = None
    if amount > 0:
        part = "" if amount == balance and not payslip.has_payments else " (part payment)"
        expense = Expense.objects.create(
            category=SALARY_EXPENSE_CATEGORY,
            description=f"{payslip.employee.full_name} · {payslip.period_start:%B %Y} salary{part}"[:255],
            amount=amount,
            spent_at=timezone.localdate(),
            created_by=staff,
        )
        payment = PayslipPayment.objects.create(
            payslip=payslip,
            amount=amount,
            method=method,
            paid_by=staff,
            note=str(note or "").strip()[:120],
            expense=expense,
        )
    payslip.amount_paid = money(payslip.amount_paid + amount)
    sync_status(payslip)
    if payslip.net_pay == 0:
        payslip.status = Payslip.Status.PAID
    payslip.payment_method = method
    payslip.paid_at = timezone.now()
    payslip.paid_by = staff
    payslip.save(update_fields=["amount_paid", "status", "payment_method", "paid_at", "paid_by"])
    return payslip, payment


@transaction.atomic
def undo_payslip_payment(payslip_id):
    """Take back the most recent payment on a payslip and remove its expense entry."""
    payslip = Payslip.objects.select_for_update().get(pk=payslip_id)
    if payslip.status == Payslip.Status.DRAFT:
        raise ValidationError("This payslip has not been paid.")
    payment = payslip.payments.order_by("-paid_at", "-id").first()
    removed = Decimal("0")
    if payment:
        removed = payment.amount
        expense = payment.expense
        payment.delete()
        if expense:
            expense.delete()
    payslip.amount_paid = money(max(payslip.amount_paid - removed, Decimal("0")))
    if payment is None:
        payslip.amount_paid = Decimal("0")
    sync_status(payslip)
    latest = payslip.payments.order_by("-paid_at", "-id").first()
    payslip.payment_method = latest.method if latest else ""
    payslip.paid_at = latest.paid_at if latest else None
    payslip.paid_by_id = latest.paid_by_id if latest else None
    payslip.save(update_fields=["amount_paid", "status", "payment_method", "paid_at", "paid_by"])
    return payslip, removed


def employee_balances(employee_ids=None):
    """Salary still owed per employee, over every payslip that is not fully paid."""
    queryset = Payslip.objects.exclude(status=Payslip.Status.PAID)
    if employee_ids is not None:
        queryset = queryset.filter(employee_id__in=employee_ids)
    rows = queryset.values("employee_id").annotate(owed=Sum(F("net_pay") - F("amount_paid")))
    return {row["employee_id"]: money(row["owed"] or 0) for row in rows if (row["owed"] or 0) > 0}
