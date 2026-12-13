from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("departments", "0016_departmentmembership_assignment_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="reviewerassignment",
            name="assignment_source",
            field=models.CharField(
                choices=[("pms", "PMS administrator"), ("auth", "GreenHill Auth")],
                default="pms",
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="reviewerassignment",
            name="is_active",
            field=models.BooleanField(default=True),
        ),
    ]
