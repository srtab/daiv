from django.db import migrations, models


def record_the_former_fixed_zone(apps, schema_editor):
    apps.get_model("schedules", "ScheduledJob").objects.update(time_zone="Europe/Lisbon")


class Migration(migrations.Migration):
    dependencies = [("schedules", "0024_scheduled_job_repos_help_text")]

    operations = [
        migrations.AddField(
            model_name="scheduledjob",
            name="time_zone",
            field=models.CharField(
                blank=True,
                default="",
                editable=False,
                help_text="The IANA time zone whose clock this schedule's times keep when the instance's time zone changes; empty for a one-off set to an exact moment, which keeps that moment.",
                max_length=64,
                verbose_name="time zone",
            ),
        ),
        migrations.RunPython(record_the_former_fixed_zone, migrations.RunPython.noop),
    ]
