from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.utils import timezone

import pytest
from plugins.conf import settings
from plugins.models import Plugin, PluginScope, PluginSkillModel, PluginVersion
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, PluginService, ReviewedVersion, ReviewToken
from plugins.sources import FetchWatch, GitSource, PluginFetcher
from plugins.storage import PluginArchive
from plugins.tasks import install_plugin_task, review_plugin_task

from accounts.models import Role
from core.model_choice import ModelChoice
from core.ssrf import BlockedAddressError, PublicResolver
from tests.unit_tests.plugins.helpers import install, install_for_everyone, plugin_json, refusal, skill

pytestmark = pytest.mark.django_db

OPTION = {"type": "string", "title": "API key", "description": "d", "required": True}
FILES = plugin_json(version="1.0") | {"skills/a/SKILL.md": skill()}


@pytest.fixture
def repository(git_server):
    repository = git_server.repository()
    repository.commit(FILES)
    return repository


@pytest.fixture
def source(git_server, repository):
    return GitSource.parse(git_server.url())


def review(user, source, scope=PluginScope.USER) -> dict:
    return PluginService(user).start_review(source, scope).read()


def install_review(user, reviewed: dict) -> dict:
    return PluginService(user).start_install(reviewed["token"]).read()


def refused_code(state: dict) -> str:
    assert state["status"] == FetchStatus.REFUSED
    return state["reason"]["code"]


def stored_archives() -> list[str]:
    return default_storage.listdir("plugins")[1] if default_storage.exists("plugins") else []


def assert_nothing_stored() -> None:
    assert not Plugin.objects.exists()
    assert not PluginVersion.objects.exists()
    assert stored_archives() == []


class TestReview:
    def test_leaves_what_it_found_for_the_page_and_stores_nothing(self, member_user, source, work_root):
        state = review(member_user, source)
        assert state["status"] == FetchStatus.REVIEWED
        assert state["manifest"]["name"] == "hookify"
        assert state["commit"] == ReviewToken.read(member_user.pk, state["token"]).commit
        assert_nothing_stored()
        assert list(work_root.iterdir()) == []

    def test_refuses_a_name_the_person_holds(self, member_user, admin_user, source):
        install(member_user)
        assert refused_code(review(member_user, source)) == Code.NAME_TAKEN
        assert review(admin_user, source)["status"] == FetchStatus.REVIEWED

    def test_refuses_at_the_limit_before_fetching(self, member_user, source, git_server, limits):
        limits(MAX_PER_PERSON=2)
        install(member_user, plugin_json(name="a"))
        install(member_user, plugin_json(name="b"))
        with pytest.raises(PluginRefusedError) as refused:
            PluginService(member_user).start_review(source)
        assert str(refused.value.reason) == "You have 2 plugins, the most allowed. Remove one first."
        assert git_server.requests == []

    def test_reviews_a_plugin_whose_required_option_only_the_person_can_fill(self, member_user, source, repository):
        repository.commit(plugin_json(userConfig={"key": OPTION}))
        state = review(member_user, source)
        assert state["status"] == FetchStatus.REVIEWED
        assert state["manifest"]["options"]["key"]["title"] == "API key"

    def test_names_the_hosts_daiv_cannot_connect_to_now(self, member_user, source, repository, monkeypatch):
        def resolve(host, timeout=None):
            if host == "internal.example.com":
                raise BlockedAddressError(host)
            return ["127.0.0.1"]

        servers = {name: {"type": "http", "url": f"https://{name}.example.com/mcp"} for name in ("public", "internal")}
        repository.commit(plugin_json(mcpServers=servers))
        monkeypatch.setattr(PublicResolver, "resolve", resolve)

        assert review(member_user, source)["blocked_hosts"] == ["internal.example.com"]

    def test_is_kept_only_briefly_until_its_page_reads_it(self, member_user, source):
        fetch = Fetch.start(member_user.pk, source)
        with patch("plugins.services.cache.set", wraps=cache.set) as kept:
            PluginService(member_user).run_review(fetch)
        assert kept.call_args.args[2] == Fetch.PAGE_SECONDS
        with patch("plugins.services.cache.touch") as kept:
            fetch.read()
        assert kept.call_args.args[1] == settings.REVIEW_TTL

    @pytest.mark.parametrize("code", [Code.TIME_LIMIT, Code.CANCELLED, Code.INTERRUPTED])
    def test_what_ends_a_fetch_also_ends_the_reading_of_its_files(
        self, member_user, source, monkeypatch, worker_shutdown, code
    ):
        fetch = Fetch.start(member_user.pk, source)
        fetch_files = PluginFetcher.fetch

        def fetch_then_stop(fetcher):
            fetched = fetch_files(fetcher)
            match code:
                case Code.TIME_LIMIT:
                    fetcher._watch._deadline = 0
                case Code.CANCELLED:
                    fetch.cancel()
                case Code.INTERRUPTED:
                    worker_shutdown.request()
            return fetched

        monkeypatch.setattr(FetchWatch, "CANCEL_POLL_SECONDS", 0)
        monkeypatch.setattr(PluginFetcher, "fetch", fetch_then_stop)
        PluginService(member_user).run_review(fetch)
        assert refused_code(fetch.read()) == code

    def test_an_unexpected_error_ends_the_fetch_for_its_page(self, member_user, source, caplog):
        with patch("plugins.services.ManifestReader.read", side_effect=RuntimeError):
            state = review(member_user, source)
        assert refused_code(state) == Code.INTERRUPTED
        assert [record.levelno for record in caplog.records if record.name == "daiv.plugins"] == [logging.ERROR]

    def test_a_person_has_one_fetch_at_a_time(self, member_user, admin_user, source, git_server):
        running = Fetch.start(member_user.pk, source)
        reviewed = ReviewToken.sign(member_user.pk, ReviewedVersion(source, "c" * 40, "a" * 96, "b" * 96))
        service = PluginService(member_user)
        assert refusal(service.start_review, source).code == Code.FETCH_RUNNING
        assert refusal(service.start_install, reviewed).code == Code.FETCH_RUNNING
        assert git_server.requests == []
        assert review(admin_user, source)["status"] == FetchStatus.REVIEWED

        service.run_review(running)
        assert review(member_user, source)["status"] == FetchStatus.REVIEWED

    def test_a_refused_fetch_makes_way_for_the_next(self, member_user, git_server, source):
        assert refused_code(review(member_user, GitSource.parse(git_server.url("missing")))) == Code.NOT_FOUND
        assert review(member_user, source)["status"] == FetchStatus.REVIEWED

    def test_a_cancelled_fetch_makes_way_at_once_only_while_it_is_queued(self, member_user, source, git_server):
        queued = Fetch.start(member_user.pk, source)
        queued.cancel()
        running = Fetch.start(member_user.pk, source)
        PluginService(member_user).run_review(queued)
        assert refused_code(queued.read()) == Code.CANCELLED
        assert git_server.requests == []

        running.begin()
        running.cancel()
        with pytest.raises(PluginRefusedError):
            Fetch.start(member_user.pk, source)

    def test_a_fetch_that_was_not_queued_makes_way(self, member_user, source):
        with patch("plugins.tasks.review_plugin_task") as task:
            task.enqueue.side_effect = RuntimeError
            with pytest.raises(RuntimeError):
                PluginService(member_user).start_review(source)
        assert review(member_user, source)["status"] == FetchStatus.REVIEWED

    def test_another_persons_fetch_is_unknown(self, member_user, admin_user, source):
        fetch = PluginService(member_user).start_review(source)
        assert Fetch(admin_user.pk, fetch.id).read() is None


class TestInstall:
    def test_stores_the_reviewed_version(self, member_user, source):
        reviewed = review(member_user, source)
        state = install_review(member_user, reviewed)
        plugin = Plugin.objects.get()
        version = plugin.active_version
        assert state == {
            "status": FetchStatus.INSTALLED,
            "source": source.as_dict(),
            "scope": PluginScope.USER,
            "plugin_id": plugin.pk,
        }
        assert (plugin.user, plugin.name, plugin.source) == (member_user, "hookify", source)
        assert version.commit == reviewed["commit"]
        assert version.manifest_data == reviewed["manifest"]
        assert version.manifest.digest == version.manifest_digest
        assert stored_archives() == [version.archive_digest]
        content = default_storage.open(PluginArchive.key(version.archive_digest)).read()
        assert PluginArchive(content).digest == version.archive_digest

    def test_two_people_share_one_archive(self, member_user, admin_user, source):
        for user in (member_user, admin_user):
            install_review(user, review(user, source))
        assert Plugin.objects.count() == PluginVersion.objects.count() == 2
        assert len(stored_archives()) == 1

    def test_installs_the_reviewed_commit_of_a_branch_that_moved(self, member_user, source, repository):
        reviewed = review(member_user, source)
        repository.commit(plugin_json(version="2.0"))
        install_review(member_user, reviewed)
        assert Plugin.objects.get().active_version.manifest.version == "1.0"

    def test_refuses_when_the_reviewed_commit_is_gone(self, member_user, source, repository, git_server):
        reviewed = review(member_user, source)
        repository.replace_history(plugin_json(version="2.0"))
        assert refused_code(install_review(member_user, reviewed)) == Code.REVIEW_EXPIRED
        assert_nothing_stored()

    @pytest.mark.parametrize("code", [Code.TIME_LIMIT, Code.INTERRUPTED])
    def test_says_why_the_second_fetch_ended(self, member_user, source, code):
        reviewed = review(member_user, source)
        with patch.object(PluginFetcher, "fetch", side_effect=PluginRefusedError(code, seconds=120)):
            assert refused_code(install_review(member_user, reviewed)) == code
        assert_nothing_stored()

    def test_keeps_its_outcome_for_a_page_that_was_away(self, member_user, source):
        token = ReviewToken.read(member_user.pk, review(member_user, source)["token"])
        fetch = Fetch.start(member_user.pk, source)
        with patch("plugins.services.cache.set", wraps=cache.set) as kept:
            PluginService(member_user).run_install(fetch, token)
        assert kept.call_args.args[2] == settings.REVIEW_TTL
        assert fetch.read()["status"] == FetchStatus.INSTALLED

    @pytest.mark.parametrize("digest", ["plugins.services.PluginArchive.build", "plugins.services.ManifestReader.read"])
    def test_refuses_other_content_than_the_review_showed(self, member_user, source, digest):
        reviewed = review(member_user, source)
        with patch(digest) as changed:
            changed.return_value.digest = "0" * 96
            assert refused_code(install_review(member_user, reviewed)) == Code.REVIEW_EXPIRED
        assert_nothing_stored()

    def test_refuses_the_second_of_two_reviews_of_one_name(self, member_user, source):
        first, second = review(member_user, source), review(member_user, source)
        assert install_review(member_user, first)["status"] == FetchStatus.INSTALLED
        assert refused_code(install_review(member_user, second)) == Code.NAME_TAKEN
        assert Plugin.objects.count() == 1

    def test_refuses_the_second_of_two_reviews_at_the_limit(self, member_user, source, git_server, limits):
        limits(MAX_PER_PERSON=2)
        install(member_user, plugin_json(name="held"))
        git_server.repository("other").commit(plugin_json(name="other"))
        first = review(member_user, source)
        second = review(member_user, GitSource.parse(git_server.url("other")))
        assert install_review(member_user, first)["status"] == FetchStatus.INSTALLED
        assert refused_code(install_review(member_user, second)) == Code.LIMIT_REACHED
        assert len(stored_archives()) == 1


class TestForEveryone:
    def refusal(self, state: dict) -> str:
        assert state["status"] == FetchStatus.REFUSED
        return str(Reason.from_dict(state["reason"]))

    def test_installs_for_whom_the_review_was_for(self, admin_user, source):
        for scope in PluginScope:
            assert install_review(admin_user, review(admin_user, source, scope))["status"] == FetchStatus.INSTALLED
        shared, personal = Plugin.objects.order_by("scope")
        assert (shared.scope, shared.user, shared.installer) == (PluginScope.GLOBAL, None, admin_user)
        assert (personal.scope, personal.user) == (PluginScope.USER, admin_user)

    def test_a_member_installs_for_themselves(self, member_user, source):
        install_review(member_user, review(member_user, source, PluginScope.GLOBAL))
        assert Plugin.objects.get().user == member_user

    def test_an_admin_who_became_a_member_installs_for_themselves(self, admin_user, source):
        reviewed = review(admin_user, source, PluginScope.GLOBAL)
        type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)
        assert install_review(admin_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().user == admin_user

    def test_an_admin_demoted_while_the_install_waits_for_its_lock_installs_for_themselves(self, admin_user, source):
        reviewed = review(admin_user, source, PluginScope.GLOBAL)
        demoted = []

        def demote_before_the_lock(execute, sql, params, many, context):
            if not demoted and 'FROM "accounts_user"' in sql and "ORDER BY" in sql:
                demoted.append(sql)
                type(admin_user).objects.filter(pk=admin_user.pk).update(role=Role.MEMBER)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(demote_before_the_lock):
            state = install_review(admin_user, reviewed)
        assert demoted
        assert state["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().user == admin_user

    @pytest.mark.parametrize("scope", PluginScope)
    def test_refuses_a_deactivated_account(self, admin_user, source, scope):
        reviewed = review(admin_user, source, scope)
        type(admin_user).objects.filter(pk=admin_user.pk).update(is_active=False)
        assert refused_code(install_review(admin_user, reviewed)) == Code.ACCOUNT_INACTIVE
        assert_nothing_stored()

    def test_refuses_a_name_any_admin_took(self, admin_user, second_admin, member_user, source):
        taken = "A global plugin named hookify is already installed."
        install(member_user)
        first, second = (review(admin, source, PluginScope.GLOBAL) for admin in (admin_user, second_admin))
        assert install_review(admin_user, first)["status"] == FetchStatus.INSTALLED
        assert self.refusal(install_review(second_admin, second)) == taken
        assert self.refusal(review(second_admin, source, PluginScope.GLOBAL)) == taken
        assert PluginVersion.objects.count() == 2
        assert review(second_admin, source)["status"] == FetchStatus.REVIEWED

    def test_refuses_at_the_admins_limit_before_fetching(self, admin_user, second_admin, source, git_server, limits):
        limits(MAX_PER_PERSON=2)
        install_for_everyone(admin_user, plugin_json(name="a"))
        install_for_everyone(admin_user, plugin_json(name="b"))
        with pytest.raises(PluginRefusedError) as refused:
            PluginService(second_admin).start_review(source, PluginScope.GLOBAL)
        assert str(refused.value.reason) == ("The instance has 2 global plugins, the most allowed. Remove one first.")
        assert git_server.requests == []
        assert review(second_admin, source)["status"] == FetchStatus.REVIEWED

    def test_refuses_the_second_of_two_reviews_at_the_admins_limit(self, admin_user, source, git_server, limits):
        limits(MAX_PER_PERSON=2)
        install_for_everyone(admin_user, plugin_json(name="held"))
        git_server.repository("other").commit(plugin_json(name="other"))
        first = review(admin_user, source, PluginScope.GLOBAL)
        second = review(admin_user, GitSource.parse(git_server.url("other")), PluginScope.GLOBAL)
        assert install_review(admin_user, first)["status"] == FetchStatus.INSTALLED
        assert refused_code(install_review(admin_user, second)) == Code.GLOBAL_LIMIT_REACHED
        assert Plugin.objects.count() == 2

    def test_a_token_from_before_scopes_is_personal(self, admin_user, source):
        reviewed = ReviewToken.read(admin_user.pk, review(admin_user, source)["token"]).as_dict()
        del reviewed["scope"]
        assert ReviewedVersion.from_dict(reviewed).scope == PluginScope.USER


@pytest.mark.parametrize("task", [review_plugin_task, install_plugin_task])
def test_a_fetch_that_expired_in_the_queue_is_left(member_user, git_server, caplog, task):
    task.func(member_user.pk, "gone")
    assert [record.levelno for record in caplog.records if record.name == "daiv.plugins"] == [logging.WARNING]
    assert Fetch(member_user.pk, "gone").read() is None
    assert git_server.requests == []


class TestReviewToken:
    @pytest.fixture
    def token(self, member_user, source):
        return review(member_user, source)["token"]

    def assert_expired(self, user, token):
        with pytest.raises(PluginRefusedError) as refused:
            PluginService(user).start_install(token)
        assert str(refused.value.reason) == "This review expired. Fetch the plugin again."
        assert_nothing_stored()

    def test_is_refused_after_its_time(self, member_user, token):
        later = (timezone.now() + timedelta(seconds=3601)).timestamp()
        with patch("django.core.signing.time.time", return_value=later):
            self.assert_expired(member_user, token)

    def test_is_refused_when_altered(self, member_user, token):
        self.assert_expired(member_user, f"x{token}")
        self.assert_expired(member_user, "")

    def test_is_refused_from_another_person(self, admin_user, token):
        self.assert_expired(admin_user, token)


def test_removing_deletes_the_records_and_frees_the_name(member_user, source):
    install_review(member_user, review(member_user, source))
    PluginService(member_user).remove(Plugin.objects.get())
    assert not Plugin.objects.exists()
    assert not PluginVersion.objects.exists()
    assert install_review(member_user, review(member_user, source))["status"] == FetchStatus.INSTALLED


class TestStoredArchive:
    """An archive goes with the last version that holds it."""

    @pytest.fixture(autouse=True)
    def _installed(self, member_user, admin_user):
        digest = {install(user).active_version.archive_digest for user in (member_user, admin_user)}
        default_storage.save(PluginArchive.key(*digest), ContentFile(b"tar"))

    def test_goes_with_the_last_plugin_or_account(self, member_user, admin_user, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            PluginService(member_user).remove(Plugin.objects.get(user=member_user))
        assert stored_archives() == [PluginVersion.objects.get().archive_digest]

        with django_capture_on_commit_callbacks(execute=True):
            admin_user.delete()
        assert stored_archives() == []

    def test_a_failed_deletion_is_logged_and_the_plugin_is_still_removed(
        self, member_user, admin_user, caplog, django_capture_on_commit_callbacks
    ):
        with (
            patch("core.archives.default_storage.delete", side_effect=OSError("read-only")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            Plugin.objects.all().delete()
        assert not Plugin.objects.exists()
        assert "Could not delete the plugin archive" in caplog.text


def test_no_log_holds_a_url_credential(member_client, caplog):
    caplog.set_level(logging.DEBUG)
    response = member_client.post("/dashboard/plugins/install/", {"url": "https://someone:hunter2@example.com/p.git"})
    assert response.json() == {"refusal": "Remove the user name and password."}
    assert "someone" not in caplog.text
    assert "hunter2" not in caplog.text


class TestSkillModel:
    CHOICE = ModelChoice("p:m", "high")

    @staticmethod
    def _stored(plugin) -> dict[str, ModelChoice]:
        return {row.name: row.choice for row in plugin.skill_models.all()}

    def test_an_owner_and_an_admin_set_and_clear_it(self, member_user, admin_user):
        plugin = install(member_user)
        for user in (member_user, admin_user):
            PluginService(user).set_skill_model(plugin, "s1", self.CHOICE)
            assert self._stored(plugin) == {"s1": self.CHOICE}
            PluginService(user).set_skill_model(plugin, "s1", ModelChoice(thinking_level="low"))
            assert self._stored(plugin) == {"s1": ModelChoice(thinking_level="low")}

            PluginService(user).set_skill_model(plugin, "s1", ModelChoice())
            assert self._stored(plugin) == {}

    def test_nobody_else_may(self, member_user, admin_user):
        shared, theirs = install_for_everyone(admin_user), install(admin_user)

        for plugin in (shared, theirs):
            with pytest.raises(PermissionDenied):
                PluginService(member_user).set_skill_model(plugin, "s1", self.CHOICE)
            assert self._stored(plugin) == {}

    def test_goes_with_its_plugin(self, member_user):
        plugin = install(member_user)
        PluginService(member_user).set_skill_model(plugin, "s1", self.CHOICE)
        stale = Plugin.objects.get(pk=plugin.pk)
        plugin.delete()

        assert not PluginSkillModel.objects.exists()
        with pytest.raises(Plugin.DoesNotExist):
            PluginService(member_user).set_skill_model(stale, "s1", self.CHOICE)
        assert not PluginSkillModel.objects.exists()
