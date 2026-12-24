from __future__ import annotations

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
