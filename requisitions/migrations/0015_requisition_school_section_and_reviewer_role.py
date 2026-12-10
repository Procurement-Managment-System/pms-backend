from django.db import migrations, models


def rename_department_head_level(apps, schema_editor):
    ApprovalLevel = apps.get_model("approvals", "ApprovalLevel")
    for level in ApprovalLevel.objects.filter(name__iexact="Department Head").iterator():
        update_fields = {"name": "Reviewer"}
        if level.role.lower() == "department head":
            conflict = ApprovalLevel.objects.filter(
                order=level.order, role__iexact="Reviewer"
            ).exclude(pk=level.pk).exists()
            if not conflict:
                update_fields["role"] = "Reviewer"
        ApprovalLevel.objects.filter(pk=level.pk).update(**update_fields)


def rename_department_head_group(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    old_group = Group.objects.filter(name__iexact="Department Head").first()
    reviewer_group, _ = Group.objects.get_or_create(name="Reviewer")
    if old_group is None or old_group.pk == reviewer_group.pk:
        return
    reviewer_group.user_set.add(*old_group.user_set.all())
    old_group.delete()


def assign_existing_department_heads(apps, schema_editor):
    Department = apps.get_model("departments", "Department")
    ReviewerAssignment = apps.get_model("departments", "ReviewerAssignment")
    Group = apps.get_model("auth", "Group")
    reviewer_group = Group.objects.get(name="Reviewer")
    for department in Department.objects.exclude(head_id__isnull=True).iterator():
        reviewer_group.user_set.add(department.head_id)
        ReviewerAssignment.objects.get_or_create(
            user_id=department.head_id,
            department_id=department.pk,
            school=None,
            section=None,
            request_type="any",
            defaults={"title": f"Department reviewer — {department.name}"[:120]},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("approvals", "0001_initial"),
        ("departments", "0004_reviewerassignment"),
        ("requisitions", "0014_requisitionitem_custom_details_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="requisition",
            name="school",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="requisition",
            name="section",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(rename_department_head_level, migrations.RunPython.noop),
        migrations.RunPython(rename_department_head_group, migrations.RunPython.noop),
        migrations.RunPython(assign_existing_department_heads, migrations.RunPython.noop),
    ]
