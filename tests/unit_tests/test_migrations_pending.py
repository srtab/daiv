"""Lives at the top of tests/unit_tests/ rather than in an app package: it covers every app's models."""

from io import StringIO

from django.core.management import call_command

import pytest


@pytest.mark.django_db
def test_every_model_change_has_a_migration():
    out = StringIO()

    call_command("makemigrations", "--check", "--dry-run", stdout=out)

    assert "No changes detected" in out.getvalue()
