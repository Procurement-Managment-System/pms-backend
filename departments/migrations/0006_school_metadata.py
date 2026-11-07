from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("departments", "0005_department_campuses"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.RenameModel(old_name="Campus", new_name="School"),
        migrations.AlterField(model_name="department", name="campus", field=models.CharField(blank=True, db_column="school", max_length=120)),
        migrations.AlterField(model_name="costcenter", name="campus", field=models.CharField(blank=True, db_column="school", max_length=120)),
        migrations.AlterField(model_name="department", name="campuses", field=models.ManyToManyField(blank=True, db_table="departments_department_schools", related_name="departments", to="departments.school")),
        migrations.AlterField(model_name="school", name="owner", field=models.ForeignKey(blank=True, db_column="head_of_school_id", null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="owned_campuses", to=settings.AUTH_USER_MODEL)),
    ] + [
        operation
        for model, related_name in [("school", "schools_added"), ("department", "departments_added"), ("costcenter", "cost_centres_added")]
        for operation in [
            migrations.AddField(model_name=model, name="effective_from", field=models.DateField(blank=True, db_index=True, null=True)),
            migrations.AddField(model_name=model, name="activation_pending", field=models.BooleanField(default=False)),
            migrations.AddField(model_name=model, name="created_by", field=models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name=related_name, to=settings.AUTH_USER_MODEL)),
        ]
    ]
