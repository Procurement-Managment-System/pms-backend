from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("departments", "0015_shared_department_reviewer_head"),
    ]

    operations = [
        migrations.AddField(
            model_name="departmentmembership",
            name="assignment_source",
            field=models.CharField(
                choices=[("pms", "PMS administrator"), ("auth", "GreenHill Auth")],
                default="pms",
                max_length=8,
            ),
        ),
    ]
