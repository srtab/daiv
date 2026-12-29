from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("plugins", "0013_marketplace_changes")]

    operations = [
        migrations.AddField(
            model_name="plugin",
            name="found_entry",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                max_length=128,
                verbose_name="name in the marketplace at the last check",
            ),
        )
    ]
