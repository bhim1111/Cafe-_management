"""Sales by category: every item sold, grouped into a separate report per category."""

import logging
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

from .menu_export import FONTS, _one_line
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


def category_pdf(groups, cafe, start, end, bill, single=False):
    """An A4 report: a summary page, then each category on a page of its own."""
    from fpdf import FPDF

    logging.getLogger("fontTools").setLevel(logging.ERROR)
    margin, limit = 14, 297 - 18
    accent, ink, muted = (95, 2, 48), (40, 34, 30), (120, 110, 102)
    currency = _one_line(cafe.currency)
    dates = f"{start:%d %b %Y}" if start == end else f"{start:%d %b %Y} to {end:%d %b %Y}"

    class ReportPDF(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("report", size=8)
            self.set_text_color(*muted)
            self.cell(0, 5, "Paid orders only, before bill discounts and tax", align="L")
            self.set_x(margin)
            self.cell(0, 5, f"Page {self.page_no()} of {{nb}}", align="R")

    pdf = ReportPDF(format="A4")
    pdf.set_auto_page_break(False)
    pdf.set_margins(margin, margin, margin)
    pdf.add_font("report", fname=FONTS / "NotoSans-Regular.ttf")
    pdf.add_font("report", style="B", fname=FONTS / "NotoSans-Bold.ttf")
    pdf.add_font("nepali", fname=FONTS / "NotoSansDevanagari-Regular.ttf")
    pdf.add_font("nepali", style="B", fname=FONTS / "NotoSansDevanagari-Bold.ttf")
    pdf.set_fallback_fonts(["nepali"], exact_match=False)
    pdf.set_text_shaping(True)

    def line_of(text, size, style="", color=ink, height=6):
        pdf.set_font("report", style, size)
        pdf.set_text_color(*color)
        pdf.multi_cell(0, height, _one_line(text), align="L", new_x="LMARGIN", new_y="NEXT")

    def new_page(title):
        pdf.add_page()
        line_of(cafe.name, 10, "B", muted)
        line_of(title, 18, "B", accent, 9)
        line_of(dates, 10, "", muted)
        pdf.ln(4)

    def draw_row(values, widths, style="", color=ink, fill=False):
        """The first column wraps; the numbers sit on its first line."""
        pdf.set_font("report", style, 9.5)
        height = pdf.multi_cell(widths[0], 5, values[0], dry_run=True, output="HEIGHT") + 2.4
        y = pdf.get_y()
        if fill:
            pdf.set_fill_color(*accent)
            pdf.rect(margin, y, sum(widths), height, style="F")
        pdf.set_text_color(*color)
        pdf.set_xy(margin, y + 1.2)
        pdf.multi_cell(widths[0], 5, values[0], align="L")
        x = margin + widths[0]
        for value, width in zip(values[1:], widths[1:]):
            pdf.set_xy(x, y + 1.2)
            pdf.cell(width, 5, value, align="R")
            x += width
        pdf.set_draw_color(225, 216, 210)
        pdf.line(margin, y + height, margin + sum(widths), y + height)
        pdf.set_xy(margin, y + height)

    def draw_table(title, columns, rows, total):
        widths = (92, 22, 42, 26)
        new_page(title)
        draw_row(columns, widths, "B", (255, 255, 255), fill=True)
        for number, row in enumerate([*rows, total]):
            last = number == len(rows)
            pdf.set_font("report", "B" if last else "", 9.5)
            height = pdf.multi_cell(widths[0], 5, row[0], dry_run=True, output="HEIGHT") + 2.4
            if pdf.get_y() + height > limit:
                new_page(f"{title} (continued)")
                draw_row(columns, widths, "B", (255, 255, 255), fill=True)
            draw_row(row, widths, "B" if last else "")

    def money(amount):
        return f"{amount:,.2f}"

    sales = f"Sales ({currency})"
    if not single:
        total = sum((group["total"] for group in groups), ZERO)
        draw_table(
            "Sales by category", ("Category", "Sold", sales, "% of sales"),
            [(_one_line(group["name"]), str(group["units"]), money(group["total"]), f"{group['share']}%") for group in groups],
            ("Total", str(sum(group["units"] for group in groups)), money(total), ""),
        )
        steps = [("Item sales", bill["items"]), ("Discounts and rewards", -bill["discount"]), ("Tax", bill["tax"]),
                 ("Refunds", -bill["refunds"])]
        steps = [step for step in steps if step[1] or step[0] == "Item sales"]
        if pdf.get_y() + 20 + 8 * len(steps) + 8 > limit:
            new_page("Sales by category (continued)")
        pdf.ln(7)
        line_of("How item sales become your revenue", 11, "B")
        pdf.ln(1)
        for name, amount in steps:
            draw_row((name, money(amount)), (114, 42))
        draw_row(("Revenue", money(bill["revenue"])), (114, 42), "B")
        if bill["unpaid"]:
            pdf.ln(2)
            line_of(f"Unpaid orders not included: {bill['unpaid']}", 9, "", muted, 5)
    for group in groups:
        draw_table(
            f"{_one_line(group['name'])} sales", ("Item", "Sold", sales, "% of category"),
            [
                (_one_line(f"{row['name']} ({row['size']})" if row["size"] else row["name"]), str(row["units"]),
                 money(row["total"]), f"{row['share']}%")
                for row in group["rows"]
            ],
            ("Total", str(group["units"]), money(group["total"]), ""),
        )
    pdf.set_title(_one_line(f"{cafe.name} sales {dates}"))
    return bytes(pdf.output())


class CategoryReportExportView(ManagerRequiredMixin, View):
    """Download the report, or only the chosen category, as Excel or PDF."""

    def get(self, request, file_type):
        _period, start, end, _note, groups, chosen = _report(request.GET)
        cafe = CafeSettings.current()
        shown = [chosen] if chosen else groups
        if file_type == "pdf":
            content = category_pdf(shown, cafe, start, end, bill_totals(start, end), single=bool(chosen))
            content_type = "application/pdf"
        else:
            content = category_excel(shown, cafe, start, end, single=bool(chosen))
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        what = (slugify(chosen["name"]) or "category") if chosen else "all-categories"
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = (
            f'attachment; filename="sales-{what}-{start:%Y-%m-%d}-to-{end:%Y-%m-%d}.{file_type}"'
        )
        response["Cache-Control"] = "private, no-store"
        return response
