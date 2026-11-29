from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("agent_sessions", "0046_run_runs_alone_and_constraints")]

    operations = [
        migrations.AddField(
            model_name="run",
            name="agent_started_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When the run's setup was done and the agent got its request; empty if it never did.",
                null=True,
                verbose_name="agent started at",
            ),
        )
    ]
