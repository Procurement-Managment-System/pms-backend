from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("configuration", "0005_retentionpolicy")]
    operations = [migrations.CreateModel(name="RecordCodeSequence", fields=[
        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("prefix", models.CharField(max_length=12, unique=True)),
        ("value", models.PositiveBigIntegerField(default=0)),
    ])]
