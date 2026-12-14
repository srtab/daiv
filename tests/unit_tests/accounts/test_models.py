from datetime import UTC, datetime, timedelta

from django.db import IntegrityError, transaction

import pytest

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
class TestUserManager:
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
