from django.db import migrations


def prioritize_existing_specific_routes(apps, schema_editor):
    routes = apps.get_model('configuration', 'WorkflowRoute')
    routes.objects.filter(selection_priority=1000, requisition_type__in=['goods', 'services']).update(selection_priority=900)


class Migration(migrations.Migration):
    dependencies = [('configuration', '0017_workflow_route_selection')]
    operations = [migrations.RunPython(prioritize_existing_specific_routes, migrations.RunPython.noop)]
