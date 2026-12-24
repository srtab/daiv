from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(autouse=True)
def sandbox_probe():
    """The sandbox settings ask the sandbox service on every view, so no test reaches a real one."""
    with patch("configuration.views.SandboxCapabilityProbe.aget", AsyncMock(return_value=None)) as probe:
        yield probe


def formset_data(prefix: str, rows: list[dict], *, initial: int = 0) -> dict[str, str]:
    """A POST dict for the formset under ``prefix``, one row per dict in ``rows``."""
    data = {
        f"{prefix}-TOTAL_FORMS": str(len(rows)),
        f"{prefix}-INITIAL_FORMS": str(initial),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
    }
    for index, row in enumerate(rows):
        data.update({f"{prefix}-{index}-{field}": str(value) for field, value in row.items()})
    return data
