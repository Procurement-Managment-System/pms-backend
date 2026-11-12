"""Bounded table extraction shared by catalogue and budget imports."""
import csv
import io
import re
from itertools import islice
from pathlib import Path
from zipfile import ZipFile, BadZipFile
from xml.etree import ElementTree
from rest_framework.exceptions import ValidationError
from pypdf.errors import PdfReadError


def read_document_table(upload):
    if not upload or not upload.size:
        raise ValidationError({"file": "Choose a document containing a table."})
    if upload.size > 10 * 1024 * 1024:
        raise ValidationError({"file": "Use a file smaller than 10 MB."})
    extension = Path(upload.name).suffix.lower()
    try:
        if extension == ".csv":
            content = upload.read().decode("utf-8-sig")
            try:
                dialect = csv.Sniffer().sniff(content[:8192], delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            table = list(islice(csv.reader(io.StringIO(content), dialect), 2002))
        elif extension in {".xlsx", ".docx"}:
            with ZipFile(upload) as archive:
                if (
                    sum(info.file_size for info in archive.infolist())
                    > 40 * 1024 * 1024
                ):
                    raise ValidationError(
                        {"file": "The document is too large when unpacked."}
                    )
                if extension == ".docx":
                    root = ElementTree.fromstring(archive.read("word/document.xml"))
                    ns = {
                        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                    }
                    table = [
                        [
                            " ".join(
                                "".join(paragraph.itertext()).strip()
                                for paragraph in cell.findall("w:p", ns)
                            )
                            for cell in row.findall("w:tc", ns)
                        ]
                        for row in root.findall(".//w:tr", ns)
                    ]
            if extension == ".xlsx":
                from openpyxl import load_workbook

                upload.seek(0)
                workbook = load_workbook(upload, read_only=True, data_only=True)
                try:
                    sheet = workbook.worksheets[0]
                    if sheet.max_row and sheet.max_row > 2001:
                        raise ValidationError(
                            {"file": "Use at most 2,000 rows per upload."}
                        )
                    table = list(islice(sheet.iter_rows(values_only=True), 2002))
                finally:
                    workbook.close()
        elif extension == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(upload)
            if reader.is_encrypted or len(reader.pages) > 100:
                raise ValidationError(
                    {"file": "Use an unencrypted PDF with at most 100 pages."}
                )
            text = "\n".join(
                page.extract_text(extraction_mode="layout") or ""
                for page in reader.pages
            )
            if not text.strip():
                raise ValidationError(
                    {
                        "file": "This PDF has no selectable text. Export its table as Excel or CSV."
                    }
                )
            table = [
                re.split(r"\s*\|\s*|\t| {2,}", line.strip())
                for line in text.splitlines()
                if line.strip()
            ]
        else:
            raise ValidationError(
                {
                    "file": "Upload CSV, Excel (.xlsx), Word (.docx), or a text-based PDF."
                }
            )
    except ValidationError:
        raise
    except (
        ValueError,
        KeyError,
        BadZipFile,
        UnicodeError,
        csv.Error,
        ElementTree.ParseError,
        PdfReadError,
        OSError,
    ) as exc:
        raise ValidationError(
            {
                "file": "The document could not be read. Check its format and table headings."
            }
        ) from exc
    finally:
        upload.seek(0)
    table = [row for row in table if any(str(cell or "").strip() for cell in row)]
    if not table or len(table) > 2001:
        raise ValidationError({"file": "Include a header and at most 2,000 rows."})
    return table
