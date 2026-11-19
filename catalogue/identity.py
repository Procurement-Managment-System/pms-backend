"""Conservative name cleanup: preserve specifications, sizes and packaging."""
import re
import unicodedata


def clean_name(value):
    name = unicodedata.normalize('NFKC', str(value or ''))
    name = re.sub(r'^\s*[-•·]\s*', '', name)
    return re.sub(r'\s+', ' ', name).strip()


def name_key(value):
    return clean_name(value).casefold()


def is_context_heading(value):
    """Periods/class levels describe source context, not catalogue categories."""
    return bool(re.fullmatch(
        r'(?:daily|weekly|monthly|termly|quarterly|annually|yearly|per term|'
        r'term\s+(?:[1-3]|I{1,3})|day\s*\d+|\d+\s*days?|'
        r'primary\s+(?:one|two|three|four|five|six|seven))',
        clean_name(value), re.IGNORECASE,
    ))
