import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('catalogue', '0009_reviewer_category'),
    ]

    operations = [
        migrations.AddField(
            model_name='catalogueitem',
            name='procurement_class',
            field=models.CharField(blank=True, choices=[('academic', 'Academic'), ('non_academic', 'Non-academic'), ('shop_services', 'Shop services')], max_length=24),
        ),
        migrations.AddField(
            model_name='catalogueitem',
            name='classification_depends_on_use',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='catalogueitem',
            name='reviewer_category',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='catalogue_items', to='catalogue.reviewercategory'),
        ),
    ]
