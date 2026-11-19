from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('catalogue', '0007_categoryavailability_itemavailability'),
        ('departments', '0008_school_school_type'),
    ]
    operations = [
        migrations.AddField(model_name='catalogueitem', name='school_types', field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name='cataloguecategory', name='school_types', field=models.JSONField(blank=True, default=list)),
    ]
