from django.db import migrations


def sync_category_reviewers_to_departments(apps, schema_editor):
    ReviewerCategory = apps.get_model("catalogue", "ReviewerCategory")
    Department = apps.get_model("departments", "Department")
    through = Department.reviewer_staff.through
    database = schema_editor.connection.alias
    links = [
        through(department_id=category.department_id, user_id=reviewer.pk)
        for category in ReviewerCategory.objects.using(database).prefetch_related("reviewers")
        for reviewer in category.reviewers.all()
    ]
    through.objects.using(database).bulk_create(links, ignore_conflicts=True, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0011_catalogueitem_reviewer_category_label"),
        ("departments", "0014_shared_department_reviewer_staff"),
    ]

    operations = [
        migrations.RunPython(sync_category_reviewers_to_departments, migrations.RunPython.noop),
    ]
