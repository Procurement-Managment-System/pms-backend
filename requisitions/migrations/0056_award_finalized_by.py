from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("requisitions", "0052_solicitation_published_pdf"),
    ]

    operations = [
        migrations.AddField(
            model_name="award",
            name="finalized_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="awards_finalized",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
