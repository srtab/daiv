from django.db import migrations
from django.db.models import Q


def track_published_repositories(apps, schema_editor):
    """Have the merge history fetch every repository a run already published in; it finds the numeric IDs itself."""
    from codebase.conf import settings

    Run = apps.get_model("agent_sessions", "Run")
    MergeHistorySync = apps.get_model("codebase", "MergeHistorySync")
    published = ("opened", "pushed")
    repo_ids = set(
        Run.objects
        .filter(Q(publish_status__in=published) | Q(code_changes=True, merge_request_iid__isnull=False))
        .order_by()
        .values_list("repo_id", flat=True)
        .distinct()
    )
    others = Run.objects.exclude(repo_publishes=[], merge_requests=[]).order_by()
    for publishes, merge_requests in others.values_list("repo_publishes", "merge_requests").iterator():
        repo_ids |= {item.get("repository") for item in publishes or [] if item.get("status") in published}
        repo_ids |= {item.get("repo_id") for item in merge_requests or []}
    MergeHistorySync.objects.bulk_create(
        [
            MergeHistorySync(provider=settings.CLIENT.value, repo_id=repo_id)
            for repo_id in sorted(filter(None, repo_ids))
        ],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("agent_sessions", "0056_run_edited_files"), ("codebase", "0007_merge_history")]

    operations = [migrations.RunPython(track_published_repositories, migrations.RunPython.noop)]
