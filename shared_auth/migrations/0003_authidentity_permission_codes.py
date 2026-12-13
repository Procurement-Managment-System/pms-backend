from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shared_auth", "0002_authidentity_assignment_grants")]

    operations = [
        migrations.AddField(
            model_name="authidentity",
            name="permission_codes",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
