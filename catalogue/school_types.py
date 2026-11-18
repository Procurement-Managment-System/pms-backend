"""School-type applicability independent of present or future campus IDs."""
from rest_framework.exceptions import ValidationError

SCHOOL_TYPES = ('nursery', 'primary', 'secondary')
SOURCE_TYPES = {'nursery': 'nursery', 'primary': 'primary', 'sec schools': 'secondary'}


def validate_school_types(value):
    if not isinstance(value, list) or any(not isinstance(v, str) or v not in SCHOOL_TYPES for v in value):
        raise ValidationError('Choose Nursery, Primary or Secondary.')
    return sorted(set(value))


def merge_school_types(first, second):
    # A shared occurrence makes this same identity available to every type.
    return sorted(set(first) | set(second)) if first and second else []
