from django.db import migrations, models


def link_existing_schools(apps, schema_editor):
    Department = apps.get_model("departments", "Department")
    Campus = apps.get_model("departments", "Campus")
    CostCenter = apps.get_model("departments", "CostCenter")
    alias = schema_editor.connection.alias
    campuses = dict(Campus.objects.using(alias).values_list("name", "pk"))
    through = Department.campuses.through
    for department in Department.objects.using(alias).exclude(campus="").iterator():
        campus_id = campuses.get(department.campus)
        if campus_id:
            through.objects.using(alias).get_or_create(department_id=department.pk, campus_id=campus_id)
        CostCenter.objects.using(alias).filter(department_id=department.pk, campus="").update(campus=department.campus)


class Migration(migrations.Migration):
    dependencies = [("departments", "0004_departmentmembership")]
    operations = [
        migrations.AddField(
            model_name="department", name="campuses",
            field=models.ManyToManyField(blank=True, related_name="departments", to="departments.campus"),
        ),
        migrations.RunPython(link_existing_schools, migrations.RunPython.noop),
    ]
