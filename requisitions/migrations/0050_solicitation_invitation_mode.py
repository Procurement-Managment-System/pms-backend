from django.db import migrations, models


def backfill_invitation_modes(apps, schema_editor):
    solicitations = apps.get_model("requisitions", "Solicitation").objects.using(schema_editor.connection.alias)
    solicitations.filter(kind="OPEN_TENDER").update(invitation_mode="OPEN")
    solicitations.filter(kind="DIRECT").update(invitation_mode="DIRECT")


class Migration(migrations.Migration):
    dependencies = [("requisitions", "0049_merge_section_and_mixed_items")]

    operations = [
        migrations.AddField(
            model_name="solicitation",
            name="invitation_mode",
            field=models.CharField(
                max_length=7,
                choices=[("INVITED", "Invited suppliers"), ("OPEN", "Open to suppliers"), ("DIRECT", "Direct invitation")],
                default="INVITED",
            ),
            preserve_default=False,
        ),
        migrations.RunPython(backfill_invitation_modes, migrations.RunPython.noop),
    ]
