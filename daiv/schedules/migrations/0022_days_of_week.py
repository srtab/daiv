from django.db import migrations, models


def weekly_on_mondays(apps, schema_editor):
    for model_name in ("ScheduledJob", "ScheduleTemplate"):
        apps.get_model("schedules", model_name).objects.filter(frequency="weekly").update(days_of_week=[1])


class Migration(migrations.Migration):
    dependencies = [("schedules", "0021_drop_use_max")]

    operations = [
        migrations.AddField(
            model_name="scheduledjob",
            name="days_of_week",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Weekly only: cron weekdays to run on, 0 (Sunday) to 6 (Saturday).",
                verbose_name="days of week",
            ),
        ),
        migrations.AddField(
            model_name="scheduletemplate",
            name="days_of_week",
            field=models.JSONField(blank=True, default=list, verbose_name="days of week"),
        ),
        migrations.RunPython(weekly_on_mondays, migrations.RunPython.noop),
    ]
