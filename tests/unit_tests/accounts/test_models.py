from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

import pytest

from accounts.managers import CANT_RUN_Q, UserQuerySet
from accounts.models import APIKey, Kind, Role, User


class UserModelTest:
    def test_str(self):
        user = User(email="email")
        assert str(user) == user.email

    def test_str_with_name_defined(self):
        user = User(name="name", email="email")
        assert str(user) == user.name

    def test_str_with_username_defined(self):
        user = User(username="username", email="email")
        assert str(user) == user.username


@pytest.mark.django_db
class TestReaderLanguage:
    """What background code, with no request, reads a person's language as."""

    def test_a_person_who_chose_portuguese_reads_portuguese(self, monkeypatch):
        monkeypatch.setenv("DAIV_LANGUAGE", "en")

        assert User(language="pt").reader_language == "pt"

    @pytest.mark.parametrize("account_language", ["", "xx"])
    def test_a_person_without_a_shipped_language_reads_the_instance_default(self, monkeypatch, account_language):
        monkeypatch.setenv("DAIV_LANGUAGE", "pt")

        assert User(language=account_language).reader_language == "pt"


@pytest.mark.django_db
class TestServiceAccountConstraints:
    @staticmethod
    def _service_account(**fields):
        account = User(username=fields.pop("username", "service_rt"), name="RT", kind=Kind.SERVICE, **fields)
        account.set_unusable_password()
        return account

    def test_two_service_accounts_save_without_an_email(self):
        self._service_account(username="service_rt").save()
        User(username="service_jira", name="Jira sync", kind=Kind.SERVICE).save()

        assert list(User.objects.service_accounts().values_list("email", flat=True)) == [None, None]

    def test_save_stores_a_blank_email_as_null(self):
        account = self._service_account(email="")
        account.save()

        account.refresh_from_db()
        assert account.email is None

    def test_database_refuses_a_service_account_with_an_email(self):
        account = self._service_account()
        account.save()

        with pytest.raises(IntegrityError, match="accounts_service_account_has_no_email"), transaction.atomic():
            User.objects.filter(pk=account.pk).update(email="rt@example.com")

    def test_database_refuses_a_service_account_with_the_admin_role(self):
        with pytest.raises(IntegrityError, match="accounts_service_account_is_member"), transaction.atomic():
            self._service_account(role=Role.ADMIN).save()

    @pytest.mark.parametrize("email", [None, ""])
    def test_database_refuses_a_person_without_an_email(self, email):
        with pytest.raises(IntegrityError, match="accounts_person_has_email"), transaction.atomic():
            User.objects.create(username="nobody", email=email)

    def test_create_user_without_an_email_is_refused(self):
        with pytest.raises(IntegrityError, match="accounts_person_has_email"), transaction.atomic():
            User.objects.create_user(username="nobody")

    def test_database_refuses_a_name_another_service_account_has_in_another_case(self):
        self._service_account(username="service_rt").save()

        with pytest.raises(IntegrityError), transaction.atomic():
            User(username="service_rt2", name="rt", kind=Kind.SERVICE).save()

    def test_a_person_may_share_a_service_accounts_name(self):
        self._service_account().save()

        User.objects.create_user(username="rt-person", email="rt@example.com", name="RT")

        assert User.objects.filter(name="RT").count() == 2


@pytest.mark.django_db
class TestAccountDefaults:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("default_agent_model", "openrouter:anthropic/claude-sonnet-5.5"),
            ("default_agent_thinking_level", "high"),
            ("default_model_failing_since", timezone.now()),
        ],
    )
    def test_database_refuses_defaults_on_a_person(self, member_user, field, value):
        setattr(member_user, field, value)

        with pytest.raises(IntegrityError, match="accounts_person_has_no_defaults"), transaction.atomic():
            member_user.save()

    def test_a_service_account_keeps_its_defaults(self, service_account):
        service_account.default_agent_model = "openrouter:anthropic/claude-sonnet-5.5"
        service_account.default_agent_thinking_level = "high"
        service_account.save()

        service_account.refresh_from_db()
        assert service_account.default_agent_thinking_level == "high"

    @pytest.mark.parametrize(
        ("is_active", "failing", "expected"), [(True, True, True), (False, True, False), (True, False, False)]
    )
    def test_cant_run_while_active_with_an_open_streak(self, service_account, is_active, failing, expected):
        service_account.is_active = is_active
        service_account.default_model_failing_since = timezone.now() if failing else None

        service_account.save()

        assert service_account.cant_run is expected
        assert User.objects.filter(CANT_RUN_Q).exists() is expected


@pytest.mark.django_db
class TestDefaultModelStreak:
    @pytest.fixture
    def dora(self, admin_user):
        User.objects.create_user(username="ivo", email="ivo@test.com", role=Role.ADMIN, is_active=False)
        return User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)

    @staticmethod
    def _poked(change):
        with (
            patch("core.ui_events.publisher.notifications_changed") as publish,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            result = change()
        return result, sorted(c.args[0] for c in publish.call_args_list)

    def test_opening_stamps_the_start_once_and_pokes_every_active_admin_once(self, service_account, admin_user, dora):
        opened, poked = self._poked(service_account.open_default_model_streak)
        started = service_account.default_model_failing_since
        again, poked_again = self._poked(User.objects.get(pk=service_account.pk).open_default_model_streak)

        assert (opened, again) == (True, False)
        assert poked == sorted([admin_user.pk, dora.pk])
        assert poked_again == []
        service_account.refresh_from_db()
        assert service_account.default_model_failing_since == started

    def test_a_stale_copy_takes_the_open_streaks_start(self, service_account):
        service_account.open_default_model_streak()
        stale = User.objects.get(pk=service_account.pk)
        stale.default_model_failing_since = None

        assert stale.open_default_model_streak() is False
        assert stale.default_model_failing_since == service_account.default_model_failing_since

    def test_ending_clears_the_start_once_and_pokes_every_active_admin(self, service_account, admin_user, dora):
        service_account.open_default_model_streak()

        ended, poked = self._poked(service_account.end_default_model_streak)
        again, poked_again = self._poked(service_account.end_default_model_streak)

        assert (ended, again) == (True, False)
        assert (poked, poked_again) == (sorted([admin_user.pk, dora.pk]), [])
        service_account.refresh_from_db()
        assert service_account.default_model_failing_since is None

    def test_a_person_never_opens_one(self, member_user):
        assert member_user.open_default_model_streak() is False
        member_user.refresh_from_db()
        assert member_user.default_model_failing_since is None


@pytest.mark.django_db
class TestUserManager:
    def test_by_email_ignores_case_and_prefers_the_exact_address(self):
        capitals = User.objects.create_user(username="capitals", email="Dev@test.com")
        assert User.objects.by_email("dev@TEST.com") == capitals

        lowercase = User.objects.create_user(username="lowercase", email="dev@test.com")
        assert User.objects.by_email("Dev@test.com") == lowercase

    def test_by_email_refuses_a_look_alike_the_database_matches(self):
        User.objects.create_user(username="mike", email="mike@test.com")

        with patch.object(UserQuerySet, "filter", lambda self, **kwargs: self.all()):
            assert User.objects.by_email("m\u0131ke@test.com") is None

    def test_service_accounts_and_people_split_users_by_kind(self, service_account, member_user):
        assert list(User.objects.service_accounts()) == [service_account]
        assert list(User.objects.people()) == [member_user]

    def test_is_service_account(self, service_account, member_user):
        assert service_account.is_service_account
        assert not member_user.is_service_account

    def test_active_admins_leaves_out_inactive_admins_members_and_service_accounts(
        self, admin_user, member_user, service_account
    ):
        second = User.objects.create_user(username="admin2", email="admin2@test.com", role=Role.ADMIN)
        User.objects.create_user(username="gone", email="gone@test.com", role=Role.ADMIN, is_active=False)

        assert list(User.objects.active_admins()) == [admin_user, second]


class TestAPIKeyDaysUntilExpiry:
    NOW = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("expires_at", "expected"),
        [
            (None, None),
            (NOW + timedelta(days=30), 30),
            (NOW + timedelta(days=9, hours=1), 10),
            (NOW + timedelta(minutes=1), 1),
            (NOW, 0),
            (NOW - timedelta(days=2), 0),
        ],
    )
    def test_whole_days_left_rounded_up(self, expires_at, expected):
        assert APIKey(expires_at=expires_at).days_until_expiry(self.NOW) == expected


def _key(user, *, expires_at=None, revoked=False):
    _, prefix, hashed = APIKey.objects.key_generator.generate()
    return APIKey.objects.create(
        user=user, name="RT production", prefix=prefix, hashed_key=hashed, expires_at=expires_at, revoked=revoked
    )


@pytest.mark.django_db
class TestAPIKeyAlerting:
    NOW = datetime(2027, 2, 24, 12, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("expires_at", "alerting", "days_left"),
        [
            (NOW + timedelta(days=14), True, 14),
            (NOW + timedelta(days=14, seconds=1), False, 15),
            (NOW, True, 0),
            (NOW - timedelta(days=30), True, 0),
            (None, False, None),
        ],
        ids=["14-days", "14-days-and-a-second", "at-expiry", "long-expired", "never-expires"],
    )
    def test_a_service_accounts_key_alerts_in_the_days_its_row_counts_as_expiring_and_past_its_expiry(
        self, service_account, expires_at, alerting, days_left
    ):
        key = _key(service_account, expires_at=expires_at)

        assert list(APIKey.objects.alerting(self.NOW)) == ([key] if alerting else [])
        assert key.days_until_expiry(self.NOW) == days_left

    def test_a_revoked_key_or_a_persons_key_never_alerts(self, service_account, member_user):
        _key(service_account, expires_at=self.NOW, revoked=True)
        _key(member_user, expires_at=self.NOW)

        assert not APIKey.objects.alerting(self.NOW).exists()
