from django.db import migrations


def forget_other_addresses(apps, schema_editor):
    """Keep allauth's record of each account's own address only, as ``User.forget_other_addresses`` does from now on."""
    EmailAddress = apps.get_model("account", "EmailAddress")
    # Compared here, not in SQL, whose lowercasing depends on the database's locale.
    others = [
        pk
        for pk, email, account_email in EmailAddress.objects.values_list("pk", "email", "user__email")
        if email != (account_email or "").lower()
    ]
    EmailAddress.objects.filter(pk__in=others).delete()


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_user_language"), ("account", "0009_emailaddress_unique_primary_email")]

    operations = [migrations.RunPython(forget_other_addresses, migrations.RunPython.noop)]
