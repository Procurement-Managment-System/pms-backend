from django.db import migrations


def seed_budget_alert_settings(apps, schema_editor):
    settings = apps.get_model("configuration", "SystemSetting").objects.using(schema_editor.connection.alias)
    for key, label, value, value_type in (
        ("budget.alert_high_usage_percent", "High budget usage threshold (%)", "50", "decimal"),
        ("budget.alert_repeat_days", "Budget alert repeat interval (days)", "1", "integer"),
    ):
        settings.get_or_create(
            key=key,
            defaults={"label": label, "value": value, "value_type": value_type, "group": "notifications"},
        )


class Migration(migrations.Migration):
    dependencies = [("configuration", "0018_prioritize_specific_routes")]
    operations = [migrations.RunPython(seed_budget_alert_settings, migrations.RunPython.noop)]
