from django.db import migrations

INDEX = "core_task_result_dedup_idx"


def drop_index(apps, schema_editor):
    concurrently = "CONCURRENTLY " if schema_editor.connection.vendor == "postgresql" else ""
    schema_editor.execute(f"DROP INDEX {concurrently}IF EXISTS {INDEX}")


def create_index(apps, schema_editor):
    # A plain build holds off every task enqueue and status write until it finishes; a failed concurrent build
    # leaves an invalid index behind, which the drop clears before a retried migration builds it again.
    drop_index(apps, schema_editor)
    concurrently = "CONCURRENTLY " if schema_editor.connection.vendor == "postgresql" else ""
    schema_editor.execute(
        f"CREATE INDEX {concurrently}{INDEX} ON django_tasks_database_dbtaskresult (task_path, status)"
    )


class Migration(migrations.Migration):
    """Index the task results ``DeduplicatingBackend`` looks a duplicate up in, by task and status: the table is
    django_tasks_db's, whose own indexes serve only the worker's fetch of ready tasks."""

    atomic = False

    dependencies = [
        ("core", "0027_provider_failure"),
        ("django_tasks_database", "0021_conditional_partial_index_ordering"),
    ]

    operations = [migrations.RunPython(create_index, drop_index)]
