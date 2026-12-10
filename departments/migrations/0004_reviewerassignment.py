from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("departments", "0003_campus_costcenter"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReviewerAssignment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(max_length=120)),
                ("school", models.PositiveBigIntegerField(blank=True, null=True)),
                ("section", models.PositiveBigIntegerField(blank=True, null=True)),
                ("request_type", models.CharField(choices=[("any", "Any type"), ("goods", "Goods"), ("services", "Services")], default="any", max_length=12)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("department", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="reviewer_assignments", to="departments.department")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="reviewer_assignments", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["user_id", "title", "id"]},
        ),
    ]
