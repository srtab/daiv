from __future__ import annotations

from contextlib import nullcontext

import pytest
from plugins.conf import PluginsSettings
from pydantic import ValidationError

from core.constants import SANDBOX_REQUEST_MAX_BYTES


def test_a_plugin_may_not_outgrow_the_sandboxs_upload_limit(monkeypatch):
    monkeypatch.setenv("PLUGINS_MAX_BYTES", str(40 * 1024 * 1024))
    encoded = PluginsSettings().MAX_BYTES * 4 // 3
    assert encoded < SANDBOX_REQUEST_MAX_BYTES

    monkeypatch.setenv("PLUGINS_MAX_BYTES", str(40 * 1024 * 1024 + 1))
    with pytest.raises(ValidationError):
        PluginsSettings()


@pytest.mark.parametrize(("name", "most"), [("PROMPT_HOOK_MAX_SECONDS", 30), ("TOOL_HOOK_MAX_SECONDS", 25)])
def test_a_hook_the_agent_waits_for_can_be_given_less_time_but_never_more(monkeypatch, name, most):
    assert getattr(PluginsSettings(), name) == most
    for value, accepted in (("12.5", True), (str(most), True), (str(most + 1), False), ("0", False)):
        monkeypatch.setenv(f"PLUGINS_{name}", value)
        with nullcontext() if accepted else pytest.raises(ValidationError):
            assert float(value) == getattr(PluginsSettings(), name)
