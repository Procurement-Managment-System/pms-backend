from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("suppliers", "0009_supplierregistrationinvitation")]

    operations = [
        migrations.CreateModel(
            name="SageSupplierLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("company", models.CharField(max_length=64)),
                ("vendor_number", models.CharField(max_length=128)),
                ("supplier", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="sage_links",
                    to="suppliers.supplier",
                )),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("company", "vendor_number"), name="sage_vendor_company_unique"),
                    models.UniqueConstraint(fields=("company", "supplier"), name="sage_supplier_company_unique"),
                ],
            },
        ),
    ]
