"""Download the menu as an Excel file (the same columns the import reads) or a PDF to print."""

import logging
from io import BytesIO
from pathlib import Path

from .models import Product

FONTS = Path(__file__).resolve().parent / "fonts"


def menu_products():
    """What is on sale now: the same items the POS shows."""
    return list(
        Product.objects.filter(is_available=True, category__is_active=True)
        .select_related("category")
        .prefetch_related("variants")
        .order_by("category__name", "name", "pk")
    )


def _one_line(text):
    """Collapse line breaks and drop control characters, which neither file format accepts."""
    return "".join(char for char in " ".join(str(text or "").split()) if char.isprintable() or char in "\u200c\u200d")


def menu_rows(products):
    """(category, item, size, price, product) for each thing with its own price."""
    for product in products:
        sizes = product.active_variants()
        if sizes:
            for size in sizes:
                yield product.category.name, product.name, size.name, size.price, product
        else:
            yield product.category.name, product.name, "", product.price, product


def menu_excel(products):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Menu"
    sheet.append(["Category", "Item", "Size", "Price", "Description", "QR menu"])
    for category, name, size, price, product in menu_rows(products):
        values = [category, name, size, price, product.description, "Shown" if product.show_on_qr_menu else "Hidden"]
        row = sheet.max_row + 1
        for column, value in enumerate(values, start=1):
            if value == "":
                continue
            cell = sheet.cell(row=row, column=column, value=value if column == 4 else _one_line(value))
            if column == 4:
                cell.number_format = "#,##0.00"
            else:
                cell.data_type = "s"  # a name such as "=1+1" stays text, never a formula
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="5F0230")
        cell.alignment = Alignment(vertical="center")
    for column, width in zip("ABCDEF", (22, 34, 16, 12, 44, 11)):
        sheet.column_dimensions[column].width = width
    sheet["D1"].alignment = Alignment(horizontal="right", vertical="center")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:F{sheet.max_row}"
    sheet.print_title_rows = "1:1"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def price_text(price):
    return f"{price:,.0f}" if price == price.to_integral_value() else f"{price:,.2f}"


def menu_pdf(products, cafe):
    """An A4 menu in two columns, with the cafe's own name at the top."""
    from fpdf import FPDF

    logging.getLogger("fontTools").setLevel(logging.ERROR)
    margin, gap, bottom = 14, 10, 16
    accent, ink, muted = (95, 2, 48), (40, 34, 30), (120, 110, 102)

    class MenuPDF(FPDF):
        def footer(self):
            self.set_y(-11)
            self.set_font("menu", size=8)
            self.set_text_color(*muted)
            self.cell(0, 5, f"Prices in {_one_line(cafe.currency)}", align="L")
            self.set_x(margin)
            self.cell(0, 5, f"Page {self.page_no()} of {{nb}}", align="R")

    pdf = MenuPDF(format="A4")
    pdf.set_auto_page_break(False)
    pdf.set_margins(margin, margin, margin)
    pdf.add_font("menu", fname=FONTS / "NotoSans-Regular.ttf")
    pdf.add_font("menu", style="B", fname=FONTS / "NotoSans-Bold.ttf")
    pdf.add_font("nepali", fname=FONTS / "NotoSansDevanagari-Regular.ttf")
    pdf.add_font("nepali", style="B", fname=FONTS / "NotoSansDevanagari-Bold.ttf")
    pdf.set_fallback_fonts(["nepali"], exact_match=False)
    pdf.set_text_shaping(True)
    pdf.set_title(_one_line(f"{cafe.name} menu"))
    pdf.add_page()

    pdf.set_font("menu", "B", 22)
    pdf.set_text_color(*accent)
    pdf.multi_cell(0, 10, _one_line(cafe.name), align="C", new_x="LMARGIN", new_y="NEXT")
    contact = "  ·  ".join(part for part in (_one_line(cafe.address), _one_line(cafe.phone)) if part)
    if contact:
        pdf.set_font("menu", size=9)
        pdf.set_text_color(*muted)
        pdf.multi_cell(0, 5, contact, align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_draw_color(*accent)
    pdf.line(margin, pdf.get_y(), pdf.w - margin, pdf.get_y())

    width = (pdf.w - 2 * margin - gap) / 2
    price_width = 24
    limit = pdf.h - bottom
    state = {"column": 0, "top": pdf.get_y() + 5, "y": pdf.get_y() + 5}

    def height_of(text, box, line, style, size):
        pdf.set_font("menu", style, size)
        return pdf.multi_cell(box, line, text, align="L", dry_run=True, output="HEIGHT")

    def write(text, x, y, box, line, style, size, color, align="L"):
        pdf.set_font("menu", style, size)
        pdf.set_text_color(*color)
        pdf.set_xy(x, y)
        pdf.multi_cell(box, line, text, align=align)

    def left():
        return margin + state["column"] * (width + gap)

    def make_room(height):
        """Move to the next column or page when the block does not fit. True if it moved."""
        if state["y"] + height <= limit or state["y"] == state["top"]:
            return False
        if state["column"] == 0:
            state["column"] = 1
        else:
            pdf.add_page()
            state.update(column=0, top=margin)
        state["y"] = state["top"]
        return True

    def heading(name):
        height = height_of(name, width, 6, "B", 12)
        write(name, left(), state["y"], width, 6, "B", 12, accent)
        pdf.set_draw_color(220, 205, 196)
        pdf.line(left(), state["y"] + height + 0.6, left() + width, state["y"] + height + 0.6)
        state["y"] += height + 2.6

    current = None
    for product in products:
        name, description = _one_line(product.name), _one_line(product.description)
        sizes = [(_one_line(size.name), price_text(size.price)) for size in product.active_variants()]
        name_width = width if sizes else width - price_width
        name_height = height_of(name, name_width, 5, "B" if sizes else "", 10)
        about_height = height_of(description, width - price_width, 3.8, "", 8) if description else 0
        size_heights = [height_of(size, width - price_width - 4, 4.6, "", 9) for size, _price in sizes]
        block = name_height + about_height + sum(size_heights) + 1.6
        category = _one_line(product.category.name)
        if product.category_id != current:
            extra = height_of(category, width, 6, "B", 12) + 2.6
            if state["y"] != state["top"]:
                state["y"] += 4
            make_room(extra + block)
            heading(category)
            current = product.category_id
        elif make_room(block):
            heading(f"{category} (continued)")
        x, y = left(), state["y"]
        write(name, x, y, name_width, 5, "B" if sizes else "", 10, ink)
        if not sizes:
            write(price_text(product.price), x + name_width, y, price_width, 5, "B", 10, ink, "R")
        y += name_height
        if description:
            write(description, x, y, width - price_width, 3.8, "", 8, muted)
            y += about_height
        for (size, price), size_height in zip(sizes, size_heights):
            write(size, x + 4, y, width - price_width - 4, 4.6, "", 9, ink)
            write(price, x + width - price_width, y, price_width, 4.6, "B", 9, ink, "R")
            y += size_height
        state["y"] = y + 1.6
    return bytes(pdf.output())
