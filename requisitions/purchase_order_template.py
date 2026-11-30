"""Editable purchase-order workbook based on the approved order snapshot."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def purchase_order_workbook(order):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Purchase order"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    for index, width in enumerate((8, 33, 48, 12, 16, 19, 21), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    def label(cell, value):
        cell.value = str(value or "")
        cell.data_type = "s"

    def merged(row, left, right, value):
        sheet.merge_cells(start_row=row, start_column=left, end_row=row, end_column=right)
        label(sheet.cell(row, left), value)

    merged(1, 1, 7, "GREENHILL  |  PROCUREMENT")
    sheet.row_dimensions[1].height = 32
    sheet["A1"].font = Font(name="Arial", size=18, bold=True, color="182B4A")
    merged(3, 1, 5, "PURCHASE ORDER")
    merged(3, 6, 7, order.reference)
    for cell in (sheet["A3"], sheet["F3"]):
        cell.fill = PatternFill("solid", fgColor="182B4A")
        cell.font = Font(name="Arial", size=14, bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center")
    sheet.row_dimensions[3].height = 34
    for row, left, right in (
        (5, "SUPPLIER", order.supplier_name),
        (6, "SUPPLIER ADDRESS", order.supplier_address),
        (7, "DEPARTMENT", order.department_name),
        (8, "DELIVERY ADDRESS", order.delivery_address),
        (9, "EXPECTED DELIVERY", str(order.expected_delivery_date or "")),
        (10, "DATE PREPARED", order.generated_at.date().isoformat()),
    ):
        merged(row, 1, 2, left)
        merged(row, 3, 7, right)
        sheet.cell(row, 1).font = Font(name="Arial", size=9, bold=True, color="64748B")
        sheet.cell(row, 3).font = Font(name="Arial", size=10, color="182B4A")
        sheet.row_dimensions[row].height = 23
    headers = ("NO.", "PRODUCT", "SPECIFICATION", "QTY", "UNIT", "UNIT PRICE (UGX)", "TOTAL (UGX)")
    for column, heading in enumerate(headers, 1):
        cell = sheet.cell(12, column, heading)
        cell.fill = PatternFill("solid", fgColor="182B4A")
        cell.font = Font(name="Arial", size=9, bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[12].height = 28
    edge = Side(style="thin", color="D9E1EC")
    for row, line in enumerate(order.lines, 13):
        for column, value in enumerate((row - 12, line.get("name", ""), line.get("details", ""),
                                        line.get("quantity", ""), line.get("unit", ""),
                                        line.get("unit_price", ""), line.get("total", "")), 1):
            cell = sheet.cell(row, column)
            if column in (2, 3, 5):
                label(cell, value)
            else:
                cell.value = float(value) if value not in ("", None) else None
                if column in (6, 7):
                    cell.number_format = '#,##0.00'
            cell.border = Border(bottom=edge, right=edge)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.fill = PatternFill("solid", fgColor="F4F6FA" if row % 2 == 0 else "FFFFFF")
        sheet.row_dimensions[row].height = 40
    total_row = 13 + len(order.lines)
    merged(total_row, 1, 6, "TOTAL ORDER  ·  UGX")
    sheet.cell(total_row, 7, float(order.total)).number_format = '#,##0.00'
    for cell in (sheet.cell(total_row, 1), sheet.cell(total_row, 7)):
        cell.fill = PatternFill("solid", fgColor="182B4A")
        cell.font = Font(name="Arial", bold=True, color="FFFFFF")
    sheet.row_dimensions[total_row].height = 25
    merged(total_row + 2, 1, 7, "TERMS AND DELIVERY INSTRUCTIONS")
    sheet.cell(total_row + 2, 1).font = Font(name="Arial", size=10, bold=True, color="182B4A")
    merged(total_row + 3, 1, 7, order.terms)
    sheet.cell(total_row + 3, 1).alignment = Alignment(wrap_text=True, vertical="top")
    sheet.row_dimensions[total_row + 3].height = 48
    merged(total_row + 5, 1, 4, "AUTHORISED SIGNATURE: ______________________________")
    merged(total_row + 5, 5, 7, "DATE: ____________________")
    sheet.freeze_panes = "A13"
    sheet.print_options.horizontalCentered = True
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
