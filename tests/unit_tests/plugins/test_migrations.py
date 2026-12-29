from __future__ import annotations

from django.utils import timezone

from tests.unit_tests.migrated_database import migrate_to


def test_a_plugin_installed_before_statuses_is_active(migrate_from_empty):
    before = migrate_from_empty(("plugins", "0004_plugin_name_scope_index"))
    owner = before.get_model("accounts", "User").objects.create(username="member")
    installed = before.get_model("plugins", "Plugin").objects.create(
        user_id=owner.pk, name="devkit", url="https://example.com/p.git"
    )

    after = migrate_to(("plugins", "0005_plugin_status"))

    assert after.get_model("plugins", "Plugin").objects.get(pk=installed.pk).status == "active"


def test_plugins_of_a_marketplace_added_again_since_are_linked_to_it(migrate_from_empty):
    def plugin(name: str, **fields):
        fields = {"marketplace_name": "team", "marketplace_url": "https://git.example.com/team/m.git"} | fields
        url = "https://git.example.com/team/m.git"
        return before.get_model("plugins", "Plugin").objects.create(scope="global", name=name, url=url, **fields)

    before = migrate_from_empty(("plugins", "0010_plugin_marketplace_origin"))
    common = {"document": {}, "commit": "c", "plugin_count": 0, "refreshed_at": timezone.now()}
    marketplaces = before.get_model("plugins", "Marketplace").objects
    marketplaces.create(name="team", url="https://git.example.com/team/m", **common)
    marketplaces.create(
        name="private", url="https://git.example.com/new/p", repository_platform="gitlab", repository_id="7", **common
    )
    recorded = {"marketplace_name": "private", "marketplace_platform": "gitlab"}
    plugin("same-path")
    plugin("fork", marketplace_url="https://git.example.com/fork/m.git")
    plugin("never-added", marketplace_name="gone")
    plugin("same-id", marketplace_repository_id="7", **recorded)
    plugin("other-id", marketplace_repository_id="8", **recorded)
    plugin("direct", marketplace_name="", marketplace_url="")

    after = migrate_to(("plugins", "0012_resume_readded_marketplaces"))

    linked = after.get_model("plugins", "Plugin").objects.exclude(marketplace=None)
    assert dict(linked.values_list("name", "marketplace__name")) == {"same-path": "team", "same-id": "private"}
    assert linked.get(name="same-id").marketplace_url == "https://git.example.com/new/p"
