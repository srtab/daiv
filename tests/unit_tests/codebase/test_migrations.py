from __future__ import annotations

from django.db import connection

from codebase.models import HistoryMergeRequest, MergeRequestAuthorship, PlatformAccount
from tests.unit_tests.codebase.history import START
from tests.unit_tests.migrated_database import migrate_to, migrate_to_latest

BEFORE = ("codebase", "0007_merge_history")
AFTER = ("codebase", "0008_removed_people")


def test_titles_and_source_branches_go_and_the_rest_stays(migrate_from_empty):
    apps = migrate_from_empty(BEFORE)
    sync = apps.get_model("codebase", "MergeHistorySync").objects.create(provider="gitlab", repo_id="g/a")
    ada = apps.get_model("codebase", "PlatformAccount").objects.create(provider="gitlab", uid="7", username="ada")
    old = apps.get_model("codebase", "HistoryMergeRequest").objects.create(
        sync=sync,
        iid=1,
        title="Secret plan",
        source_branch="ada/plan",
        target_branch="main",
        state="merged",
        author=ada,
        opened_at=START,
        updated_at=START,
    )
    apps.get_model("codebase", "MergeRequestAuthorship").objects.create(merge_request=old, account=ada, commits=2)

    migrate_to_latest("codebase")

    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(cursor, "codebase_historymergerequest")
        }
    assert not columns & {"title", "source_branch"}
    held = HistoryMergeRequest.objects.get()
    assert (held.iid, held.target_branch, held.state, held.author.username) == (1, "main", "merged", "ada")
    assert MergeRequestAuthorship.objects.values_list("commits", "counts_as_person").get() == (2, None)
    assert PlatformAccount.objects.values_list("removed_at", "address_codes").get() == (None, [])


def test_a_rollback_keeps_the_rows(migrate_from_empty):
    apps = migrate_from_empty(AFTER)
    sync = apps.get_model("codebase", "MergeHistorySync").objects.create(provider="gitlab", repo_id="g/a")
    apps.get_model("codebase", "HistoryMergeRequest").objects.create(
        sync=sync, iid=1, target_branch="main", state="open", opened_at=START, updated_at=START
    )

    apps = migrate_to(BEFORE)

    row = apps.get_model("codebase", "HistoryMergeRequest").objects.get()
    assert (row.title, row.source_branch) == ("", "")
