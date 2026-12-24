from collections import Counter
from datetime import timedelta

import pytest

from accounts.listing import APIKeyList
from accounts.models import APIKey, User


@pytest.mark.django_db
class TestAPIKeyList:
    def test_the_summary_counts_the_buckets_the_rows_show(self, member_user):
        gone = User.objects.create_user(username="gone", email="gone@test.com", is_active=False)
        keys = APIKeyList(APIKey.objects.select_related("user").order_by("-created"))
        offsets = [None, *(timedelta(days=days) for days in (-1, 0, 13, 14, 15)), timedelta(days=14, seconds=1)]
        for user in (member_user, gone):
            for revoked in (False, True):
                for offset in offsets:
                    _, prefix, hashed_key = APIKey.objects.key_generator.generate()
                    APIKey.objects.create(
                        user=user,
                        name="key",
                        prefix=prefix,
                        hashed_key=hashed_key,
                        revoked=revoked,
                        expires_at=offset if offset is None else keys.now + offset,
                    )

        shown = Counter(row.state.bucket for row in keys.rows(keys.keys))

        assert shown == {"revoked": 14, "expired": 4, "owner_inactive": 5, "expiring": 2, "active": 3}
        assert keys.summary() == {"total": 28, **shown}
