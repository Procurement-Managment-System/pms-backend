import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('configuration', '0016_procurementrule_minimum_evaluation_committee_members'), ('departments', '0001_initial')]
    operations = [
        migrations.AddField(model_name='workflowroute', name='selection_priority', field=models.PositiveIntegerField(default=1000)),
        migrations.AddField(model_name='workflowroute', name='requester_role', field=models.CharField(blank=True, max_length=100)),
        migrations.AddField(model_name='workflowroute', name='requester_department', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='requester_workflow_routes', to='departments.department')),
    ]
