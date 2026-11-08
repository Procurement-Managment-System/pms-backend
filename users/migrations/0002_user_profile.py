from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0001_initial')]
    operations = [
        migrations.AddField(model_name='user', name='phone', field=models.CharField(max_length=40, blank=True)),
        migrations.AddField(model_name='user', name='photo_url', field=models.TextField(blank=True)),
    ]
