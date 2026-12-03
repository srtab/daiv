from django.db import migrations


class Migration(migrations.Migration):
    """Index the task results ``DeduplicatingBackend`` looks a duplicate up in, by task and status: the table is
    django_tasks_db's, whose own indexes serve only the worker's fetch of ready tasks."""

    dependencies = [
        ("core", "0027_provider_failure"),
        ("django_tasks_database", "0021_conditional_partial_index_ordering"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "CREATE INDEX IF NOT EXISTS core_task_result_dedup_idx "
                "ON django_tasks_database_dbtaskresult (task_path, status)"
            ),
            reverse_sql="DROP INDEX IF EXISTS core_task_result_dedup_idx",
        )
    ]
