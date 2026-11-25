from django.db import migrations


def mark_budget_alerts(apps, schema_editor):
    """Budget usage alerts were created with the default "general" event."""
    Notification = apps.get_model("notifications", "Notification")
    Notification.objects.using(schema_editor.connection.alias).filter(
        related_type="configuration.BudgetItem", event="general",
    ).update(event="budget_exhaustion")


class Migration(migrations.Migration):
    dependencies = [("notifications", "0014_alter_notification_event_and_more")]
    operations = [migrations.RunPython(mark_budget_alerts, migrations.RunPython.noop)]
