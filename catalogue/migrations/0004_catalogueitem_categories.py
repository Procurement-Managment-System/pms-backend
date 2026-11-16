from django.db import migrations, models


def populate_categories(apps, schema_editor):
    Item = apps.get_model('catalogue', 'CatalogueItem')
    link = Item.categories.through
    alias = schema_editor.connection.alias
    link.objects.using(alias).bulk_create([
        link(catalogueitem_id=item.pk, cataloguecategory_id=item.category_record_id)
        for item in Item.objects.using(alias).exclude(category_record_id=None).iterator()
    ], batch_size=500, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [('catalogue', '0003_catalogueitem_category_record_cataloguesubmission')]
    operations = [
        migrations.AddField(
            model_name='catalogueitem', name='categories',
            field=models.ManyToManyField(blank=True, related_name='catalogue_items', to='catalogue.cataloguecategory'),
        ),
        migrations.RunPython(populate_categories, migrations.RunPython.noop),
    ]
