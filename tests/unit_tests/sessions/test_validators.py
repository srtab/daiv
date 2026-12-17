from unittest.mock import MagicMock, patch

import pytest
from sessions.validators import MAX_REPOS_PER_BATCH, max_handoff_repositories, validate_repo_list


def _repos(count: int) -> list[dict]:
    return [{"repo_id": f"acme/r{i}", "ref": ""} for i in range(count)]


class TestValidateRepoListLimit:
    @pytest.mark.parametrize(("configured", "expected"), [(30, 30), (150, MAX_REPOS_PER_BATCH), (0, 1)])
    def test_the_limit_is_the_setting_clamped_to_one_and_the_ceiling(self, monkeypatch, configured, expected):
        monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", str(configured))

        assert max_handoff_repositories() == expected

    def test_a_list_over_the_limit_is_refused_naming_it(self):
        with (
            patch("sessions.validators.site_settings", MagicMock(jobs_max_handoff_repositories=3)),
            pytest.raises(ValueError, match="At most 3 repositories"),
        ):
            validate_repo_list(_repos(4))

    def test_a_list_above_twenty_fits_a_raised_limit(self):
        with patch("sessions.validators.site_settings", MagicMock(jobs_max_handoff_repositories=50)):
            assert len(validate_repo_list(_repos(50))) == 50
