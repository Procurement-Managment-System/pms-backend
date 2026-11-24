from django.db import migrations


def create_auditor_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    manager = Group.objects.using(schema_editor.connection.alias)
    manager.get_or_create(name="Auditor")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("users", "0003_seed_standard_groups"),
    ]

    operations = [
        migrations.RunPython(create_auditor_group, migrations.RunPython.noop),
    ]
