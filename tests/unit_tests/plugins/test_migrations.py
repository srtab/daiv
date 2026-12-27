from __future__ import annotations

from django.db import connection
from django.db.migrations.executor import MigrationExecutor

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
