import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0008_catalogue_school_types"),
        ("departments", "0012_remove_departmentmembership_unique_user_organisation_membership_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReviewerCategory",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100, unique=True)),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="departments.department")),
                ("reviewers", models.ManyToManyField(blank=True, related_name="catalogue_reviewer_categories", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["name", "pk"]},
        ),
    ]
