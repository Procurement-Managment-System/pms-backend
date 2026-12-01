"""SQL expressions for display codes that Python builds with zero padding."""

from django.db.models import Case, CharField, Value, When
from django.db.models.functions import Cast, Concat, LPad


def padded_code(prefix, field, width):
    """SQL for Python's f"{prefix}{value:0{width}d}" (LPAD alone would truncate)."""
    return Concat(
        Value(prefix),
        Case(
            When(**{f"{field}__gte": 10 ** width}, then=Cast(field, CharField())),
            default=LPad(Cast(field, CharField()), width, Value("0")),
            output_field=CharField(),
        ),
        output_field=CharField(),
    )
