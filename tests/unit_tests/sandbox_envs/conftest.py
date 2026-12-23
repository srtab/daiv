from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def sandbox_probe():
    """The environment form asks the sandbox service each time it renders, so no test reaches a real one."""
    with patch("sandbox_envs.views.SandboxCapabilityProbe.aget", AsyncMock(return_value=None)) as probe:
        yield probe
