from __future__ import annotations

import pytest
from plugins.conf import PluginsSettings
from pydantic import ValidationError


def test_a_plugin_may_not_outgrow_the_sandboxs_upload_limit(monkeypatch):
    monkeypatch.setenv("PLUGINS_MAX_BYTES", str(40 * 1024 * 1024))
    encoded = PluginsSettings().MAX_BYTES * 4 // 3
    assert encoded < 64 * 1024 * 1024

    monkeypatch.setenv("PLUGINS_MAX_BYTES", str(40 * 1024 * 1024 + 1))
    with pytest.raises(ValidationError):
        PluginsSettings()
