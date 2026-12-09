from django.db import migrations


def create_shop_head_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Group.objects.using(schema_editor.connection.alias).get_or_create(name="Head of Shops")


class Migration(migrations.Migration):
    dependencies = [("users", "0004_seed_auditor_group")]
    operations = [migrations.RunPython(create_shop_head_group, migrations.RunPython.noop)]
