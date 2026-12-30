from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("notifications", "0017_notification_language")]

    operations = [
        migrations.AlterField(
            model_name="notification",
            name="event_type",
            field=models.CharField(
                choices=[
                    ("job.finished", "Job finished"),
                    ("schedule.finished", "Schedule finished"),
                    ("job_batch.finished", "Job batch finished"),
                    ("pipeline_watch.exhausted", "Pipeline watch gave up"),
                    ("schedule_dispatch.failed", "Schedule can't run"),
                    ("inbox.paused", "Session paused after runs in a row"),
                    ("service_account_model.refused", "Service account can't run"),
                    ("service_account_key.expiring", "Service account key expiring"),
                    ("service_account_key.expired", "Service account key expired"),
                    ("plugin_hooks.changed", "Plugin hooks changed"),
                ],
                max_length=64,
                verbose_name="event type",
            ),
        )
    ]
