"""Word package rendering shared by procurement documents."""
import re
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

TEMPLATES = Path(__file__).with_name("document_templates")


def _placeholder_pattern(name):
    """Matches {{name}} even when Word splits it across formatting runs."""
    gap = r"(?:<[^>]+>)*"
    chars = gap.join(re.escape(char) for char in "{{") + gap + r"\s*" + gap
    chars += gap.join(re.escape(char) for char in name) + gap + r"\s*" + gap
    chars += gap.join(re.escape(char) for char in "}}")
    return re.compile(chars)


def _xml_text(value):
    """Escaped text; new lines become Word line breaks inside the same run."""
    return '</w:t><w:br/><w:t xml:space="preserve">'.join(escape(part) for part in str(value).split("\n"))


def fill_template(data, values, *, rows=None, marker=None):
    """Keep Word styles, logo and page fields. Repeat only the designated sample rows."""

    source = ZipFile(BytesIO(data))
    output = BytesIO()
    with source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if re.match(r"word/(document|header\d*|footer\d*)\.xml$", item.filename):
                xml = content.decode("utf-8")
                if marker and item.filename == "word/document.xml":
                    examples = [row for row in re.findall(r"<w:tr\b.*?</w:tr>", xml, re.S) if marker in row]
                    if examples:
                        expanded = []
                        for index, row in enumerate(rows or [{}], 1):
                            copy = examples[0].replace(">01</w:t>", f">{index:02}</w:t>")
                            for key, value in row.items():
                                copy = _placeholder_pattern(key).sub(lambda _: _xml_text(value), copy)
                            expanded.append(copy)
                        xml = xml.replace(examples[0], "".join(expanded), 1)
                        for example in examples[1:]:
                            xml = xml.replace(example, "", 1)
                for name, value in values.items():
                    xml = _placeholder_pattern(name).sub(lambda _match, v=value: _xml_text(v), xml)
                content = xml.encode("utf-8")
            target.writestr(item, content)
    return output.getvalue()
