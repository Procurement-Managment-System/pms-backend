from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('requisitions', '0038_financeescalation')]

    operations = [
        migrations.AddField(
            model_name='requisition',
            name='required_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
