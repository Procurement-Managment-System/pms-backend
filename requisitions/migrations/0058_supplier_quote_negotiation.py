import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("requisitions", "0057_merge_0055_0056"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="supplierquote",
            name="original_amount",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="supplierquote",
            name="original_lines",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="SupplierQuoteNegotiation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("actor", models.CharField(choices=[("PROCUREMENT", "Procurement"), ("SUPPLIER", "Supplier")], max_length=16)),
                ("action", models.CharField(choices=[("OFFER", "Offer"), ("ACCEPTED", "Accepted"), ("DECLINED", "Declined")], max_length=12)),
                ("amount", models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True)),
                ("lines", models.JSONField(blank=True, null=True)),
                ("message", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("created_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="supplier_quote_negotiations", to=settings.AUTH_USER_MODEL)),
                ("quote", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="negotiations", to="requisitions.supplierquote")),
            ],
            options={"ordering": ["created_at", "pk"]},
        ),
        migrations.AddConstraint(
            model_name="supplierquotenegotiation",
            constraint=models.CheckConstraint(condition=models.Q(("amount__isnull", True), ("amount__gt", 0), _connector="OR"), name="quote_negotiation_amount_positive"),
        ),
        migrations.AddConstraint(
            model_name="supplierquotenegotiation",
            constraint=models.CheckConstraint(condition=models.Q(("message", ""), _negated=True), name="quote_negotiation_message_required"),
        ),
    ]
