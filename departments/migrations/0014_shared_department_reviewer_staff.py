from django.conf import settings
from django.db import migrations, models


def retain_category_reviewers(apps, schema_editor):
    Category = apps.get_model("catalogue", "ReviewerCategory")
    Department = apps.get_model("departments", "Department")
    through = Department.reviewer_staff.through
    database = schema_editor.connection.alias
    through.objects.using(database).bulk_create([
        through(department_id=category.department_id, user_id=reviewer.pk)
        for category in Category.objects.using(database).prefetch_related("reviewers")
        for reviewer in category.reviewers.all()
    ], ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [
        ("departments", "0013_school_shop_approvers"),
        ("catalogue", "0009_reviewer_category"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.AddField(
            model_name="department",
            name="reviewer_staff",
            field=models.ManyToManyField(blank=True, related_name="shared_review_departments", to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(retain_category_reviewers, migrations.RunPython.noop),
    ]
