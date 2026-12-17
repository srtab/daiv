import re
import runpy

from django.core.exceptions import ImproperlyConfigured

import pytest

from tests.unit_tests.test_template_comments import DAIV_DIR

I18N_SETTINGS = DAIV_DIR / "daiv" / "settings" / "components" / "i18n.py"


def test_the_time_zone_defaults_to_lisbon(monkeypatch):
    monkeypatch.delenv("DAIV_TIME_ZONE", raising=False)

    assert runpy.run_path(str(I18N_SETTINGS))["TIME_ZONE"] == "Europe/Lisbon"


def test_the_environment_sets_the_time_zone(monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")

    assert runpy.run_path(str(I18N_SETTINGS))["TIME_ZONE"] == "Europe/Berlin"


@pytest.mark.parametrize("value", ["Mars/Olympus", "", "../etc/passwd"])
def test_a_time_zone_that_is_not_one_stops_the_process(monkeypatch, value):
    monkeypatch.setenv("DAIV_TIME_ZONE", value)

    with pytest.raises(ImproperlyConfigured, match=re.escape(f"DAIV_TIME_ZONE is {value!r}")):
        runpy.run_path(str(I18N_SETTINGS))
