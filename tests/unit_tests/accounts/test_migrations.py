from importlib import import_module

from django.apps import apps

import pytest
from allauth.account.models import EmailAddress

from accounts.models import User

forget_migration = import_module("accounts.migrations.0009_forget_other_addresses")


@pytest.mark.django_db
def test_each_account_keeps_only_the_row_for_its_own_address(service_account):
    member = User.objects.create_user(username="member", email="member@test.com")
    User.objects.filter(pk=member.pk).update(email="Member@Test.com")
    unconfirmed = User.objects.create_user(username="unconfirmed", email="unconfirmed@test.com")
    EmailAddress.objects.create(user=member, email="former@test.com", verified=True, primary=True)
    EmailAddress.objects.create(user=member, email="second@test.com")
    EmailAddress.objects.create(user=member, email="member@test.com", verified=True)
    EmailAddress.objects.create(user=unconfirmed, email="unconfirmed@test.com", primary=True)
    EmailAddress.objects.create(user=service_account, email="service@test.com", verified=True)

    forget_migration.forget_other_addresses(apps, None)

    rows = EmailAddress.objects.values_list("user", "email", "verified")
    assert set(rows) == {(member.pk, "member@test.com", True), (unconfirmed.pk, "unconfirmed@test.com", False)}
