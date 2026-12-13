from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shared_auth", "0003_authidentity_permission_codes")]

    operations = [
        migrations.AddField(
            model_name="authidentity",
            name="manages_roles",
            field=models.BooleanField(default=False),
        ),
    ]
