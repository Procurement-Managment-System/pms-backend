from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("requisitions", "0039_requisition_required_date")]

    operations = [
        migrations.AddField(
            model_name="requisition",
            name="justification",
            field=models.TextField(blank=True, default=""),
            preserve_default=False,
        ),
    ]
