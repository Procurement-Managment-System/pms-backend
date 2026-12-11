from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("shared_auth", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="authidentity", name="can_review_requests",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="authidentity", name="can_approve_requests",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="authidentity", name="grants_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
