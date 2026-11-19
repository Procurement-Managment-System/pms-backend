"""Business boundaries shared by catalogue and budget input paths."""
import re


PAYROLL = re.compile(
    r"\b(salar(?:y|ies)|wages?|payroll|allowances?|gratuity|pensions?|nssf|"
    r"retirement(?:\s*(?:&|and)\s*terminal)?\s+benefits|terminal\s+benefits|staff\s+children\s+subsidy)\b",
    re.IGNORECASE,
)


def is_payroll(*labels):
    """Match payroll labels, without excluding all staff goods and services."""
    return any(PAYROLL.search(str(label or '')) for label in labels)
