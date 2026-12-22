from __future__ import annotations

from django.db import IntegrityError, transaction
from django.http import Http404

import pytest
from plugins.models import Plugin, PluginVersion

from tests.unit_tests.plugins.helpers import install, plugin_json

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


def test_only_its_owner_finds_a_plugin(member_user, admin_user):
    plugin = install(member_user, plugin_json())
    assert Plugin.objects.owned_get(member_user, plugin.pk) == plugin
    with pytest.raises(Http404):
        Plugin.objects.owned_get(admin_user, plugin.pk)
