"""Sales by category: every item sold, grouped into a separate report per category."""

import re
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode

from django.db.models import Count, Sum
from django.http import HttpResponse
from django.utils import timezone
from django.utils.text import slugify
from django.views import View
from django.views.generic import TemplateView

from .menu_export import _one_line
from .models import CafeSettings, Order, OrderItem
from .refunds import refunds_between
from .views import REPORT_PRESETS, ManagerRequiredMixin, report_range

ZERO = Decimal("0")


def _share(part, whole):
    return round(part * 100 / whole, 1) if whole else ZERO


def category_sales(start, end):
    """[{"id", "name", "rows", "units", "total", "share"}], best-selling category first.

    Counts items on paid orders, the same orders the revenue on Reports counts.
    Totals are item prices, before any discount or tax on the whole bill.
    """
    sold = (
        OrderItem.objects.filter(
            order__created_at__date__gte=start, order__created_at__date__lte=end, order__payment__is_settled=True
        )
        .exclude(order__status=Order.Status.CANCELLED)
        .order_by()
        .values("product__category_id", "product__category__name", "product_id", "product__name", "variant_name")
        .annotate(units=Sum("quantity"), total=Sum("line_total"))
    )
    groups = {}
    for row in sold:
        group = groups.setdefault(
            row["product__category_id"],
            {"id": row["product__category_id"], "name": row["product__category__name"], "rows": [], "units": 0, "total": ZERO},
        )
        group["rows"].append(
            {"name": row["product__name"], "size": row["variant_name"], "units": row["units"], "total": row["total"]}
        )
        group["units"] += row["units"]
        group["total"] += row["total"]
    everything = sum((group["total"] for group in groups.values()), ZERO)
    for group in groups.values():
        group["rows"].sort(key=lambda row: (-row["total"], row["name"].lower(), row["size"]))
        group["share"] = _share(group["total"], everything)
        for row in group["rows"]:
            row["share"] = _share(row["total"], group["total"])
    return sorted(groups.values(), key=lambda group: (-group["total"], group["name"].lower()))


def bill_totals(start, end):
    """How the item sales become the revenue shown on Reports."""
    orders = Order.objects.filter(created_at__date__gte=start, created_at__date__lte=end).exclude(
        status=Order.Status.CANCELLED
    )
    paid = orders.filter(payment__is_settled=True).aggregate(
        items=Sum("subtotal"), discount=Sum("discount"), tax=Sum("tax"), total=Sum("total"), count=Count("pk")
    )
    totals = {key: value or ZERO for key, value in paid.items()}
    totals["refunds"] = refunds_between(start, end)
    totals["revenue"] = totals["total"] - totals["refunds"]
    totals["unpaid"] = orders.filter(payment__is_settled=False).count()
    return totals


def _report(params):
    period, start, end, note = report_range(params, timezone.localdate())
    groups = category_sales(start, end)
    chosen = next((group for group in groups if str(group["id"]) == params.get("category", "")), None)
    return period, start, end, note, groups, chosen


class CategoryReportView(ManagerRequiredMixin, TemplateView):
    template_name = "cafe/category_report.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period, start, end, note, groups, chosen = _report(self.request.GET)
        dates = {"period": period}
        if period == "custom":
            dates.update({"from": start.isoformat(), "to": end.isoformat()})
        context.update(
            period=period,
            presets=REPORT_PRESETS,
            range_note=note,
            start_date=start,
            end_date=end,
            today=timezone.localdate(),
            categories=groups,
            chosen=chosen,
            shown=[chosen] if chosen else groups,
            bill=bill_totals(start, end),
            item_units=sum(group["units"] for group in groups),
            dates_query=urlencode(dates),
        )
        return context


def _sheet_title(name, used):
    """Excel sheet names: 31 characters, no []:*?/\\ and no two alike."""
    base = re.sub(r"[\[\]:*?/\\]", " ", _one_line(name)).strip(" '")[:31].strip() or "Category"
    title, number = base, 2
    while title.lower() in used:
        ending = f" ({number})"
        title, number = base[: 31 - len(ending)] + ending, number + 1
    used.add(title.lower())
    return title


def category_excel(groups, cafe, start, end, single=False):
    """One sheet per category, with a summary sheet first unless only one was asked for."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    workbook.remove(workbook.active)
    used = set()
    dates = f"{start:%d %b %Y}" if start == end else f"{start:%d %b %Y} to {end:%d %b %Y}"

    def add_sheet(title, heading, columns, rows, total, widths):
        sheet = workbook.create_sheet(_sheet_title(title, used))

        def put(row, column, value, **style):
            text = isinstance(value, str)
            cell = sheet.cell(row=row, column=column, value=_one_line(value) if text else value)
            if text:
                cell.data_type = "s"  # a name such as "=1+1" stays text, never a formula
            elif isinstance(value, Decimal):
                cell.number_format = "#,##0.0" if columns[column - 1].startswith("%") else "#,##0.00"
            for key, item in style.items():
                setattr(cell, key, item)

        put(1, 1, heading, font=Font(bold=True, size=14))
        put(2, 1, f"{cafe.name} · {dates} · paid orders, before bill discounts and tax")
        for column, name in enumerate(columns, start=1):
            put(
                4, column, name, font=Font(bold=True, color="FFFFFF"), fill=PatternFill("solid", fgColor="5F0230"),
                alignment=Alignment(horizontal="left" if name in ("Item", "Size", "Category") else "right"),
            )
        for number, values in enumerate([*rows, total], start=5):
            last = number == 5 + len(rows)
            for column, value in enumerate(values, start=1):
                if value != "":
                    put(number, column, value, **({"font": Font(bold=True)} if last else {}))
        for letter, width in zip("ABCDE", widths):
            sheet.column_dimensions[letter].width = width
        sheet.freeze_panes = "A5"
        sheet.print_title_rows = "4:4"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True

    money = f"Sales ({_one_line(cafe.currency)})"
    if not single:
        add_sheet(
            "All categories", "Sales by category", ["Category", "Sold", money, "% of sales"],
            [[group["name"], group["units"], group["total"], Decimal(group["share"])] for group in groups],
            ["Total", sum(group["units"] for group in groups), sum((group["total"] for group in groups), ZERO), ""],
            (34, 10, 18, 14),
        )
    for group in groups:
        add_sheet(
            group["name"], f"{group['name']} sales", ["Item", "Size", "Sold", money, "% of category"],
            [[row["name"], row["size"], row["units"], row["total"], Decimal(row["share"])] for row in group["rows"]],
            ["Total", "", group["units"], group["total"], ""],
            (36, 16, 10, 18, 15),
        )
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class CategoryReportExcelView(ManagerRequiredMixin, View):
    def get(self, request):
        _period, start, end, _note, groups, chosen = _report(request.GET)
        cafe = CafeSettings.current()
        content = category_excel([chosen] if chosen else groups, cafe, start, end, single=bool(chosen))
        what = (slugify(chosen["name"]) or "category") if chosen else "all-categories"
        response = HttpResponse(
            content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = f'attachment; filename="sales-{what}-{start:%Y-%m-%d}-to-{end:%Y-%m-%d}.xlsx"'
        response["Cache-Control"] = "private, no-store"
        return response
