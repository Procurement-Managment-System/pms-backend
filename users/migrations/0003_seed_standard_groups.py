from django.db import migrations


STANDARD_GROUPS = ("Supplier", "Store Manager")


def create_standard_groups(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    manager = Group.objects.using(schema_editor.connection.alias)
    for name in STANDARD_GROUPS:
        manager.get_or_create(name=name)


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("users", "0002_user_profile"),
    ]

    operations = [
        migrations.RunPython(create_standard_groups, migrations.RunPython.noop),
    ]
