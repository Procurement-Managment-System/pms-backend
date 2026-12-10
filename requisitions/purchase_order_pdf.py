"""Small self-contained PDF renderer for Greenhill Holdings purchase orders."""

from io import BytesIO
from pathlib import Path
from decimal import Decimal

from PIL import Image


PAGE_W, PAGE_H = 595, 842
NAVY = (0.09, 0.18, 0.31)
GREEN = (0.11, 0.58, 0.34)
MUTED = (0.35, 0.40, 0.46)
RULE = (0.83, 0.86, 0.89)


def _pdf_text(value):
    value = str(value or "").replace("\r", "").replace("\n", " ")
    value = value.encode("cp1252", errors="replace").decode("cp1252")
    return "(" + value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _wrap(value, limit):
    words = str(value or "").replace("\r", "").split()
    lines = []
    line = ""
    for word in words:
        if len(line) + len(word) + bool(line) > limit and line:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    if line:
        lines.append(line)
    return lines or [""]


def _text(commands, x, y, value, size=9, font="F1", color=NAVY):
    commands.append(
        f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg BT /{font} {size} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm {_pdf_text(value)} Tj ET"
    )


def _line(commands, x1, y1, x2, y2, color=RULE, width=0.7):
    commands.append(
        f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S"
    )


def _rect(commands, x, y, width, height, color):
    commands.append(
        f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg {x:.2f} {y:.2f} {width:.2f} {height:.2f} re f"
    )


def _money(value):
    return f"{Decimal(str(value or 0)):,.2f}"


def _build_pages(order):
    logo_path = Path(__file__).resolve().parents[1] / "core" / "email_assets" / "greenhill-holdings.jpg"
    logo_bytes = logo_path.read_bytes()
    with Image.open(BytesIO(logo_bytes)) as logo:
        logo_width, logo_height = logo.size
    image_w, image_h = 92, 66
    x_margin, right = 42, 553
    lines = list(order.lines or [])
    pages = []
    line_index = 0
    page_number = 0
    while line_index < max(1, len(lines)):
        page_number += 1
        commands = []
        # Header and company identity.
        commands.append(f"q {image_w} 0 0 {image_h} {x_margin} 754 cm /Logo Do Q")
        _text(commands, 150, 798, "GREENHILL HOLDINGS LTD", 16, "F2", NAVY)
        _text(commands, 150, 780, "PURCHASE ORDER", 11, "F2", GREEN)
        _text(commands, 423, 798, "ORDER NO.", 8, "F2", MUTED)
        _text(commands, 423, 782, order.reference, 12, "F2", NAVY)
        _line(commands, x_margin, 744, right, 744, GREEN, 1.6)

        prepared = order.generated_at.date().strftime("%d/%m/%Y") if order.generated_at else ""
        delivery = order.expected_delivery_date.strftime("%d/%m/%Y") if order.expected_delivery_date else "As agreed"
        _text(commands, x_margin, 722, "SUPPLIER", 8, "F2", MUTED)
        _text(commands, x_margin, 706, order.supplier_name, 11, "F2")
        _text(commands, x_margin, 691, order.supplier_address or "", 8)
        _text(commands, 314, 722, "DATE PREPARED", 8, "F2", MUTED)
        _text(commands, 314, 706, prepared, 10)
        _text(commands, 425, 722, "DATE OF DELIVERY", 8, "F2", MUTED)
        _text(commands, 425, 706, delivery, 10)

        _text(commands, x_margin, 660, "ITEM ORDERED FOR", 8, "F2", MUTED)
        _text(commands, x_margin, 644, order.requisition_title, 10, "F2")
        _text(commands, 314, 660, "DEPARTMENT / AUTHORITY", 8, "F2", MUTED)
        _text(commands, 314, 644, order.department_name or "Greenhill Holdings", 10, "F2")
        _text(commands, x_margin, 625, "DELIVERY ADDRESS", 8, "F2", MUTED)
        for offset, text in enumerate(_wrap(order.delivery_address, 92)[:2]):
            _text(commands, x_margin, 611 - offset * 12, text, 9)

        table_top = 578
        _rect(commands, x_margin, table_top - 24, right - x_margin, 24, NAVY)
        columns = [x_margin + 5, x_margin + 31, x_margin + 133, x_margin + 259, x_margin + 314, x_margin + 360, x_margin + 436]
        headings = ["NO.", "PRODUCT", "SPECIFICATION", "ITEM CODE", "QTY", "UNIT PRICE UGX", "TOTAL (UGX)"]
        for x, heading in zip(columns, headings):
            _text(commands, x, table_top - 16, heading, 5.8, "F2", (1, 1, 1))

        y = table_top - 43
        row_count = 0
        while line_index < len(lines) and y > 150:
            item = lines[line_index]
            name_lines = _wrap(item.get("name", ""), 22)
            details_lines = _wrap(item.get("details", ""), 24)
            code_lines = _wrap(item.get("item_code", ""), 10)
            row_height = max(28, 10 * max(len(name_lines), len(details_lines), len(code_lines), 1) + 12)
            if y - row_height < 145 and row_count:
                break
            if row_count % 2 == 1:
                _rect(commands, x_margin, y - row_height + 5, right - x_margin, row_height, (0.96, 0.97, 0.98))
            for index, text in enumerate(name_lines):
                _text(commands, columns[1], y - 7 - index * 10, text, 8, "F2")
            for index, text in enumerate(details_lines):
                _text(commands, columns[2], y - 7 - index * 10, text, 7.5)
            for index, text in enumerate(code_lines):
                _text(commands, columns[3], y - 7 - index * 10, text, 7.5)
            quantity = f"{item.get('quantity', '')} {item.get('unit', '')}".strip()
            _text(commands, columns[4], y - 7, quantity, 7.5)
            _text(commands, columns[5], y - 7, _money(item.get("unit_price", 0)), 6.4)
            _text(commands, columns[6], y - 7, _money(item.get("total", 0)), 6.4)
            y -= row_height
            _line(commands, x_margin, y, right, y)
            line_index += 1
            row_count += 1

        if line_index >= len(lines):
            _text(commands, 377, y - 22, "TOTAL AMOUNT OF ORDER", 9, "F2")
            _text(commands, 501, y - 22, f"UGX {_money(order.total)}", 9, "F2", GREEN)
            y -= 45
            _text(commands, x_margin, y, "PURCHASE AND DELIVERY INSTRUCTIONS", 8, "F2", MUTED)
            y -= 15
            for text in _wrap(order.terms, 105):
                if y < 84:
                    break
                _text(commands, x_margin, y, text, 8)
                y -= 11
            y -= 10
            _line(commands, x_margin, y, x_margin + 210, y, NAVY)
            _line(commands, 340, y, right, y, NAVY)
            _text(commands, x_margin, y - 14, "AUTHORISED SIGNATURE", 7, "F2", MUTED)
            _text(commands, 340, y - 14, "DATE", 7, "F2", MUTED)
        _line(commands, x_margin, 44, right, 44)
        _text(commands, x_margin, 30, "GREENHILL HOLDINGS LTD  |  PROCUREMENT", 7, "F2", MUTED)
        _text(commands, 478, 30, f"PAGE {page_number}", 7, "F2", MUTED)
        pages.append("\n".join(commands).encode("cp1252", errors="replace"))
        if not lines:
            line_index = 1

    return pages, logo_bytes, logo_width, logo_height


def purchase_order_pdf(order):
    pages, logo_bytes, logo_width, logo_height = _build_pages(order)
    objects = [b""]

    def add(value):
        objects.append(value if isinstance(value, bytes) else value.encode("ascii"))
        return len(objects) - 1

    catalog_id = add(b"")
    pages_id = add(b"")
    regular_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    bold_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    logo_id = add(
        f"<< /Type /XObject /Subtype /Image /Width {logo_width} /Height {logo_height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(logo_bytes)} >>\nstream\n".encode("ascii")
        + logo_bytes + b"\nendstream"
    )
    page_ids = []
    for content in pages:
        content_id = add(f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream")
        page_id = add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] "
            f"/Resources << /Font << /F1 {regular_id} 0 R /F2 {bold_id} 0 R >> /XObject << /Logo {logo_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        page_ids.append(page_id)
    objects[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[pages_id] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    output = BytesIO()
    output.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, value in enumerate(objects[1:], 1):
        offsets.append(output.tell())
        output.write(f"{number} 0 obj\n".encode("ascii"))
        output.write(value)
        output.write(b"\nendobj\n")
    xref_offset = output.tell()
    output.write(f"xref\n0 {len(objects)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        output.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.write(
        f"trailer\n<< /Size {len(objects)} /Root {catalog_id} 0 R >>\nstartxref\n{xref_offset}\n%%EOF".encode("ascii")
    )
    return output.getvalue()
