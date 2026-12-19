from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("notifications", "0016_service_account_key_expiry")]

    operations = [
        migrations.AddField(
            model_name="notification",
            name="language",
            field=models.CharField(
                blank=True,
                default="",
                help_text="The language the subject, body and context are written in; empty for English.",
                max_length=16,
                verbose_name="language",
            ),
        )
    ]
