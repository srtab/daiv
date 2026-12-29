from __future__ import annotations

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

import pytest


@pytest.mark.django_db(transaction=True)
def test_a_plugin_installed_before_statuses_is_active(member_user):
    def migrate(name: str):
        executor = MigrationExecutor(connection)
        return executor.migrate([("plugins", name)]).apps.get_model("plugins", "Plugin")

    try:
        before = migrate("0004_plugin_name_scope_index")
        installed = before.objects.create(user_id=member_user.pk, name="devkit", url="https://example.com/p.git")
    finally:
        after = migrate("0005_plugin_status")
        status = after.objects.get(pk=installed.pk).status
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    assert status == "active"


@pytest.mark.django_db(transaction=True)
def test_plugins_of_a_marketplace_added_again_since_are_linked_to_it():
    def migrate(name: str):
        executor = MigrationExecutor(connection)
        return executor.migrate([("plugins", name)]).apps

    def plugin(apps, name: str, **fields):
        fields = {"marketplace_name": "team", "marketplace_url": "https://git.example.com/team/m.git"} | fields
        url = "https://git.example.com/team/m.git"
        return apps.get_model("plugins", "Plugin").objects.create(scope="global", name=name, url=url, **fields)

    try:
        before = migrate("0010_plugin_marketplace_origin")
        now = timezone.now()
        common = {"document": {}, "commit": "c", "plugin_count": 0, "refreshed_at": now}
        marketplaces = before.get_model("plugins", "Marketplace").objects
        marketplaces.create(name="team", url="https://git.example.com/team/m", **common)
        marketplaces.create(
            name="private",
            url="https://git.example.com/new/p",
            repository_platform="gitlab",
            repository_id="7",
            **common,
        )
        recorded = {"marketplace_name": "private", "marketplace_platform": "gitlab"}
        plugin(before, "same-path")
        plugin(before, "fork", marketplace_url="https://git.example.com/fork/m.git")
        plugin(before, "never-added", marketplace_name="gone")
        plugin(before, "same-id", marketplace_repository_id="7", **recorded)
        plugin(before, "other-id", marketplace_repository_id="8", **recorded)
        plugin(before, "direct", marketplace_name="", marketplace_url="")
    finally:
        after = migrate("0012_resume_readded_marketplaces")
        linked = after.get_model("plugins", "Plugin").objects.exclude(marketplace=None)
        found = dict(linked.values_list("name", "marketplace__name"))
        urls = dict(linked.values_list("name", "marketplace_url"))
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    assert found == {"same-path": "team", "same-id": "private"}
    assert urls["same-id"] == "https://git.example.com/new/p"
