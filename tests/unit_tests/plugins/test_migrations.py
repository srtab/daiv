from __future__ import annotations

from tests.unit_tests.migrated_database import migrate_to


def test_a_plugin_installed_before_statuses_is_active(migrate_from_empty):
    before = migrate_from_empty(("plugins", "0004_plugin_name_scope_index"))
    owner = before.get_model("accounts", "User").objects.create(username="member")
    installed = before.get_model("plugins", "Plugin").objects.create(
        user_id=owner.pk, name="devkit", url="https://example.com/p.git"
    )

    after = migrate_to(("plugins", "0005_plugin_status"))

    assert after.get_model("plugins", "Plugin").objects.get(pk=installed.pk).status == "active"
