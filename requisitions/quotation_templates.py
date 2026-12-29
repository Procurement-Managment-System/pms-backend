"""Editable supplier quotation templates; internal estimates never enter these files."""
from datetime import date
from io import BytesIO
from textwrap import wrap

from core.word_templates import TEMPLATES, fill_template

from configuration.services import format_kampala_datetime
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.worksheet.datavalidation import DataValidation
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

NAVY = "1B2942"
GOLD = "C8A34C"
LINE = "DCE3ED"
HEADINGS = ["NO.", "ITEM / SPECIFICATION", "UOM", "QUANTITY", "UNIT COST", "TOTAL COST"]


def display_date(value):
    return date.fromisoformat(value).strftime("%d %B %Y") if value else ""


def school_header(content):
    schools = content.get("schools", [])
    if len(schools) == 1:
        school = schools[0]
        return [school["name"], school.get("address", ""), school.get("phone", "")]
    return [" / ".join(school["name"] for school in schools), "", ""]


def item_text(item, multiple_schools=False):
    parts = [item["name"], item.get("details", "")]
    parts.append(" · ".join(filter(None, [item.get("reference"), item.get("school") if multiple_schools else "", item.get("department")])))
    return "\n".join(filter(None, parts))


def excel_document(document):
    content = document.content
    heading = "REQUEST FOR PROPOSAL" if content.get("kind") == "RFP" else "REQUEST FOR QUOTATION"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Quotation"
    sheet.sheet_view.showGridLines = False
    for column, width in zip("ABCDEF", [7, 52, 13, 15, 19, 20]):
        sheet.column_dimensions[column].width = width
    for row, text in enumerate(["GREENHILL HOLDINGS", *school_header(content), document.title, heading], 1):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
        sheet.cell(row, 1, text).data_type = "s"
        sheet.row_dimensions[row].height = 25 if row in (1, 6) else 20
    sheet.merge_cells("A7:C7")
    sheet["A7"] = f"Reference: {document.reference}"
    sheet.merge_cells("D7:F7")
    sheet["D7"] = f'Date issued: {display_date(content["issued_on"])}'
    sheet["A8"] = "Supplier / business name:"
    sheet.merge_cells("A8:B8")
    sheet.merge_cells("C8:F8")
    sheet["C8"].protection = Protection(locked=False)
    sheet.merge_cells("A9:C9")
    sheet["A9"] = "Required delivery date: " + display_date(content.get("required_delivery_date"))
    sheet.merge_cells("D9:F9")
    sheet["D9"] = "Deliver to: " + (content.get("delivery_place") or content.get("location") or school_header(content)[0])
    sheet.merge_cells("A10:C10")
    sheet["A10"] = "Supplier's proposed delivery date:"
    sheet.merge_cells("D10:F10")
    sheet["D10"].protection = Protection(locked=False)
    header_row = 12
    for index, text in enumerate(HEADINGS, 1):
        sheet.cell(header_row, index, text)
    multiple = len(content.get("schools", [])) > 1
    for row, item in enumerate(content["items"], header_row + 1):
        for col, value in enumerate([row - header_row, item_text(item, multiple), item["unit"], item["quantity"]], 1):
            cell = sheet.cell(row, col, value)
            if isinstance(value, str):
                cell.data_type = "s"  # Untrusted names/specifications must never become formulas.
        sheet.cell(row, 6, f'=IF(E{row}="","",D{row}*E{row})')
        sheet.cell(row, 5).protection = Protection(locked=False)
        sheet.cell(row, 4).number_format = '#,##0'
        sheet.row_dimensions[row].height = max(65, min(180, 16 * (item_text(item, multiple).count("\n") + 3)))
    last_item = header_row + len(content["items"])
    subtotal = last_item + 1
    labels = ["Subtotal", "Discount", "VAT / tax", "Delivery / other charges", "TOTAL COST · UGX"]
    for row, label in enumerate(labels, subtotal):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
        sheet.cell(row, 1, label)
        sheet.row_dimensions[row].height = 25
    sheet.cell(subtotal, 6, f'=IF(COUNT(E13:E{last_item})=0,"",SUM(F13:F{last_item}))')
    for row in range(subtotal + 1, subtotal + 4):
        sheet.cell(row, 6).protection = Protection(locked=False)
    sheet.cell(subtotal + 4, 6, f'=IF(F{subtotal}="","",F{subtotal}-N(F{subtotal+1})+N(F{subtotal+2})+N(F{subtotal+3}))')
    notes_start = subtotal + 6
    notes = ["Complete the shaded fields in Uganda shillings (UGX).", "Payment terms:", "Offer valid until:",
             "Authorised supplier representative:", "Signature / stamp:", content.get("instructions", ""),
             "Return the completed file to Procurement."]
    for row, text in enumerate(notes, notes_start):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        sheet.cell(row, 1, text).data_type = "s"
        sheet.merge_cells(start_row=row, start_column=4, end_row=row, end_column=6)
        sheet.row_dimensions[row].height = 30 if row < notes_start + 5 else 45
        if notes_start < row < notes_start + 5:
            sheet.cell(row, 4).protection = Protection(locked=False)
    border = Border(*(Side(style="thin", color=LINE) for _ in range(4)))
    for row in sheet:
        for cell in row:
            cell.font = Font(name="Arial", size=10, color=NAVY)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if header_row <= cell.row <= subtotal + 4:
                cell.border = border
            if not cell.protection.locked:
                cell.fill = PatternFill("solid", fgColor="EDF5EA")
            if cell.column in (5, 6) and header_row < cell.row <= subtotal + 4:
                cell.number_format = '#,##0.00'
    for cell in sheet[header_row]:
        cell.fill = PatternFill("solid", fgColor=NAVY)
        cell.font = Font(name="Arial", size=9, bold=True, color="FFFFFF")
    for merged in sheet.merged_cells.ranges:
        if not sheet.cell(merged.min_row, merged.min_col).protection.locked:
            for row in sheet.iter_rows(min_row=merged.min_row, max_row=merged.max_row,
                                       min_col=merged.min_col, max_col=merged.max_col):
                for cell in row:
                    cell.protection = Protection(locked=False)
                    cell.fill = PatternFill("solid", fgColor="EDF5EA")
    for row in (1, 6):
        sheet.cell(row, 1).font = Font(name="Arial", size=18, bold=True, color=NAVY)
    sheet["A1"].border = Border(left=Side(style="thick", color=GOLD))
    sheet.cell(subtotal + 4, 1).font = Font(name="Arial", size=10, bold=True, color=NAVY)
    validation = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1=0, allow_blank=True)
    validation.errorTitle = "Enter a valid amount"
    validation.error = "Use zero or a positive number."
    validation.showErrorMessage = True
    validation.errorStyle = "stop"
    sheet.add_data_validation(validation)
    validation.add(f"E13:E{last_item}")
    validation.add(f"F{subtotal+1}:F{subtotal+3}")
    sheet.freeze_panes = "C13"
    sheet.print_title_rows = "1:12"
    sheet.print_options.horizontalCentered = True
    sheet.page_setup.orientation = "portrait"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.print_area = f"A1:F{notes_start + len(notes) - 1}"
    sheet.oddFooter.center.text = document.reference + " · Page &P of &N"
    sheet.protection.sheet = True  # No password: protects requirements from accidental edits.
    output = BytesIO()
    workbook.save(output)
    return output.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def document_fields(document):
    c = document.content
    schools = school_header(c)
    proposal = c.get("kind") == "RFP"

    def deadline(key):
        return format_kampala_datetime(c[key]) if c.get(key) else "See invitation"

    contact = c.get("contact_details") or ""
    fields = {
        "reference": document.reference, "issue_date": display_date(c.get("issued_on")),
        "deadline": deadline("closing_at"), "opening_datetime": deadline("opening_at"),
        "supplier_name": c.get("supplier_name") or "", "currency": c.get("currency") or "UGX",
        "contact_name": c.get("contact_name") or schools[0] or "Procurement",
        "contact_email": contact if "@" in contact else "",
        "contact_phone": ("" if "@" in contact else contact) or schools[2],
        "subtotal": "", "discount": "", "tax": "", "charges": "", "grand_total": "", "offer_validity": "",
    }
    items = c.get("items", [])
    name = "service" if proposal else "item"
    pricing = [{
        name + "1": item["name"], "specification1": item_text(item, True).partition("\n")[2],
        "uom1": item.get("unit") or "", "qty1": item["quantity"], "price1": "", "total1": "",
    } for item in items]
    groups = {"{{qty": pricing}
    if not proposal:
        fields.update(
            procurement_subject=document.title,
            delivery_location=c.get("delivery_place") or c.get("location") or schools[0] or "See invitation",
            required_delivery_date=display_date(c.get("required_delivery_date")) or "Not specified",
            specification_attachments=c.get("instructions") or "See invitation",
            proposed_delivery_date="", supplier_quote_reference="",
        )
        return fields, groups

    groups["{{deliverable"] = [{
        "deliverable1": entry["name"], "acceptance1": entry.get("acceptance") or "",
        "milestone_date1": display_date(entry.get("target_date") or c.get("finish_by")),
    } for entry in c.get("deliverables") or items]
    criteria = [{"criterion1": entry["name"], "weight1": f"{entry['weight']}%"} for entry in c.get("criteria", [])]
    if c.get("price_weight") is not None:
        criteria.append({"criterion1": "Price", "weight1": f"{c['price_weight']}%"})
    if c.get("pass_mark") is not None:
        criteria.append({"criterion1": "Quality pass mark", "weight1": f"{c['pass_mark']}/100"})
    groups["{{criterion"] = criteria or [{"criterion1": "See invitation", "weight1": ""}]
    submissions = [entry["name"] + (" (required)" if entry.get("required") else " (optional)")
                   for entry in c.get("submission_items", [])]
    fields.update(
        project_title=c.get("work_title") or document.title,
        project_background=c.get("overview") or document.title,
        project_objectives="\n".join(row["deliverable1"] for row in groups["{{deliverable"]),
        scope_of_services="\n".join(item["name"] for item in items),
        technical_requirements="\n".join(row["specification1"] for row in pricing if row["specification1"]),
        service_location=c.get("location") or schools[0], duration_and_start=c.get("work_window") or "See invitation",
        technical_attachments="\n".join(filter(None, [c.get("instructions"), *submissions])) or "See invitation",
        supplier_proposal_reference="", pricing_basis_and_assumptions="", exclusions_and_optional_costs="",
        proposed_start_date="", proposed_completion="", financial_attachments="",
        supplier_contact_and_role="", supplier_contact_details="",
    )
    return fields, groups


def word_document(document):
    fields, groups = document_fields(document)
    template = TEMPLATES / ("RFP.docx" if document.content.get("kind") == "RFP" else "RFQ.docx")
    result = fill_template(template.read_bytes(), fields, row_groups=groups)
    return result, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def pdf_document(document):
    """Mirror the Word sections, keeping commercial responses in the supplier portal."""
    content = document.content
    writer = PdfWriter()
    fonts = {}
    for key, name in (("F1", "Helvetica"), ("F2", "Helvetica-Bold")):
        fonts[NameObject('/' + key)] = writer._add_object(DictionaryObject({
            NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/' + name), NameObject('/Encoding'): NameObject('/WinAnsiEncoding'),
        }))
    commands = []
    page_number = 1

    def literal(value):
        return str(value).replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')

    def text(x, y, value, size=9, bold=False, color='0.10 0.17 0.29'):
        commands.append(f'BT /F{2 if bold else 1} {size} Tf {color} rg {x} {y} Td ({literal(value)}) Tj ET')

    def rect(x, y, width, height, color):
        commands.append(f'{color} rg {x} {y} {width} {height} re f')

    def finish():
        page = writer.add_blank_page(width=595, height=842)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject(fonts)})
        text(42, 26, f'GREENHILL / {document.reference} / Page {page_number}', 8, color='0.40 0.48 0.58')
        stream = DecodedStreamObject()
        stream.set_data('\n'.join(commands).encode('cp1252', errors='replace'))
        page[NameObject('/Contents')] = writer._add_object(stream)

    fields, groups = document_fields(document)
    proposal = content.get("kind") == "RFP"
    title = "REQUEST FOR PROPOSAL" if proposal else "REQUEST FOR QUOTATION"

    def header():
        text(42, 795, "GREENHILL HOLDINGS", 17, True)
        text(42, 779, "PROCUREMENT / " + ("SENT" if content.get("sent") else "PREPARED"), 9, True)
        text(365, 789, title, 12, True)
        text(365, 775, document.reference, 9)
        return 754

    y = header()

    def reserve(height):
        nonlocal y, page_number
        if y - height < 46:
            finish()
            page_number += 1
            commands.clear()
            y = header()

    def heading(label):
        nonlocal y
        reserve(48)
        y -= 21
        rect(42, y, 511, 20, "0.09 0.18 0.29")
        text(50, y + 6, label, 9, True, "1 1 1")
        y -= 4

    def line(label, value):
        nonlocal y
        for part in f"{label}: {value}".splitlines():
            for segment in wrap(part, 87):
                reserve(13)
                y -= 13
                text(49, y, segment)
        y -= 5

    def contact():
        heading("PROCUREMENT CONTACT")
        line(fields["contact_name"], " / ".join(filter(None, [fields["contact_email"], fields["contact_phone"]])) or "Supplier portal")

    def pricing():
        nonlocal y
        heading("05  SERVICE PRICING" if proposal else "02  ITEMS, SPECIFICATIONS AND PRICING")
        description = "SERVICE / DELIVERABLE" if proposal else "ITEM / SPECIFICATION"
        for x, label in ((49, "NO."), (78, description), (304, "UOM"), (355, "QTY"), (403, "UNIT PRICE"), (484, "LINE TOTAL")):
            text(x, y - 11, label, 8, True)
        y -= 17
        for index, row in enumerate(groups["{{qty"], 1):
            reserve(27)
            rect(42, y - 17, 511, 17, "0.94 0.96 0.95")
            text(49, y - 13, f"{index:02}", 9, True)
            text(304, y - 13, row["uom1"], 8)
            text(355, y - 13, row["qty1"], 8)
            text(403, y - 13, "____________", 8)
            text(484, y - 13, "____________", 8)
            name = row["service1" if proposal else "item1"]
            for part in (name + "\n" + row["specification1"]).splitlines():
                for segment in wrap(part, 40):
                    reserve(13)
                    y -= 13
                    text(78, y, segment)
            y -= 7
        reserve(85)
        for label in ("Subtotal", "Discount", "VAT / tax", "Delivery / other charges", "Grand total"):
            y -= 15
            text(308, y, label, 9, label == "Grand total")
            text(448, y, "__________________")
        y -= 6

    heading("01 / PROJECT BRIEF" if proposal else "SUPPLIER ENQUIRY")
    line("Project" if proposal else "Subject", fields["project_title" if proposal else "procurement_subject"])
    line("Issue date", fields["issue_date"])
    reserve(32)
    text(49, y - 12, "SUBMISSION DEADLINE", 9, True)
    text(49, y - 25, fields["deadline"], 10, True)
    y -= 31
    line("Bid opening", fields["opening_datetime"])
    blank = "________________________"
    if proposal:
        heading("01  CONTEXT AND INTENDED OUTCOMES")
        line("Project background", fields["project_background"])
        line("Objectives and expected outcomes", fields["project_objectives"])
        heading("02  SCOPE AND TECHNICAL REQUIREMENTS")
        line("Scope of services", fields["scope_of_services"])
        line("Technical requirements and standards", fields["technical_requirements"])
        heading("03  DELIVERABLES AND MILESTONES")
        for row in groups["{{deliverable"]:
            reserve(42)
            line("Deliverable", row["deliverable1"])
            acceptance = row["acceptance1"] or "See scope"
            target = row["milestone_date1"] or "See invitation"
            line("Acceptance requirement", f"{acceptance}  /  Target date: {target}")
        line("Service location", fields["service_location"])
        line("Duration / start date", fields["duration_and_start"])
        heading("04  EVALUATION CRITERIA")
        for row in groups["{{criterion"]:
            line(row["criterion1"], row["weight1"])
        line("Supporting documents and terms of reference", fields["technical_attachments"])
        contact()
        finish()
        page_number += 1
        commands.clear()
        y = header()
        heading("02 / FINANCIAL PROPOSAL - COMMERCIAL SCHEDULE")
        line("Supplier / service provider", fields["supplier_name"] or blank)
        line("Supplier proposal reference", blank)
        line("Project", fields["project_title"])
        line("Proposal currency", fields["currency"])
        pricing()
        heading("06  BASIS OF PRICING")
        line("Cost breakdown and assumptions", blank)
        line("Exclusions and optional costs", blank)
        heading("07  IMPLEMENTATION AND VALIDITY")
        line("Proposed commencement", blank)
        line("Proposed completion / duration", blank)
        line("Offer validity", blank)
        line("Financial attachments", blank)
        heading("08  SUPPLIER CONTACT")
        line("Contact name and role", blank)
        line("Email / telephone", blank)
    else:
        heading("01  SUPPLIER AND DELIVERY")
        line("Supplier / business name", fields["supplier_name"] or blank)
        line("Delivery location", fields["delivery_location"])
        line("Required delivery date", fields["required_delivery_date"])
        line("Quotation currency", fields["currency"])
        pricing()
        heading("03  QUOTATION PARTICULARS")
        line("Supplier proposed delivery", blank)
        line("Offer validity", blank)
        line("Supplier quotation reference", blank)
        line("Specifications / attachments", fields["specification_attachments"])
        contact()
    finish()
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), 'application/pdf'


def generate_quotation_file(document, format):
    if format == 'pdf':
        return pdf_document(document)
    return excel_document(document) if format == "xlsx" else word_document(document)
