from __future__ import annotations

import errno
import logging

from django.core.files.storage import default_storage
from django.urls import reverse

import pytest
from gitlab.exceptions import GitlabGetError
from plugins.models import Plugin
from plugins.platform import PlatformAccess, RecordedRepository
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import FetchStatus, PluginService, ReviewToken
from plugins.sources import GitSource, _Git

from codebase.clients.addresses import PlatformAddresses
from codebase.exceptions import CloneCredentialUnavailableError
from codebase.models import RepositoryAccess
from core.ssrf import PublicResolver
from tests.unit_tests.plugins.fake_platform import TOKEN
from tests.unit_tests.plugins.git_server import PLATFORM_HOST
from tests.unit_tests.plugins.helpers import plugin_json, skill

pytestmark = pytest.mark.django_db

SLUG = "group/repo"
FILES = plugin_json() | {"skills/a/SKILL.md": skill()}


@pytest.fixture
def private(git_platform, member_user):
    """A private repository in the catalog, holding a plugin, that the member can read."""
    repository = git_platform.private_repository(SLUG)
    repository.commit(FILES)
    git_platform.grant(member_user, SLUG)
    return repository


def review(user, url: str) -> dict:
    return PluginService(user).start_review(GitSource.parse(url, platform=PlatformAddresses.connected())).read()


def install(user, reviewed: dict) -> dict:
    return PluginService(user).start_install(reviewed["token"]).read()


def refusal(state: dict) -> str:
    assert state["status"] == FetchStatus.REFUSED
    return str(Reason.from_dict(state["reason"]))


def authorizations(server) -> set[str | None]:
    return {headers.get("Authorization") for _, headers in server.requests}


NOT_FOUND = "Not found. Check the URL, or ask for access to the repository."


class TestWithAccess:
    def test_a_member_installs_with_a_token_for_that_repository_only(self, member_user, git_platform, private):
        reviewed = review(member_user, git_platform.url(SLUG))
        assert reviewed["repository"]["path"] == SLUG
        assert install(member_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert git_platform.mints == [(SLUG, True), (SLUG, True)]
        assert Plugin.objects.get().repository == RecordedRepository(git_platform.platform.value, "700", SLUG)

    def test_an_admin_needs_the_catalog_and_no_access_of_their_own(self, admin_user, git_platform, private):
        assert review(admin_user, git_platform.url(SLUG))["status"] == FetchStatus.REVIEWED
        git_platform.private_repository("group/outside", catalogued=False)
        assert refusal(review(admin_user, git_platform.url("group/outside"))) == NOT_FOUND
        assert git_platform.mints == [(SLUG, True)]

    @pytest.mark.parametrize(
        "url",
        [
            f"ssh://git@{PLATFORM_HOST}:2222/{SLUG}.git",
            f"git@{PLATFORM_HOST}:{SLUG}.git",
            f"someone@{PLATFORM_HOST}:Group/Repo",
        ],
    )
    def test_an_ssh_url_is_fetched_over_https(self, member_user, private, url):
        reviewed = review(member_user, url)
        assert reviewed["status"] == FetchStatus.REVIEWED
        assert reviewed["source"]["url"].startswith("https://")

    def test_the_web_address_leads_to_the_clone_url(self, member_user, git_platform, private, git_server):
        git_platform.catalog("group/newer", web="https://code.example.com")
        reviewed = review(member_user, f"https://code.example.com/{SLUG}")
        assert reviewed["status"] == FetchStatus.REVIEWED
        assert all(headers["Host"].startswith(PLATFORM_HOST) for _, headers in git_server.requests)

    def test_the_platform_may_be_on_a_private_address(self, member_user, private, git_platform, monkeypatch):
        monkeypatch.setattr(PublicResolver, "resolve", lambda *args, **kwargs: pytest.fail("vetted"))
        assert review(member_user, git_platform.url(SLUG))["status"] == FetchStatus.REVIEWED

    def test_does_not_follow_a_redirect(self, member_user, private, git_server, git_platform):
        git_server.redirect_to = f"https://{PLATFORM_HOST}:{git_server.port}/elsewhere.git"
        assert refusal(review(member_user, git_platform.url(SLUG).removesuffix(".git"))) == NOT_FOUND
        assert not any("elsewhere" in path for path, _ in git_server.requests)

    def test_the_token_stays_in_gits_environment(
        self, member_client, member_user, private, git_server, caplog, monkeypatch, git_platform
    ):
        caplog.set_level(logging.DEBUG)
        commands = []
        run = _Git.run
        monkeypatch.setattr(_Git, "run", lambda git, *args, **kw: commands.append((args, kw)) or run(git, *args, **kw))
        reviewed = review(member_user, git_platform.url(SLUG))
        install(member_user, reviewed)
        plugin = Plugin.objects.get()
        [archive] = default_storage.listdir("plugins")[1]
        with default_storage.open(f"plugins/{archive}") as stored:
            content = stored.read()
        git_server.tokens[SLUG] = "revoked"
        assert "ask an admin" in refusal(review(member_user, git_platform.url(SLUG).replace("repo", "Repo")))
        [header] = authorizations(git_server)
        secrets = (TOKEN, header.removeprefix("Basic "))
        page = member_client.get(reverse("plugins:detail", args=[plugin.pk])).content.decode()
        for text in (caplog.text, repr(commands), repr(ReviewToken.read(member_user.pk, reviewed["token"])), page):
            assert not any(secret in text for secret in secrets)
        assert not any(secret.encode() in content for secret in secrets)


class TestRefusedAccess:
    @pytest.mark.parametrize(
        "error", [CloneCredentialUnavailableError("no scope"), RuntimeError("no token"), OSError()]
    )
    def test_a_failed_mint_tries_nothing_broader(self, member_user, git_platform, private, git_server, caplog, error):
        git_platform.mint_error = error
        text = f"DAIV couldn’t fetch with its access to {PLATFORM_HOST}:{git_server.port}; ask an admin."
        assert refusal(review(member_user, git_platform.url(SLUG))) == text
        assert git_platform.mints == [(SLUG, True)]
        assert git_server.requests == []
        assert [record.levelno for record in caplog.records if record.name == "daiv.plugins"] == [
            logging.ERROR,
            logging.WARNING,
        ]

    def test_a_failure_of_the_worker_is_not_the_platforms(self, member_user, git_platform, private, monkeypatch):
        def full_disk(**kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr("plugins.sources.tempfile.mkdtemp", full_disk)
        assert refusal(review(member_user, git_platform.url(SLUG))) == str(Reason(Code.INTERRUPTED))

    def test_a_token_the_platform_refuses_is_not_a_missing_repository(self, member_user, git_platform, private):
        git_platform.token = "expired"  # noqa: S105
        assert "ask an admin" in refusal(review(member_user, git_platform.url(SLUG)))

    def test_a_platform_that_does_not_answer_is_not_a_missing_repository(self, member_user, git_platform, private):
        git_platform.lookup_error = GitlabGetError("bad gateway", response_code=502)
        with pytest.raises(PluginRefusedError) as refused:
            PlatformAccess(member_user).repository(SLUG)
        assert refused.value.reason.code == Code.PLATFORM_ACCESS


class TestWithoutCredentials:
    @pytest.mark.parametrize("case", ["no access", "outside the catalog", "missing", "unlinked"])
    def test_what_the_installer_cannot_read_answers_like_what_is_missing(
        self, member_user, git_platform, git_server, caplog, case
    ):
        if case != "missing":
            git_platform.private_repository(SLUG, catalogued=case != "outside the catalog").commit(FILES)
        if case != "unlinked":
            git_platform.grant(member_user, "group/other")
        assert refusal(review(member_user, git_platform.url(SLUG))) == NOT_FOUND
        assert git_platform.mints == []
        assert authorizations(git_server) == {None}
        records = [record for record in caplog.records if record.name == "daiv.plugins"]
        assert {record.levelno for record in records} == {logging.WARNING}
        assert f"{PLATFORM_HOST}:{git_server.port}/{SLUG}" in records[-1].getMessage()

    def test_a_public_repository_outside_the_catalog_installs_with_nothing_recorded(
        self, member_user, git_platform, git_server
    ):
        git_server.repository(SLUG).commit(FILES)
        reviewed = review(member_user, git_platform.url(SLUG))
        assert reviewed["repository"] is None
        assert install(member_user, reviewed)["status"] == FetchStatus.INSTALLED
        assert Plugin.objects.get().repository is None
        assert authorizations(git_server) == {None}

    def test_a_renamed_repository_is_not_fetched_with_the_old_paths_access(self, member_user, git_platform, private):
        git_platform.private_repository("secret/new", catalogued=False)
        git_platform.renamed[SLUG] = "secret/new"
        assert PlatformAccess(member_user).repository(SLUG) is None

    def test_another_port_is_another_host(self, member_user, private, git_platform):
        url = f"https://{PLATFORM_HOST}:1/{SLUG}.git"
        assert refusal(review(member_user, url)) == NOT_FOUND
        assert git_platform.mints == []


class TestInstallAfterReview:
    def test_access_lost_since_the_review_expires_it(self, member_user, private, git_platform):
        reviewed = review(member_user, git_platform.url(SLUG))
        RepositoryAccess.objects.all().delete()
        assert install(member_user, reviewed)["reason"]["code"] == Code.REVIEW_EXPIRED
        assert not Plugin.objects.exists()

    def test_access_lost_to_a_repository_made_public_expires_it_too(
        self, member_user, private, git_server, git_platform
    ):
        reviewed = review(member_user, git_platform.url(SLUG))
        RepositoryAccess.objects.all().delete()
        git_server.tokens.clear()
        assert install(member_user, reviewed)["reason"]["code"] == Code.REVIEW_EXPIRED


class TestUrls:
    @pytest.mark.parametrize(
        "url",
        [f"ssh://git:pw@{PLATFORM_HOST}/{SLUG}.git", "https://git:pw@{host}/group/repo.git", "https://git@{host}/a/b"],
    )
    def test_credentials_for_the_platform_are_refused_with_what_daiv_uses(self, git_platform, git_server, url):
        host = f"{PLATFORM_HOST}:{git_server.port}"
        with pytest.raises(PluginRefusedError) as refused:
            GitSource.parse(url.replace("{host}", host), platform=PlatformAddresses.connected())
        assert str(refused.value.reason) == (f"Remove the user name and password. DAIV uses its own access to {host}.")

    @pytest.mark.parametrize("url", ["git@other.example.com:x/y.git", "ssh://git:pw@other.example.com/x/y.git"])
    def test_ssh_to_another_host_is_unsupported(self, git_platform, url):
        with pytest.raises(PluginRefusedError) as refused:
            GitSource.parse(url, platform=PlatformAddresses.connected())
        assert refused.value.reason.code == Code.UNSUPPORTED_SOURCE
