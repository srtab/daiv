from __future__ import annotations

import pytest

from accounts.models import User
from accounts.owners import OwnerPicker

pytestmark = pytest.mark.django_db


def _person(name: str, *, keys: int = 0, **fields) -> User:
    person = User.objects.create_user(username=name, email=f"{name}@test.com", password="x", name=name, **fields)  # noqa: S106
    for number in range(keys):
        person.api_keys.create(prefix=f"{name}{number}", hashed_key=f"{name}{number}")
    return person


def _picker(viewer: User, owner: User | None = None) -> OwnerPicker:
    return OwnerPicker(viewer, owner, items="api_keys", count_label=lambda count: f"{count} keys")


def test_offers_the_busiest_others_first(admin_user):
    quiet, busy = _person("quiet", keys=1), _person("busy", keys=2)
    _person("idle")
    _person("gone", keys=3, is_active=False)
    admin_user.api_keys.create(prefix="own", hashed_key="own")
    assert _picker(admin_user).options() == [(busy, "2 keys"), (quiet, "1 keys")]
    assert _picker(admin_user).options(limit=1) == [(busy, "2 keys")]


def test_the_parameter_names_an_active_person_or_the_viewer(admin_user, member_user):
    gone = _person("gone", is_active=False)
    assert OwnerPicker.named("me", admin_user) == admin_user
    assert OwnerPicker.named(str(member_user.pk), admin_user) == member_user
    for value in ("", "bogus", "-1", str(gone.pk), "9" * 30):
        assert OwnerPicker.named(value, admin_user) is None


def test_its_label_names_the_owner(admin_user, member_user):
    member_user.name = "Maria"
    assert [_picker(admin_user, owner).label for owner in (None, admin_user, member_user)] == [
        "Any owner",
        "Owner: you",
        "Owner: Maria",
    ]
