"""Administrator settings for budget usage alerts."""

from decimal import Decimal, InvalidOperation


HIGH_USAGE_PERCENT = "budget.alert_high_usage_percent"
REPEAT_DAYS = "budget.alert_repeat_days"


def parse_budget_alert_value(key, raw, value_type):
    if key == HIGH_USAGE_PERCENT:
        value = Decimal(raw)
        if value_type != "decimal" or not value.is_finite() or not 0 <= value <= 100:
            raise ValueError("Enter a decimal percentage from 0 to 100.")
        return value
    value = int(raw)
    if value_type != "integer" or value < 1:
        raise ValueError("Enter a positive whole number of days.")
    return value


def configured_budget_alert_value(key):
    from .models import SystemSetting

    record = SystemSetting.objects.filter(key=key).values_list("value", "value_type").first()
    if record is None:
        return None
    try:
        return parse_budget_alert_value(key, *record)
    except (InvalidOperation, ValueError):
        return None
