import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def copy_department_heads(apps, schema_editor):
    departments = apps.get_model("departments", "Department").objects.using(schema_editor.connection.alias)
    departments.filter(head__isnull=False).update(reviewer_head=models.F("head"))


class Migration(migrations.Migration):
    dependencies = [
        ("departments", "0014_shared_department_reviewer_staff"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="department",
            name="reviewer_head",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name="+", to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(copy_department_heads, migrations.RunPython.noop),
    ]
