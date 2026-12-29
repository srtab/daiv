from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404

import pytest
from plugins.models import ChangeReason, MarketplaceChange, Plugin, PluginScope, PluginSkillModel, PluginVersion

from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json

pytestmark = pytest.mark.django_db


def test_a_stored_version_cannot_be_rewritten(member_user):
    version = install(member_user).active_version
    version.manifest_data = {}
    with pytest.raises(TypeError):
        version.save()
    assert PluginVersion.objects.get().manifest.name == "hookify"


def test_a_person_holds_one_plugin_per_name(member_user, admin_user):
    install(member_user)
    install(admin_user)
    with pytest.raises(IntegrityError), transaction.atomic():
        install(member_user)


def test_the_admins_hold_one_plugin_per_name_together(admin_user, member_user):
    install_for_everyone(admin_user)
    install(member_user)
    with pytest.raises(IntegrityError), transaction.atomic():
        install_for_everyone(None)


@pytest.mark.parametrize("scope", PluginScope)
def test_a_personal_plugin_has_a_person_and_a_global_one_none(member_user, scope):
    user = member_user if scope == PluginScope.GLOBAL else None
    with pytest.raises(IntegrityError), transaction.atomic():
        Plugin.objects.create(name="a", scope=scope, user=user)


def test_a_global_plugin_outlives_the_admin_who_installed_it(admin_user):
    plugin = install_for_everyone(admin_user)
    admin_user.delete()
    plugin.refresh_from_db()
    assert plugin.installer is None


def test_who_sees_a_plugin_without_owning_it_is_refused(member_user, admin_user):
    personal, shared = install(member_user), install_for_everyone(admin_user)
    for owner, other, plugin in ((member_user, admin_user, personal), (admin_user, member_user, shared)):
        assert Plugin.objects.owned_get(owner, plugin.pk) == plugin
        assert Plugin.objects.visible_get(other, plugin.pk) == plugin
        with pytest.raises(PermissionDenied):
            Plugin.objects.owned_get(other, plugin.pk)


def test_another_members_plugin_is_not_found(member_user, admin_user):
    plugin = install(admin_user, plugin_json())
    for get in (Plugin.objects.visible_get, Plugin.objects.owned_get):
        with pytest.raises(Http404):
            get(member_user, plugin.pk)


def test_only_a_global_plugin_of_its_name_shadows_a_personal_one(member_user, admin_user):
    install(admin_user, plugin_json(name="a"))
    install(member_user, plugin_json(name="b"))
    personal = install(member_user, plugin_json(name="a"))
    assert not Plugin.objects.visible_get(member_user, personal.pk).is_shadowed
    shared = install_for_everyone(admin_user, plugin_json(name="a"))
    plugins = Plugin.objects.with_namesakes()
    assert [(plugin.name, plugin.scope) for plugin in plugins if plugin.is_shadowed] == [("a", "user")] * 2
    assert [plugin for plugin in plugins if plugin.shadows] == [shared]


def test_a_skill_model_that_sets_nothing_is_not_stored(member_user):
    with pytest.raises(IntegrityError):
        PluginSkillModel.objects.create(plugin=install(member_user), name="s1")


def test_a_change_outlives_its_plugin(admin_user):
    plugin = install_for_everyone(admin_user)
    MarketplaceChange.objects.create(
        plugin=plugin, old_name="a", new_name="hookify", marketplace_name="team", reason=ChangeReason.ENTRY_RENAMED
    )
    plugin.delete()
    [change] = MarketplaceChange.objects.shown()
    assert (change.plugin, change.old_name, change.new_name) == (None, "a", "hookify")
