"""Log formatting that never writes credentials or session values."""

import logging
import re

_SECRET_KEYS = (
    r"password|passwd|pwd|secret|token|api[_-]?key|authorization|cookie|"
    r"sessionid|session[_-]?key|csrftoken|csrf[_-]?token|"
    r"greenhill_pms_sessionid|greenhill_pms_csrftoken"
)
_KEY_VALUE = re.compile(
    rf"(?i)(?P<key>[\"']?\b[\w-]*(?:{_SECRET_KEYS})[\w-]*[\"']?\s*[:=]\s*)(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;&}}]+)"
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^:/\s@]+:)[^@\s]+@")
REDACTED = "[redacted]"


def redact(text):
    text = _URL_CREDENTIALS.sub(rf"\1{REDACTED}@", text)
    text = _BEARER.sub(lambda match: f"{match.group(1)} {REDACTED}", text)
    return _KEY_VALUE.sub(lambda match: f"{match.group('key')}{REDACTED}", text)


class RedactingFormatter(logging.Formatter):
    """Format normally, including tracebacks, then redact secret values."""

    def format(self, record):
        return redact(super().format(record))
