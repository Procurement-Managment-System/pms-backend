"""Editable supplier quotation templates; internal estimates never enter these files."""
from datetime import date
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
from textwrap import wrap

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
    for row, text in enumerate(["GREENHILL SCHOOLS", *school_header(content), document.title, heading], 1):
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


def paragraph(text, bold=False, size=20, color=NAVY, shaded=False):
    runs = "".join(f'<w:r><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/>{"<w:b/>" if bold else ""}<w:sz w:val="{size}"/><w:color w:val="{color}"/></w:rPr><w:t xml:space="preserve">{escape(line)}</w:t><w:br/></w:r>' for line in str(text).split("\n"))
    shading = f'<w:shd w:fill="{NAVY}"/>' if shaded else ''
    return f'<w:p><w:pPr>{shading}<w:spacing w:before="100" w:after="100"/></w:pPr>{runs}</w:p>'


def word_document(document):
    content = document.content
    heading = "REQUEST FOR PROPOSAL" if content.get("kind") == "RFP" else "REQUEST FOR QUOTATION"
    body = [paragraph("GREENHILL SCHOOLS", True, 36), *[paragraph(value, index == 0) for index, value in enumerate(school_header(content)) if value],
            paragraph(heading, True, 32, "FFFFFF", shaded=True), paragraph(f"Reference: {document.reference}     Date issued: {display_date(content['issued_on'])}"),
            paragraph("Submission deadline: " + (format_kampala_datetime(content["closing_at"]) if content.get("closing_at") else "see your invitation"), True, 24),
            paragraph("Deliver to: " + (content.get("location") or ", ".join(s.get("name", "") for s in content.get("schools", [])) or "as stated by Procurement")),
            paragraph("Supplier / business name: __________________________________________", True),
            paragraph("Required delivery date: " + display_date(content.get("required_delivery_date")), True),
            paragraph("Supplier's proposed delivery date: _________________________________")]
    widths = [500, 4400, 1000, 1200, 1500, 1500]
    def cell(text, width, header=False, span=1):
        shade = f'<w:shd w:fill="{NAVY}"/>' if header else ""
        return f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/><w:gridSpan w:val="{span}"/>{shade}</w:tcPr>{paragraph(text, header, 18, "FFFFFF" if header else NAVY)}</w:tc>'
    borders = ''.join(f'<w:{side} w:val="single" w:sz="6" w:color="{LINE}"/>' for side in ['top', 'left', 'bottom', 'right', 'insideH', 'insideV'])
    table = [f'<w:tbl><w:tblPr><w:tblW w:w="{sum(widths)}" w:type="dxa"/><w:tblLayout w:type="fixed"/><w:tblBorders>{borders}</w:tblBorders></w:tblPr><w:tblGrid>' + ''.join(f'<w:gridCol w:w="{width}"/>' for width in widths) + '</w:tblGrid>',
             '<w:tr><w:trPr><w:tblHeader/></w:trPr>' + ''.join(cell(value, width, True) for value, width in zip(HEADINGS, widths)) + '</w:tr>']
    for number, item in enumerate(content["items"], 1):
        values = [number, item_text(item, len(content.get("schools", [])) > 1), item["unit"], item["quantity"], "", ""]
        table.append('<w:tr><w:trPr><w:trHeight w:val="850" w:hRule="atLeast"/></w:trPr>' + ''.join(cell(value, width) for value, width in zip(values, widths)) + '</w:tr>')
    for label in ["Subtotal", "Discount", "VAT / tax", "Delivery / other charges", "TOTAL COST · UGX"]:
        table.append('<w:tr>' + cell(label, sum(widths[:5]), span=5) + cell("", widths[5]) + '</w:tr>')
    body.append(''.join(table) + '</w:tbl>')
    body.extend(paragraph(text) for text in ["Prices to be completed by the supplier in Uganda shillings (UGX), including all taxes and delivery unless shown separately.",
                "Payment terms: _____________________     Offer valid until: _____________________"])
    body.append(paragraph("How to respond", True))
    body.extend(paragraph(text) for text in [
        "1. Submit your quotation in the GreenHill supplier portal (the link in your invitation email) before the deadline.",
        '2. Enter a unit cost for every item you can supply; write "Not quoted" for any you cannot.',
        "3. Attach this form signed and stamped, with any brochures or certificates asked for.",
        "4. Ask questions through Clarifications in the portal; late quotations are not considered."])
    if content.get("instructions"):
        body.extend([paragraph("Instructions from Procurement", True), paragraph(content["instructions"])])
    body.extend(paragraph(text, True) for text in ["Authorised supplier representative: _________________________________________",
                "Signature and stamp: ______________________________     Date: ____________________"])
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr("word/document.xml", '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + ''.join(body) + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="800" w:right="900" w:bottom="800" w:left="900"/></w:sectPr></w:body></w:document>')
    return output.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def pdf_document(document):
    """Supplier copy with request requirements and empty pricing cells."""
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

    def continuation():
        text(42, 797, 'GREENHILL SCHOOLS', 20, True)
        text(468, 797, 'PROCUREMENT', 9, True)
        text(468, 783, 'SUPPLIER COPY', 8)
        text(42, 770, f"{'Request for proposal' if content.get('kind') == 'RFP' else 'Request for quotation'} {document.reference} (continued)", 9, True)
        return 745

    def start():
        text(42, 797, 'GREENHILL SCHOOLS', 20, True)
        for index, line in enumerate(filter(None, school_header(content))):
            text(42, 778 - index * 12, line, 9)
        text(468, 797, 'PROCUREMENT', 9, True)
        text(468, 783, 'SUPPLIER COPY', 8)
        text(468, 771, 'SENT' if content.get('sent') else 'PREPARED', 8, True)
        rect(42, 690, 511, 58, '0.09 0.16 0.27')
        rect(42, 690, 4, 58, '0.77 0.60 0.29')
        text(56, 726, 'REQUEST FOR', 11, True, '1 1 1')
        text(56, 703, 'PROPOSAL' if content.get('kind') == 'RFP' else 'QUOTATION', 19, True, '1 1 1')
        text(375, 726, 'REFERENCE NUMBER', 8, True, '1 1 1')
        text(375, 710, document.reference, 10, True, '1 1 1')
        text(375, 698, 'Issued ' + display_date(content.get('issued_on')), 8, color='1 1 1')
        # UAT 22 Dec: the deadline, where to deliver and who is asking come first.
        text(42, 672, 'SUBMISSION DEADLINE', 8, True)
        text(42, 659, format_kampala_datetime(content["closing_at"]) if content.get("closing_at") else 'See your invitation', 11, True, '0.62 0.16 0.12')
        if content.get("opening_at"):
            text(300, 672, 'BIDS OPENED', 8, True)
            text(300, 659, format_kampala_datetime(content["opening_at"]), 9)
        text(42, 638, 'REQUESTING SCHOOL / BUSINESS UNIT', 8, True)
        text(42, 626, ', '.join(s.get('name', '') for s in content.get('schools', [])) or 'Greenhill Schools', 9)
        text(300, 638, 'DELIVER TO', 8, True)
        text(300, 626, content.get('location') or ', '.join(s.get('name', '') for s in content.get('schools', [])) or 'As stated by Procurement', 9)
        text(42, 604, 'SUPPLIER / BUSINESS NAME: __________________________________________', 9, True)
        rect(42, 563, 511, 29, '0.93 0.95 0.97')
        text(50, 580, 'REQUIRED DELIVERY DATE', 8, True)
        text(50, 568, display_date(content.get('required_delivery_date')) or 'Not specified', 9)
        text(300, 580, 'SUPPLIER PROPOSED DATE', 8, True)
        text(300, 568, '_________________________', 9)
        text(42, 543, 'ITEMS & SPECIFICATIONS', 10, True)
        rect(42, 518, 511, 18, '0.09 0.16 0.27')
        for x, label in ((48, 'NO.'), (75, 'ITEM / SPECIFICATION'), (330, 'UOM'), (380, 'QTY'), (420, 'UNIT COST'), (485, 'TOTAL COST')):
            text(x, 524, label, 7, True, '1 1 1')
        return 518

    y = start()
    for number, item in enumerate(content['items'], 1):
        lines = []
        for line in item_text(item, len(content.get('schools', [])) > 1).splitlines():
            lines.extend(wrap(line, width=43, break_long_words=True) or [''])
        while lines:
            if y < 115:
                finish(); page_number += 1; commands.clear(); y = start()
            count = min(len(lines), max(1, int((y - 95) // 12) - 1))
            current, lines = lines[:count], lines[count:]
            height = max(32, len(current) * 12 + 12)
            rect(42, y - height, 511, height - 1, '0.96 0.97 0.98' if number % 2 == 0 else '1 1 1')
            text(48, y - 15, str(number).zfill(2), 9)
            for index, line in enumerate(current):
                text(75, y - 15 - index * 12, line, 9, bold=index == 0)
            text(330, y - 15, item.get('unit', ''), 9)
            text(380, y - 15, item['quantity'], 9)
            y -= height
    if y < 180:
        finish(); page_number += 1; commands.clear(); y = start()
    for label in ('Subtotal', 'Discount', 'VAT / tax', 'Delivery / other charges', 'TOTAL QUOTATION · UGX'):
        y -= 18
        rect(300, y, 253, 17, '0.09 0.16 0.27' if label.startswith('TOTAL') else '0.94 0.96 0.98')
        text(308, y + 5, label, 8, label.startswith('TOTAL'), '1 1 1' if label.startswith('TOTAL') else '0.10 0.17 0.29')
    y -= 26
    terms = content.get("payment_terms") or "Supplier to state"
    validity = content.get("price_valid_days")
    closing = format_kampala_datetime(content["closing_at"]) if content.get("closing_at") else "the deadline"
    lines = [
        ("TERMS", True),
        (f"Payment terms: {terms}", False),
        (f"Offer validity: {validity} days" if validity else "Offer valid until: ______________________ (supplier to state)", False),
        ("Prices in Uganda shillings (UGX), including all taxes and delivery unless shown separately above.", False),
        ("", False),
        ("HOW TO RESPOND", True),
        (f"1. Submit your quotation in the GreenHill supplier portal (the link in your invitation email) before {closing}.", False),
        ("2. Enter a unit cost for every item you can supply; write \"Not quoted\" for any you cannot.", False),
        ("3. Attach this form signed and stamped, with any brochures or certificates asked for.", False),
        ("4. Ask questions through Clarifications in the portal; late quotations are not considered.", False),
    ]
    if content.get('instructions'):
        lines += [("", False), ("INSTRUCTIONS FROM PROCUREMENT", True)]
        lines += [(part, False) for original in content['instructions'].splitlines() for part in (wrap(original, width=92) or [''])]
    lines += [("", False), ("Authorised supplier representative: ____________________________________", True),
              ("Signature and stamp: ______________________________     Date: ____________________", True)]
    for line, bold in lines:
        for part in (wrap(line, width=96) or ['']) if not bold else [line]:
            if y < 55:
                finish(); page_number += 1; commands.clear(); y = continuation()
            text(42, y, part, 9, bold)
            y -= 14 if bold else 12
    finish()
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), 'application/pdf'


def generate_quotation_file(document, format):
    if format == 'pdf':
        return pdf_document(document)
    return excel_document(document) if format == "xlsx" else word_document(document)
