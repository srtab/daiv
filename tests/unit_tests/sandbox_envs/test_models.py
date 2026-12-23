from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404

import pytest
from sandbox_envs.models import SandboxEnvironment, Visibility

from accounts.models import Role, User


@pytest.fixture
def user(db) -> User:
    return User.objects.create_user(username="alice", email="alice@example.com", password="x")  # noqa: S106


@pytest.fixture
def user2(db) -> User:
    return User.objects.create_user(username="bob", email="bob@example.com", password="x")  # noqa: S106


def test_user_env_requires_user(db):
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.USER, user=None, name="x", base_image="python:3.12")


def test_global_env_forbids_user(db, user):
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, user=user, name="x", base_image="python:3.12")


def test_user_env_name_unique_per_user(db, user, user2):
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="a")
    # Same user, same name → conflict.
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="b")
    # Different user, same name → allowed.
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=user2, name="dev", base_image="c")


def test_global_env_name_unique(db):
    # Clear the seeded GLOBAL "Default" from the data migration before asserting uniqueness.
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="a")
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Default", base_image="b")


def test_only_one_global_default(db):
    # Clear the seeded GLOBAL default from the data migration so this test owns the row.
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="A", base_image="a", is_default=True)
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="B", base_image="b", is_default=True)


def test_is_default_only_on_global(db, user):
    with transaction.atomic(), pytest.raises(IntegrityError):
        SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="x", base_image="a", is_default=True)


def test_env_vars_encryption_round_trip(db, user):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="python:3.12",
        env_vars=[{"name": "TOKEN", "value": "s3cret", "is_secret": True}],
    )
    env.refresh_from_db()
    assert env.env_vars == [{"name": "TOKEN", "value": "s3cret", "is_secret": True}]
    # Raw column is ciphertext, not plaintext.
    assert "s3cret" not in (env._env_vars_encrypted or "")


def test_promote_as_default_atomically_swaps_existing_default(db):
    """Calling promote_as_default on a new GLOBAL env must demote the prior
    default so the partial unique index ``env_one_global_default`` is satisfied."""
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    old = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="Old", base_image="a", is_default=True)
    new = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="New", base_image="b", is_default=False)
    new.promote_as_default()
    old.refresh_from_db()
    new.refresh_from_db()
    assert old.is_default is False
    assert new.is_default is True


def test_promote_as_default_rejects_user_scope(db, user):
    from django.core.exceptions import ValidationError

    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="a")
    with pytest.raises(ValidationError):
        env.promote_as_default()
    env.refresh_from_db()
    assert env.is_default is False


@pytest.mark.django_db
class TestRepoIdsField:
    def test_repo_ids_defaults_to_empty_list(self):
        user = User.objects.create(username="u", email="u@x.test")
        env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="env", base_image="python:3.14")
        assert env.repo_ids == []

    def test_repo_ids_stores_provided_list(self):
        user = User.objects.create(username="u", email="u@x.test")
        env = SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=["acme/foo", "acme/bar"]
        )
        env.refresh_from_db()
        assert env.repo_ids == ["acme/foo", "acme/bar"]


@pytest.mark.django_db
class TestRepoIdsValidation:
    def _make_user(self, name="u"):
        return User.objects.create(username=name, email=f"{name}@x.test")

    def test_empty_list_is_valid(self):
        user = self._make_user()
        env = SandboxEnvironment(scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=[])
        env.full_clean()  # no raise

    def test_blank_entry_rejected(self):
        from django.core.exceptions import ValidationError

        user = self._make_user()
        env = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=["  "]
        )
        with pytest.raises(ValidationError) as exc:
            env.full_clean()
        assert "repo_ids" in exc.value.error_dict

    @pytest.mark.parametrize("repo_id", ["acme/foo", "dipcode/omd/omd-theme", "dipcode/omd/wordpress/omd-theme"])
    def test_slash_separated_paths_accepted(self, repo_id):
        user = self._make_user()
        env = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=[repo_id]
        )
        env.full_clean()
        assert env.repo_ids == [repo_id]

    @pytest.mark.parametrize(
        "repo_id",
        ["acme", "acme/", "/acme/foo", "acme//foo", "acme foo/bar", "acme\tfoo/bar", "https://github.com/owner/repo"],
    )
    def test_invalid_format_rejected(self, repo_id):
        from django.core.exceptions import ValidationError

        user = self._make_user()
        env = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=[repo_id]
        )
        with pytest.raises(ValidationError) as exc:
            env.full_clean()
        assert "repo_ids" in exc.value.error_dict

    def test_duplicate_within_same_env_rejected(self):
        from django.core.exceptions import ValidationError

        user = self._make_user()
        env = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=["acme/foo", "acme/foo"]
        )
        with pytest.raises(ValidationError) as exc:
            env.full_clean()
        assert "repo_ids" in exc.value.error_dict

    def test_repo_id_strings_are_stripped(self):
        user = self._make_user()
        env = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="env", base_image="python:3.14", repo_ids=["  acme/foo  "]
        )
        env.full_clean()
        assert env.repo_ids == ["acme/foo"]

    def test_two_user_envs_same_user_conflicting_repo_blocked(self):
        from django.core.exceptions import ValidationError

        user = self._make_user()
        SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=user, name="a", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_b = SandboxEnvironment(
            scope=Visibility.USER, user=user, name="b", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        with pytest.raises(ValidationError) as exc:
            env_b.full_clean()
        assert "repo_ids" in exc.value.error_dict
        assert "acme/foo" in str(exc.value)

    def test_two_users_can_each_claim_same_repo(self):
        u1 = self._make_user("u1")
        u2 = self._make_user("u2")
        SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=u1, name="a", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_b = SandboxEnvironment(
            scope=Visibility.USER, user=u2, name="b", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_b.full_clean()  # no raise

    def test_user_and_global_can_share_repo_id(self):
        u = self._make_user()
        SandboxEnvironment.objects.create(
            scope=Visibility.GLOBAL, name="g", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_user = SandboxEnvironment(
            scope=Visibility.USER, user=u, name="u", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_user.full_clean()  # no raise

    def test_two_global_envs_conflicting_repo_blocked(self):
        from django.core.exceptions import ValidationError

        SandboxEnvironment.objects.create(
            scope=Visibility.GLOBAL, name="g1", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env_b = SandboxEnvironment(scope=Visibility.GLOBAL, name="g2", base_image="python:3.14", repo_ids=["acme/foo"])
        with pytest.raises(ValidationError) as exc:
            env_b.full_clean()
        assert "repo_ids" in exc.value.error_dict

    def test_editing_env_does_not_conflict_with_itself(self):
        user = self._make_user()
        env = SandboxEnvironment.objects.create(
            scope=Visibility.USER, user=user, name="a", base_image="python:3.14", repo_ids=["acme/foo"]
        )
        env.repo_ids = ["acme/foo", "acme/bar"]
        env.full_clean()  # no raise — self-overlap is fine


@pytest.fixture
def admin_user(db) -> User:
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()
    return User.objects.create_user(username="a", email="a@e.com", password="x", role=Role.ADMIN)  # noqa: S106


@pytest.fixture
def _clear_global_envs(db):
    SandboxEnvironment.objects.filter(scope=Visibility.GLOBAL).delete()


@pytest.mark.django_db
def test_manager_global_envs_returns_only_global_rows_ordered_by_name(user, _clear_global_envs):
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="bravo", base_image="g")
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="alpha", base_image="g")
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    names = list(SandboxEnvironment.objects.global_envs().values_list("name", flat=True))
    assert names == ["alpha", "bravo"]


@pytest.mark.django_db
def test_manager_user_envs_returns_only_caller_owned_rows(user, _clear_global_envs):
    other = User.objects.create_user(username="other", email="o@e.com", password="x")  # noqa: S106
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="mine", base_image="x")
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=other, name="theirs", base_image="x")
    SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="global", base_image="g")
    names = list(SandboxEnvironment.objects.user_envs(user).values_list("name", flat=True))
    assert names == ["mine"]


@pytest.mark.django_db
def test_manager_global_default_returns_marked_row_or_none(user, _clear_global_envs):
    assert SandboxEnvironment.objects.global_default() is None
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="d", base_image="g", is_default=True)
    assert SandboxEnvironment.objects.global_default() == env


@pytest.mark.django_db
def test_manager_visible_to_returns_user_envs_and_all_globals(user, _clear_global_envs):
    other = User.objects.create_user(username="other", email="o@e.com", password="x")  # noqa: S106
    mine = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="mine", base_image="x")
    SandboxEnvironment.objects.create(scope=Visibility.USER, user=other, name="theirs", base_image="x")
    g1 = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g1", base_image="g")
    g2 = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g2", base_image="g")
    visible = list(SandboxEnvironment.objects.visible_to(user))
    assert set(visible) == {mine, g1, g2}


@pytest.mark.django_db
def test_manager_scoped_get_returns_owner_user_env(user, _clear_global_envs):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    assert SandboxEnvironment.objects.scoped_get(user, env.pk) == env


@pytest.mark.django_db
def test_manager_scoped_get_raises_http404_for_non_owner_user_env(user, _clear_global_envs):
    other = User.objects.create_user(username="other", email="o@e.com", password="x")  # noqa: S106
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=other, name="dev", base_image="x")
    with pytest.raises(Http404):
        SandboxEnvironment.objects.scoped_get(user, env.pk)


@pytest.mark.django_db
def test_manager_scoped_get_raises_permission_denied_for_non_admin_global(user, _clear_global_envs):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g", base_image="g")
    with pytest.raises(PermissionDenied):
        SandboxEnvironment.objects.scoped_get(user, env.pk)


@pytest.mark.django_db
def test_manager_scoped_get_returns_global_for_admin(admin_user):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g", base_image="g")
    assert SandboxEnvironment.objects.scoped_get(admin_user, env.pk) == env


@pytest.mark.django_db
def test_manager_scoped_get_raises_http404_for_missing_pk(user, _clear_global_envs):
    import uuid

    with pytest.raises(Http404):
        SandboxEnvironment.objects.scoped_get(user, uuid.uuid4())


@pytest.mark.django_db
def test_summary_returns_all_segments_joined(user):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="rust:1.83",
        cpus=Decimal("2"),
        memory_bytes=4 * 2**30,
        egress_policy={"default": "allow", "intercept": "all", "rules": []},
    )
    assert env.summary == "rust:1.83 · 2 CPU · 4 GiB · net"


@pytest.mark.django_db
def test_summary_omits_missing_segments(user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine:3.20")
    assert env.summary == "alpine:3.20"


@pytest.mark.django_db
def test_summary_includes_network_only_when_explicitly_enabled(user):
    # No egress_policy ⇒ network off ⇒ no "net" segment
    env_off = SandboxEnvironment.objects.create(
        scope=Visibility.USER, user=user, name="off", base_image="alpine", egress_policy=None
    )
    # egress_policy set ⇒ network on ⇒ "net" segment present
    env_on = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="on",
        base_image="alpine",
        egress_policy={"default": "allow", "intercept": "all", "rules": []},
    )
    assert "net" not in env_off.summary
    assert "net" in env_on.summary


@pytest.mark.django_db
def test_short_summary_joins_base_image_and_net(user):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="rust:1.83",
        cpus=Decimal("2"),
        memory_bytes=4 * 2**30,
        egress_policy={"default": "allow", "intercept": "all", "rules": []},
    )
    assert env.short_summary == "rust:1.83 · net"


@pytest.mark.django_db
def test_short_summary_omits_net_when_disabled(user):
    # No egress_policy ⇒ network off ⇒ short_summary has no "net" segment
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER, user=user, name="dev", base_image="alpine:3.20", egress_policy=None
    )
    assert env.short_summary == "alpine:3.20"


@pytest.mark.django_db
def test_summary_formats_memory_in_mib_when_not_whole_gib(user):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="busybox",
        cpus=Decimal("0.5"),
        memory_bytes=512 * 2**20,
    )
    assert env.summary == "busybox · 0.5 CPU · 512 MiB"


@pytest.mark.django_db
def test_summary_empty_for_env_with_no_fields_set(_clear_global_envs):
    # GLOBAL env with no base_image/cpus/memory/network — summary should be "".
    env = SandboxEnvironment(scope=Visibility.GLOBAL, name="empty", base_image="")
    assert env.summary == ""


@pytest.mark.parametrize(
    ("scope", "is_default", "expected"),
    [
        (Visibility.GLOBAL, True, True),
        (Visibility.GLOBAL, False, False),
        (Visibility.USER, True, False),
        (Visibility.USER, False, False),
    ],
)
def test_is_global_default(scope, is_default, expected):
    env = SandboxEnvironment(scope=scope, name="x", base_image="b", is_default=is_default)
    assert env.is_global_default is expected


@pytest.mark.django_db
def test_can_delete_blocks_global_default(_clear_global_envs):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="d", base_image="g", is_default=True)
    ok, msg = env.can_delete()
    assert ok is False
    assert "default" in msg.lower()


@pytest.mark.django_db
def test_can_delete_allows_user_env(user):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="x")
    assert env.can_delete() == (True, None)


@pytest.mark.django_db
def test_can_delete_allows_non_default_global(_clear_global_envs):
    env = SandboxEnvironment.objects.create(scope=Visibility.GLOBAL, name="g", base_image="g", is_default=False)
    assert env.can_delete() == (True, None)


def _egress_env(**over):
    """Unsaved GLOBAL env carrying an egress config, for clean()/validator unit tests."""
    base = {
        "scope": Visibility.GLOBAL,
        "name": "egress",
        "base_image": "python:3.12",
        "egress_policy": {
            "default": "deny",
            "intercept": "credentialed",
            "rules": [{"host": "*.github.com", "methods": ["GET"], "inject": "gh"}],
        },
        "egress_secrets": {"gh": {"header": "Authorization", "value": "Bearer t"}},
    }
    base.update(over)
    return SandboxEnvironment(**base)


def test_validate_egress_accepts_valid_config():
    _egress_env()._validate_egress()  # must not raise


def test_validate_egress_rejects_dangling_inject():
    from django.core.exceptions import ValidationError

    env = _egress_env(egress_secrets={})  # rule injects "gh" but no such secret
    with pytest.raises(ValidationError):
        env._validate_egress()


def test_validate_egress_rejects_bad_default():
    from django.core.exceptions import ValidationError

    env = _egress_env(egress_policy={"default": "sometimes", "intercept": "all", "rules": []})
    with pytest.raises(ValidationError):
        env._validate_egress()


def test_egress_secrets_encrypted_at_rest():
    env = _egress_env()
    assert env._egress_secrets_encrypted  # ciphertext populated by the descriptor
    assert "Bearer t" not in env._egress_secrets_encrypted


def test_validate_egress_rejects_too_many_rules():
    from django.core.exceptions import ValidationError

    from sandbox_envs.models import EGRESS_MAX_RULES

    rules = [{"host": f"h{i}.example"} for i in range(EGRESS_MAX_RULES + 1)]
    env = _egress_env(egress_policy={"default": "deny", "intercept": "all", "rules": rules}, egress_secrets={})
    with pytest.raises(ValidationError, match="Too many egress rules"):
        env._validate_egress()


def test_validate_egress_rejects_too_many_secrets():
    from django.core.exceptions import ValidationError

    from sandbox_envs.models import EGRESS_MAX_SECRETS

    secrets = {f"s{i}": {"header": "Authorization", "value": "v"} for i in range(EGRESS_MAX_SECRETS + 1)}
    env = _egress_env(egress_policy={"default": "deny", "intercept": "all", "rules": []}, egress_secrets=secrets)
    with pytest.raises(ValidationError, match="Too many egress secrets"):
        env._validate_egress()


def test_validate_egress_rejects_non_dict_policy():
    """A hand-edited/drifted row whose egress_policy is not an object is rejected (defence-in-depth:
    the form always produces a dict, but a tampered row must not reach from_stored)."""
    from django.core.exceptions import ValidationError

    env = _egress_env(egress_policy=["not", "a", "dict"], egress_secrets={})
    with pytest.raises(ValidationError, match="must be an object"):
        env._validate_egress()


def test_validate_egress_rejects_non_dict_secrets():
    """Decrypted egress_secrets that is not an object is rejected before from_stored iterates it."""
    from django.core.exceptions import ValidationError

    env = _egress_env(egress_policy={"default": "deny", "intercept": "all", "rules": []}, egress_secrets=["nope"])
    with pytest.raises(ValidationError, match="must be an object"):
        env._validate_egress()


def test_validate_egress_rejects_oversized_secrets_blob():
    """The encrypted secrets blob is capped at 32 KiB to bound payload size reaching the sidecar."""
    from django.core.exceptions import ValidationError

    env = _egress_env(
        egress_policy={"default": "deny", "intercept": "all", "rules": []},
        egress_secrets={"big": {"header": "Authorization", "value": "x" * 40000}},
    )
    with pytest.raises(ValidationError, match="32 KiB"):
        env._validate_egress()


def test_validate_egress_rejects_reserved_platform_secret_name():
    """A user-defined egress secret named ``__daiv_git_platform__`` (or a rule injecting it) must be
    rejected at save time: ``with_platform_credentials`` overwrites that key at runtime, so allowing it in
    stored config would let a user silently shadow DAIV's authenticated git-platform credential."""
    from django.core.exceptions import ValidationError

    from core.sandbox.egress import PLATFORM_EGRESS_SECRET_NAME

    env = _egress_env(
        egress_policy={
            "default": "deny",
            "intercept": "all",
            "rules": [{"host": "example.com", "methods": ["GET"], "inject": PLATFORM_EGRESS_SECRET_NAME}],
        },
        egress_secrets={PLATFORM_EGRESS_SECRET_NAME: {"header": "Authorization", "value": "Bearer t"}},
    )
    with pytest.raises(ValidationError, match="reserved"):
        env._validate_egress()


def test_validate_egress_rejects_numbered_platform_secret_name():
    from django.core.exceptions import ValidationError

    from core.sandbox.egress import PLATFORM_EGRESS_SECRET_NAME

    env = _egress_env(
        egress_policy={"default": "deny", "intercept": "all", "rules": []},
        egress_secrets={f"{PLATFORM_EGRESS_SECRET_NAME}2": {"header": "Authorization", "value": "Bearer t"}},
    )
    with pytest.raises(ValidationError, match="reserved"):
        env._validate_egress()


@pytest.mark.django_db
def test_summary_marks_net_when_egress_policy_present():
    on = SandboxEnvironment(
        scope=Visibility.GLOBAL, name="on", base_image="python:3.14", egress_policy={"default": "allow", "rules": []}
    )
    off = SandboxEnvironment(scope=Visibility.GLOBAL, name="off", base_image="python:3.14", egress_policy=None)
    assert "net" in on.summary and "net" in on.short_summary
    assert "net" not in off.summary and "net" not in off.short_summary
    assert not hasattr(off, "network_enabled")


@pytest.mark.django_db
@pytest.mark.parametrize("switch", ["browser", "docker"])
def test_a_switch_is_off_by_default(user, switch):
    env = SandboxEnvironment.objects.create(scope=Visibility.USER, user=user, name="dev", base_image="alpine:3.20")
    assert getattr(env, f"{switch}_enabled") is False
    assert switch not in env.summary
    assert switch not in env.short_summary


@pytest.mark.django_db
@pytest.mark.parametrize("switch", ["browser", "docker"])
def test_summaries_name_a_switch_when_it_is_on(user, switch):
    env = SandboxEnvironment.objects.create(
        scope=Visibility.USER,
        user=user,
        name="dev",
        base_image="node:22",
        egress_policy={"default": "allow", "intercept": "all", "rules": []},
        **{f"{switch}_enabled": True},
    )
    assert env.summary == f"node:22 · net · {switch}"
    assert env.short_summary == f"node:22 · net · {switch}"
