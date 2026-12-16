from django.db import migrations, models

REASONS = [
    ("not_daiv_commit", "The commit is not one DAIV pushed"),
    ("already_examined", "DAIV already examined this commit"),
    ("budget_spent", "The CI attempts are spent"),
    ("watch_off", "The CI watch is off"),
    ("run_limit", "Too many runs in a row without a person"),
    ("account_inactive", "The service account is inactive"),
]


class Migration(migrations.Migration):
    dependencies = [("agent_sessions", "0051_submodule_merge_choices")]

    operations = [
        migrations.RemoveConstraint(model_name="inboxevent", name="inbox_event_reason_valid"),
        migrations.AlterField(
            model_name="inboxevent",
            name="reason",
            field=models.CharField(blank=True, choices=REASONS, default="", max_length=32, verbose_name="reason"),
        ),
        migrations.AddConstraint(
            model_name="inboxevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("reason", ""), ("reason__in", [value for value, _label in REASONS]), _connector="OR"
                ),
                name="inbox_event_reason_valid",
            ),
        ),
    ]
