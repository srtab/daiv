from __future__ import annotations

from datetime import datetime

from django.utils import timezone

import pytest
from skills.models import Skill
from skills.uploads import Replacement

from tests.unit_tests.conftest import write_skill

pytestmark = pytest.mark.django_db

FOR_EVERYONE = "This replaces <code>plan</code> for everyone"


def test_a_free_name_replaces_nothing(admin_user, skill_roots, upload):
    upload("other")

    assert Replacement.of("plan", admin_user) is None


@pytest.mark.parametrize(
    ("roots", "title", "body"),
    [
        (
            (0,),
            "This replaces DAIV’s own <code>plan</code> for everyone",
            "The built-in one loads again if you disable or delete yours.",
        ),
        (
            (1,),
            FOR_EVERYONE,
            "The current one is installed on the server. It loads again if you disable or delete yours.",
        ),
        (
            (0, 1),
            FOR_EVERYONE,
            "The current one is installed on the server. It loads again if you disable or delete yours.",
        ),
    ],
)
def test_names_the_skill_it_loads_in_place_of(admin_user, skill_roots, roots, title, body):
    for root in roots:
        write_skill(skill_roots[root], "plan", "x")

    assert Replacement.of("plan", admin_user) == Replacement(title, body)


def test_an_upload_comes_before_the_others_with_its_admin_date_and_version(admin_user, skill_roots, upload):
    for root in skill_roots:
        write_skill(root, "plan", "x")
    skill = upload("plan")
    admin_user.name = "Ana Reis"
    admin_user.save()
    Skill.objects.update(uploaded_at=timezone.make_aware(datetime(2026, 3, 4, 12)))

    assert Replacement.of("plan", admin_user) == Replacement(
        FOR_EVERYONE,
        "Ana Reis uploaded the current version on Mar 4, 2026. The new one keeps its status and its model.",
        skill.version,
    )

    Skill.objects.update(uploaded_by=None)
    assert Replacement.of("plan", admin_user).body == "The current version is from Mar 4, 2026."
