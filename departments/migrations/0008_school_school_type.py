from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('departments', '0007_user_school_assignment')]
    operations = [migrations.AddField(
        model_name='school', name='school_type',
        field=models.CharField(blank=True, default='', max_length=12, choices=[
            ('nursery', 'Nursery'), ('primary', 'Primary'), ('secondary', 'Secondary'),
        ]),
    )]
