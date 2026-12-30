from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0018_plugin_hooks_changed"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="notification", name="notif_unique_per_source_recipient"),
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
                    ("plugin_message.blocked", "Message blocked"),
                ],
                max_length=64,
                verbose_name="event type",
            ),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.UniqueConstraint(
                condition=models.Q((
                    "event_type__in",
                    [
                        "job_batch.finished",
                        "job.finished",
                        "schedule.finished",
                        "pipeline_watch.exhausted",
                        "schedule_dispatch.failed",
                        "inbox.paused",
                        "service_account_model.refused",
                        "service_account_key.expiring",
                        "service_account_key.expired",
                        "plugin_message.blocked",
                    ],
                )),
                fields=("recipient", "source_type", "source_id", "event_type"),
                name="notif_unique_per_source_recipient",
            ),
        ),
    ]
