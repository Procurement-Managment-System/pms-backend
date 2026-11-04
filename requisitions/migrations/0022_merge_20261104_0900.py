# Merge migration for conflicting 0021 leaf nodes
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('requisitions', '0021_requisition_archive_reason_requisition_archived_at_and_more'),
        ('requisitions', '0021_singlesourcepurchase'),
    ]

    operations = []
