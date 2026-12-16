from datetime import timedelta

from django.db import migrations, models

# A merge records its ArchivedMerge row and archives its idle sessions in one transaction.
SAME_MERGE = timedelta(seconds=5)


def mark_merge_archives(apps, schema_editor):
    """Mark the sessions archived as a merge request they worked on merged. A session the merge archived later, once its
    work ended, can't be told from one a person archived, so it stays unmarked."""
    models_on_it = [
        apps.get_model("agent_sessions", name)
        for name in ("SessionRepository", "SessionSubmodule", "Run", "MergeRequestOwnership")
    ]
    Session = apps.get_model("agent_sessions", "Session")
    for merge in apps.get_model("agent_sessions", "ArchivedMerge").objects.iterator():
        on_it = {"repo_id": merge.repo_id, "merge_request_iid": merge.merge_request_iid}
        worked_on_it = models.Q(**on_it)
        for model in models_on_it:
            worked_on_it |= models.Q(pk__in=model.objects.filter(**on_it).values("session_id"))
        archived_with_it = models.Q(archived_at__range=(merge.created_at, merge.created_at + SAME_MERGE))
        Session.objects.filter(archived_with_it, worked_on_it).update(archived_by_merge=True)


class Migration(migrations.Migration):
    dependencies = [("agent_sessions", "0052_quiet_reason_account_inactive")]

    operations = [
        migrations.AddField(
            model_name="session",
            name="archived_by_merge",
            field=models.BooleanField(default=False, verbose_name="archived by a merge"),
        ),
        migrations.RunPython(mark_merge_archives, migrations.RunPython.noop),
    ]
