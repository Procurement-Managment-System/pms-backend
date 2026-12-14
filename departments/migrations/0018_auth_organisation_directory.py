import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("departments", "0017_reviewerassignment_auth_scope"),
    ]

    operations = [
        migrations.AlterField(
            model_name="department",
            name="name",
            field=models.CharField(max_length=150, unique=True),
        ),
        migrations.AlterField(
            model_name="school",
            name="name",
            field=models.CharField(max_length=150, unique=True),
        ),
        migrations.AddField(
            model_name="physicalcampus",
            name="auth_id",
            field=models.BigIntegerField(blank=True, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="school",
            name="auth_id",
            field=models.BigIntegerField(blank=True, null=True, unique=True),
        ),
        migrations.CreateModel(
            name="AuthDepartmentLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("auth_id", models.BigIntegerField(unique=True)),
                ("auth_name", models.CharField(max_length=150)),
                ("is_active", models.BooleanField(default=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="auth_department_links", to="departments.department")),
                ("school", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="auth_department_links", to="departments.school")),
            ],
            options={"ordering": ["auth_name", "auth_id"]},
        ),
    ]
