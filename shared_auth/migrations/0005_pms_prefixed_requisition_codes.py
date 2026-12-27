from django.db import migrations

RENAMES = {
    "requisition.review": "pms.requisition.review",
    "requisition.approve": "pms.requisition.approve",
}


def _rewrite(apps, mapping):
    AuthIdentity = apps.get_model("shared_auth", "AuthIdentity")
    for identity in AuthIdentity.objects.exclude(permission_codes=[]).iterator():
        codes = identity.permission_codes
        if not isinstance(codes, list) or not any(code in mapping for code in codes):
            continue
        identity.permission_codes = sorted({mapping.get(code, code) for code in codes})
        identity.save(update_fields=["permission_codes"])


def forwards(apps, schema_editor):
    _rewrite(apps, RENAMES)


def backwards(apps, schema_editor):
    _rewrite(apps, {new: old for old, new in RENAMES.items()})


class Migration(migrations.Migration):
    dependencies = [("shared_auth", "0004_authidentity_manages_roles")]

    operations = [migrations.RunPython(forwards, backwards)]
