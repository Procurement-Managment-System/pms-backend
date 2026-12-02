from django.db import migrations


STATUS_MAP = {
    "open": "awaiting_reply",
    "in_progress": "awaiting_reply",
    "resolved": "to_review",
    "closed": "closed",
}

REVERSE_STATUS_MAP = {
    "awaiting_reply": "open",
    "to_review": "resolved",
    "closed": "closed",
}


def forwards(apps, schema_editor):
    AuditFinding = apps.get_model("audit", "AuditFinding")
    for old, new in STATUS_MAP.items():
        AuditFinding.objects.filter(status=old).update(status=new)


def backwards(apps, schema_editor):
    AuditFinding = apps.get_model("audit", "AuditFinding")
    for old, new in REVERSE_STATUS_MAP.items():
        AuditFinding.objects.filter(status=old).update(status=new)


class Migration(migrations.Migration):

    dependencies = [
        ("audit", "0004_auditfinding_audit_log_auditfinding_closed_at_and_more"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
