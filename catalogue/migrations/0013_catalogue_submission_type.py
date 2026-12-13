from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalogue", "0012_sync_category_reviewers_to_departments"),
    ]

    operations = [
        migrations.AddField(
            model_name="cataloguesubmission",
            name="submission_type",
            field=models.CharField(
                choices=[
                    ("catalogue_change", "Catalogue change"),
                    ("requester_suggestion", "Requester suggestion"),
                ],
                default="catalogue_change",
                max_length=32,
            ),
        ),
    ]
