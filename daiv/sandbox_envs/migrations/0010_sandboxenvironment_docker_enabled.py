from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sandbox_envs", "0009_sandboxenvironment_package_registries_enabled")]

    operations = [
        migrations.AddField(
            model_name="sandboxenvironment",
            name="docker_enabled",
            field=models.BooleanField(default=False, verbose_name="Docker"),
        )
    ]
