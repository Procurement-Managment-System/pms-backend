"""Downloadable workbook matching the supported named item budget import."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADERS = [
    'School', 'Campus', 'Department', 'Cost centre', 'Item name', 'Unit of measure',
    'Unit cost', 'Maximum annual qty', 'Estimated annual amount', 'Period start', 'Period end', 'Section', 'Shared department',
]


def budget_template():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Budget lines'
    sheet.append(HEADERS)
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(HEADERS))}1'
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='5040C8')
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    sheet.row_dimensions[1].height = 32
    for index, width in enumerate([27, 20, 26, 30, 34, 20, 17, 22, 24, 18, 18, 24, 22], 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row in range(2, 502):
        for col in (10, 11):
            sheet.cell(row, col).number_format = 'yyyy-mm-dd'
    guide = workbook.create_sheet('Instructions')
    instructions = [
        ('Purpose', 'Enter one item per row on Budget lines. Upload this workbook from Budget submissions.'),
        ('School and campus', 'Enter the registered school name. If its name includes a campus, you may put the school and campus in separate columns.'),
        ('Department and cost centre', 'Use active, approved department and cost centre names for the school.'),
        ('Section', 'Optional. Use the section name shown under the selected school.'),
        ('Shared department', 'Optional. Enter Yes once for an item limit shared across the department. Use a cost centre shared by its schools and leave Section blank.'),
        ('Multiple schools', 'Include each school on its own rows in one workbook. Leave the school filter clear when uploading a workbook for several schools.'),
        ('Item and unit', 'Use the exact approved catalogue item name and its unit of measure.'),
        ('Annual amount', 'Enter the amount as unit cost multiplied by maximum annual quantity. Save the workbook in Excel so calculated values are stored.'),
        ('Period', 'Enter valid start and end dates within the chosen financial year.'),
        ('Review', 'The upload preview shows excluded cost centres and their total. Check the figures before sending for approval.'),
        ('Monthly detail', 'This template captures annual item limits. Monthly plans, assumptions and original spreadsheet notes are not imported by this format.'),
    ]
    guide.append(['Field', 'Instructions'])
    for row in instructions:
        guide.append(row)
    guide.column_dimensions['A'].width = 25
    guide.column_dimensions['B'].width = 105
    for row in guide:
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
        if row[0].row > 1:
            guide.row_dimensions[row[0].row].height = 30
    for cell in guide[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='5040C8')
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    stream.seek(0)
    return stream
