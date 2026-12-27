"""The Reviewer and Approver roles are gone: drop their local groups.

Their duties now belong to named roles (Department Head Teacher, Head of
Department and Operations Manager review; Head of School, Head of Admin, Rector
and General Manager approve). People in the old groups keep their other roles.
"""
from django.db import migrations


def forwards(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Group.objects.filter(name__iregex=r"^(reviewer|approver)$").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("shared_auth", "0005_pms_prefixed_requisition_codes"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
