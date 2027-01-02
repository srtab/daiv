"""People taken out of the merge history, and how the sync recognizes them afterwards."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

import pytest
from gitlab.exceptions import GitlabGetError

from codebase.base import AUTHOR_MAX_LENGTH, Deadline, GitPlatform, HistoryAccount
from codebase.clients import RepoClient
from codebase.conf import settings as codebase_settings
from codebase.merge_history import MergeHistoryTurn
from codebase.models import HistoryMergeRequest, MergeHistorySync, MergeRequestAuthorship, PlatformAccount
from codebase.removed_people import AddressCodes, PersonLookup, PersonNotRemovableError, PersonRemoval
from tests.unit_tests.codebase.history import (
    BOT_ACCOUNT,
    DOWN,
    START,
    FakePlatform,
    Project,
    account,
    author,
    authorship,
    commit,
    commits_by,
    held_texts,
    item,
    mail,
    merge_request,
    report_parts,
)

pytestmark = pytest.mark.django_db

ZOE = HistoryAccount(uid="7", username="zoe-k", name="Zoe Kite")
HERS = ("zoe", "kite")
NOW = START + timedelta(weeks=20)
RECENT = NOW - timedelta(weeks=3)


@pytest.fixture(params=["gitlab", "github"])
def platform(request, monkeypatch) -> FakePlatform:
    platform = FakePlatform()
    platform.git_platform = GitPlatform(request.param)
    monkeypatch.setattr(codebase_settings, "CLIENT", platform.git_platform)
    monkeypatch.setattr(RepoClient, "create_no_wait_instance", lambda: platform)
    platform.accounts["7"] = ZOE
    return platform


def _turn(platform: FakePlatform) -> None:
    MergeHistorySync.objects.update(due_at=timezone.now())
    MergeHistoryTurn(Deadline(30, clock=lambda: platform.now)).run()


def _fetch_everything(platform: FakePlatform) -> None:
    HistoryMergeRequest.objects.update(authorship_sha="")
    MergeHistorySync.objects.update(updated_through=None, backfilled_at=None, resume="")
    _turn(platform)


def _commit(platform: FakePlatform, sha: str, name: str, email: str, by: HistoryAccount | None = None, **fields):
    """A commit, with the account only GitHub links it to."""
    linked = by if platform.git_platform == GitPlatform.GITHUB else None
    return commit(sha, name, email, account=linked, **fields)


def _serve(platform: FakePlatform, items: list, path: str = "g/a", pk: int = 5) -> Project:
    project = Project(pk, path, items)
    platform.projects.append(project)
    platform.opened.append((path, START))
    return project


def _remove(identifier: str) -> PersonRemoval:
    removal = PersonRemoval(PersonLookup(identifier).find())
    removal.run()
    return removal


def _report() -> dict:
    return report_parts(NOW)


def _assert_gone(*words: str) -> None:
    held = held_texts()
    assert [word for word in words if word in held] == []


@pytest.fixture
def two_repositories(platform) -> FakePlatform:
    for pk, path in ((5, "g/a"), (6, "g/b")):
        _serve(platform, [item(1, author=ZOE), item(2, author=BOT_ACCOUNT, assignee=ZOE)], path, pk)
        platform.commits[path, 1] = authorship(_commit(platform, "c1", "Zoe Kite", mail("zoe"), ZOE))
        platform.commits[path, 2] = authorship(
            _commit(platform, "c2", "Zoe Kite", mail("zoe")), _commit(platform, "c3", "zoe-k", mail("kite.home"), ZOE)
        )
    _turn(platform)
    return platform


class TestRemoval:
    def test_by_username_erases_every_name_and_address_in_every_repository(self, two_repositories):
        assert all(word in held_texts() for word in HERS)

        removal = _remove("ZOE-K")

        assert removal.addresses == [mail("kite.home"), mail("zoe")]
        assert (removal.merge_requests, removal.commits) == (4, 6)
        _assert_gone(*HERS)
        [row] = PlatformAccount.objects.exclude(is_bot_user=True)
        assert (row.uid, row.removed_at is not None, len(row.address_codes)) == ("7", True, 2)
        assert set(HistoryMergeRequest.objects.filter(iid=1).values_list("author", flat=True)) == {row.pk}
        assert list(MergeRequestAuthorship.objects.order_by("pk").values_list("commits", flat=True)) == [1, 2, 1, 2]

    def test_by_the_address_of_an_author_without_an_account(self, platform):
        _serve(platform, [item(1, author=BOT_ACCOUNT)])
        platform.commits["g/a", 1] = authorship(
            commit("c1", "Zoe Kite", mail("zoe")), commit("c2", "Z.", mail("zoe")), commit("c3", "Bo", mail("bo"))
        )
        _turn(platform)

        _remove(mail("ZOE"))

        _assert_gone(*HERS, "z.")
        [row] = PlatformAccount.objects.filter(removed_at__isnull=False)
        assert row.uid == f"email:{AddressCodes.of(mail('zoe'))}"
        assert sorted(MergeRequestAuthorship.objects.values_list("name", "commits")) == [("", 2), ("Bo", 1)]

        _fetch_everything(platform)
        _assert_gone(*HERS, "z.")
        assert sorted(MergeRequestAuthorship.objects.values_list("name", "commits")) == [("", 2), ("Bo", 1)]

    def test_by_the_public_address_of_an_account(self, platform):
        platform.accounts["7"] = ZOE.model_copy(update={"email": mail("zoe")})
        _serve(platform, [item(1, author=ZOE)])
        _turn(platform)

        _remove(mail("zoe"))

        _assert_gone(*HERS)
        assert PlatformAccount.objects.get(uid="7").address_codes == [AddressCodes.of(mail("zoe"))]

    def test_an_account_the_platform_deleted(self, two_repositories):
        two_repositories.accounts["7"] = None

        _remove("zoe-k")
        _fetch_everything(two_repositories)

        _assert_gone(*HERS)
        assert HistoryMergeRequest.objects.filter(author__uid="7").count() == 2

    def test_an_address_someone_else_commits_under_stays_without_a_code(self, platform):
        bo = account("8", "bo", name="Bo", provider=platform.git_platform.value)
        zoe = account("7", "zoe-k", name="Zoe Kite", provider=platform.git_platform.value)
        sync = MergeHistorySync.objects.track("g/a")
        commits_by(merge_request(sync, 1, zoe), [(zoe, "Zoe Kite", mail("team"), 1, 0), (bo, "Bo", mail("team"), 2, 0)])

        removal = _remove("zoe-k")

        assert (removal.addresses, removal.shared_addresses) == ([], [mail("team")])
        assert set(MergeRequestAuthorship.objects.values_list("name", "email")) == {
            ("", f"removed:{zoe.pk}"),
            ("Bo", mail("team")),
        }
        assert PlatformAccount.objects.get(pk=zoe.pk).address_codes == []

    def test_authors_who_only_share_the_name_are_named_and_stay(self, platform):
        provider = platform.git_platform.value
        zoe = account("7", "zoe-k", name="Zoe Kite", provider=provider)
        account("8", "zoe-2", name="Zoe Kite", provider=provider)
        other = account("email:x", name="Zoe Kite", email=mail("x"), provider=provider)
        row = merge_request(MergeHistorySync.objects.track("g/a"), 1, zoe)
        commits_by(row, [(other, "Zoe Kite", mail("x"), 1, 0)])

        removal = _remove("zoe-k")

        assert removal.same_name == [("Zoe Kite", mail("x"))]
        assert MergeRequestAuthorship.objects.get().email == mail("x")


class TestLookup:
    @pytest.fixture(autouse=True)
    def people(self):
        self.bot = account("1", "daiv-bot", email=mail("bot"), is_bot_user=True)
        self.ada = account("7", "ada", email=mail("team"))
        self.bo = account("8", "bo", email=mail("team"))

    @pytest.mark.parametrize("identifier", ["nobody", mail("nobody"), "id:99", " "])
    def test_nobody(self, identifier):
        with pytest.raises(PersonNotRemovableError, match="Nobody"):
            PersonLookup(identifier).find()

    def test_several_are_told_apart_by_user_id(self):
        with pytest.raises(PersonNotRemovableError) as info:
            PersonLookup(mail("team")).find()

        assert "id:7" in str(info.value)
        assert "id:8" in str(info.value)
        assert PersonLookup("id:8").find() == self.bo
        assert PersonLookup("7").find() == self.ada

    @pytest.mark.parametrize("identifier", ["daiv-bot", mail("bot"), "id:1", mail("old-bot")])
    def test_the_bot_user_is_refused(self, identifier):
        row = merge_request(MergeHistorySync.objects.track("g/a"), 1, self.bot)
        MergeRequestAuthorship.objects.create(
            merge_request=row, name="daiv-bot", email=mail("old-bot"), is_daiv=True, commits=1
        )

        with pytest.raises(PersonNotRemovableError, match="bot user"):
            PersonLookup(identifier).find()

    def test_an_account_on_the_other_platform_is_nobody(self):
        account("9", "cleo", provider="github")

        with pytest.raises(PersonNotRemovableError, match="Nobody"):
            PersonLookup("cleo").find()

    def test_someone_removed_already(self):
        author("Zoe", mail("zoe"))
        _remove(mail("zoe"))

        with pytest.raises(PersonNotRemovableError, match="already"):
            PersonLookup(mail("zoe")).find()


class TestStaysRemoved:
    @pytest.fixture(autouse=True)
    def removed(self, two_repositories):
        self.platform = two_repositories
        self.project = two_repositories.project("g/a")
        _remove("zoe-k")

    def _fetch(self, *commits, iid: int = 3, **fields) -> dict[str, int]:
        self.project.items.append(item(iid, **({"author": BOT_ACCOUNT, "updated_at": START + timedelta(iid)} | fields)))
        self.platform.commits["g/a", iid] = authorship(*commits)
        _turn(self.platform)
        rows = MergeRequestAuthorship.objects.filter(merge_request__iid=iid)
        return {row.name or row.account.uid: row.commits for row in rows.select_related("account")}

    @property
    def _codes(self) -> list[str]:
        return PlatformAccount.objects.get(uid="7").address_codes

    def test_a_new_merge_request_and_a_full_fetch(self):
        self._fetch(commit("c9", "Zoe Kite", mail("zoe")), author=ZOE, assignee=ZOE)
        _fetch_everything(self.platform)

        _assert_gone(*HERS)
        assert HistoryMergeRequest.objects.filter(author__uid="7").count() == 3

    def test_a_commit_under_a_removed_address_and_any_name(self):
        assert self._fetch(commit("c9", "zk", mail("zoe"))) == {"7": 1}

    def test_a_new_address_under_their_name_gets_a_code(self):
        assert self._fetch(commit("c9", "Zoe Kite", mail("zoe.new"))) == {"7": 1}

        _assert_gone(*HERS)
        assert AddressCodes.of(mail("zoe.new")) in self._codes
        assert self._fetch(commit("c10", "someone", mail("zoe.new")), iid=4) == {"7": 1}

    def test_a_new_address_tells_another_author_of_the_merge_request(self):
        found = self._fetch(commit("c9", "zk", mail("zoe.new")), commit("c10", "Zoe Kite", mail("zoe.new")))

        assert found == {"7": 2}
        _assert_gone(*HERS)

    def test_a_new_address_is_erased_from_what_was_held_under_it(self):
        self._fetch(commit("c9", "zk", mail("zoe.new")))
        assert mail("zoe.new") in held_texts()

        self._fetch(commit("c10", "Zoe Kite", mail("zoe.new")), iid=4)

        _assert_gone(*HERS, "zk")
        assert MergeRequestAuthorship.objects.filter(account__uid="7", merge_request__iid=3).exists()

    def test_a_name_they_took_later_is_erased_from_what_was_held(self):
        self._fetch(commit("c9", "Zoe Wren", mail("wren")))
        self.platform.accounts["7"] = ZOE.model_copy(update={"name": "Zoe Wren"})

        _turn(self.platform)

        _assert_gone(*HERS, "wren")
        assert AddressCodes.of(mail("wren")) in self._codes

    def test_a_failed_erasure_is_tried_again_for_the_next_repository(self, monkeypatch):
        self._fetch(commit("c9", "Zoe Wren", mail("wren")))
        self.platform.accounts["7"] = ZOE.model_copy(update={"name": "Zoe Wren"})
        run = PersonRemoval.run

        def fail_once(removal) -> None:
            monkeypatch.setattr(PersonRemoval, "run", run)
            raise ValueError

        monkeypatch.setattr(PersonRemoval, "run", fail_once)

        _turn(self.platform)

        _assert_gone(*HERS, "wren")

    def test_a_name_two_removed_people_have_is_neithers(self):
        twin = HistoryAccount(uid="9", username="zoe-2", name="Zoe Kite")
        self.platform.accounts["9"] = twin
        self._fetch(author=twin)
        _remove("zoe-2")
        assert self._fetch(commit("c9", "Zoe Kite", mail("third")), iid=4) == {"Zoe Kite": 1}

        _turn(self.platform)

        assert MergeRequestAuthorship.objects.get(merge_request__iid=4).email == mail("third")

    def test_a_shared_new_address_gets_no_code(self):
        found = self._fetch(
            commit("c8", "Bo", mail("team")), commit("c9", "Zoe Kite", mail("team")), author=BOT_ACCOUNT
        )
        assert found == {"7": 2}

        account("8", "bo", name="Bo", provider=self.platform.git_platform.value)
        found = self._fetch(commit("c8", "Bo", mail("pair")), commit("c9", "Zoe Kite", mail("pair")), iid=4)
        assert found == {"Bo": 1, "7": 1}
        assert AddressCodes.of(mail("pair")) not in self._codes

    def test_two_removed_people_and_two_addresses_in_one_merge_request(self):
        self._fetch(commit("c8", "Cy", mail("cy")))
        _remove(mail("cy"))

        found = self._fetch(
            commit("c1", "Zoe Kite", mail("zoe")),
            commit("c2", "zoe-k", mail("kite.home"), is_merge=True),
            commit("c3", "Cy", mail("cy")),
            iid=4,
        )

        assert found == {"7": 2, f"email:{AddressCodes.of(mail('cy'))}": 1}
        assert MergeRequestAuthorship.objects.get(merge_request__iid=4, account__uid="7").merge_commits == 1

    def test_an_account_with_a_removed_address_is_removed_too(self):
        self._fetch(commit("c8", "Cy", mail("cy")))
        _remove(mail("cy"))
        cy = HistoryAccount(uid="9", username="cy-9", name="Cy Nine")
        self.platform.accounts["9"] = cy.model_copy(update={"email": mail("cy")})

        self._fetch(_commit(self.platform, "c9", "Cy", mail("cy"), cy), iid=4, author=cy)

        _assert_gone("cy")
        [row] = PlatformAccount.objects.exclude(uid__in=["1", "7"])
        assert (row.uid, row.removed_at is not None) == ("9", True)

    @pytest.mark.parametrize(
        ("answer", "level"),
        [(DOWN, logging.WARNING), (GitlabGetError("forbidden", response_code=403), logging.ERROR)],
        ids=["502", "403"],
    )
    def test_an_unreadable_account_holds_up_the_repository(self, caplog, answer, level):
        self.platform.accounts["7"] = answer

        with caplog.at_level(logging.DEBUG, logger="daiv.tasks"):
            assert self._fetch(commit("c9", "Zoe Kite", mail("zoe.new"))) == {}

        assert not HistoryMergeRequest.objects.filter(iid=3).exists()
        waits = MergeHistorySync.objects.get(repo_id="g/a").due_at - timezone.now()
        assert timedelta(minutes=9) < waits < timedelta(minutes=11)
        assert {record.levelno for record in caplog.records if "removed person" in record.message} == {level}
        self.platform.accounts["7"] = ZOE
        _turn(self.platform)
        assert HistoryMergeRequest.objects.filter(iid=3).exists()
        _assert_gone(*HERS)

    def test_a_changed_key_stops_the_fetch_and_names_nobody(self, monkeypatch, caplog):
        calls = len(self.platform.calls)
        monkeypatch.setattr("core.encryption._secret_material", lambda: b"another secret")

        with caplog.at_level(logging.DEBUG, logger="daiv.tasks"):
            _turn(self.platform)

        assert len(self.platform.calls) == calls
        [record] = caplog.records
        assert record.levelno == logging.ERROR
        assert "remove_person --accept-new-key" in record.getMessage()

        assert AddressCodes.drop_outdated() == 2
        self._fetch(commit("c9", "Zoe Kite", mail("zoe")), author=ZOE)
        _assert_gone(*HERS)
        assert self._codes == [AddressCodes.of(mail("zoe"))]

    def test_after_a_changed_key_a_removed_person_is_removed_again_by_address(self, monkeypatch):
        monkeypatch.setattr("core.encryption._secret_material", lambda: b"another secret")
        AddressCodes.drop_outdated()
        self._fetch(commit("c9", "zk", mail("zoe")))
        assert mail("zoe") in held_texts()

        _remove(mail("zoe"))

        _assert_gone(*HERS, "zk")
        _fetch_everything(self.platform)
        _assert_gone(*HERS, "zk")

    def test_a_code_a_failed_save_rolled_back_recognizes_nobody(self, monkeypatch):
        bulk_create = MergeRequestAuthorship.objects.bulk_create

        def fail_once(*args, **kwargs):
            monkeypatch.setattr("codebase.merge_history.MergeRequestAuthorship.objects.bulk_create", bulk_create)
            raise ValueError

        monkeypatch.setattr("codebase.merge_history.MergeRequestAuthorship.objects.bulk_create", fail_once)
        self.project.items.append(item(3, author=BOT_ACCOUNT, updated_at=START + timedelta(3)))
        self.platform.commits["g/a", 3] = authorship(commit("c9", "Zoe Kite", mail("zoe.new")))

        assert self._fetch(commit("c10", "zk", mail("zoe.new")), iid=4) == {"zk": 1}
        assert AddressCodes.of(mail("zoe.new")) not in self._codes

        _turn(self.platform)

        assert AddressCodes.of(mail("zoe.new")) in self._codes
        _assert_gone(*HERS, "zk")

    def test_a_failed_save_logs_nothing_of_theirs(self, caplog, monkeypatch):
        quoted = ZOE.name

        def fail(*_args, **_kwargs):
            raise ValueError(quoted)

        monkeypatch.setattr("codebase.merge_history.MergeRequestAuthorship.objects.bulk_create", fail)
        with caplog.at_level(logging.DEBUG, logger="daiv.tasks"):
            self._fetch(commit("c9", "Zoe Kite", mail("zoe")))

        assert "failed to read the commits" in caplog.text
        assert "ValueError" in caplog.text
        assert not any(word in caplog.text.lower() for word in HERS)
        assert all(record.exc_info is None for record in caplog.records)


class TestSameFigures:
    """Every part of the report before a removal, after it, and after a full fetch."""

    @pytest.fixture(autouse=True)
    def merged(self, platform):
        self.platform = platform
        self.provider = platform.git_platform.value
        platform.accounts |= {"8": HistoryAccount(uid="8", username="bo", name="Bo")}
        bo = platform.accounts["8"]
        _serve(
            platform,
            [
                item(1, author=ZOE, updated_at=RECENT),
                item(2, author=BOT_ACCOUNT, assignee=ZOE, updated_at=RECENT),
                item(3, author=BOT_ACCOUNT, assignee=bo, updated_at=RECENT),
                item(4, author=bo, updated_at=RECENT),
                item(5, author=BOT_ACCOUNT, assignee=bo, updated_at=RECENT),
            ],
        )
        daivs = commit("d1", "daiv-bot", mail("daiv"))
        platform.commits = {
            ("g/a", 1): authorship(_commit(platform, "c1", "Zoe Kite", mail("zoe"), ZOE)),
            ("g/a", 2): authorship(daivs, _commit(platform, "c2", "Zoe Kite", mail("zoe"), ZOE)),
            ("g/a", 3): authorship(daivs, commit("c3", "Zoe Kite", mail("namesake"))),
            ("g/a", 4): authorship(daivs, _commit(platform, "c4", "Bo", mail("bo"), bo)),
            ("g/a", 5): authorship(daivs, _commit(platform, "c5", "Zoe Kite", mail("z2"), ZOE, is_merge=True)),
        }
        _turn(platform)

    def _assert_same(self, identifier: str) -> None:
        before = _report()
        assert before["outcomes"].merged == 3
        _remove(identifier)
        assert _report() == before
        _fetch_everything(self.platform)
        assert _report() == before

    def test_a_person_who_added_commits(self):
        assert _report()["outcomes"].after_commits == 2

        self._assert_same("zoe-k")

    def test_an_account_an_administrator_left_out(self, admin_user):
        PlatformAccount.objects.get(uid="7").correct(automated=True, by=admin_user)
        assert _report()["outcomes"].after_commits == 0

        self._assert_same("zoe-k")

    def test_an_author_without_an_account(self):
        PlatformAccount.objects.filter(uid="7").update(name="Zed")
        self.platform.accounts["7"] = ZOE.model_copy(update={"name": "Zed"})
        self.platform.commits["g/a", 5] = authorship(commit("c9", "Nia", mail("nia")))
        _fetch_everything(self.platform)

        self._assert_same(mail("nia"))

    @pytest.mark.parametrize("left_out", ["7", "9"])
    def test_an_account_that_shares_its_name(self, left_out, admin_user):
        account("9", "zoe-2", name="Zoe Kite", provider=self.provider)
        shared = self.platform.projects[0].items
        shared.append(item(6, author=HistoryAccount(uid="9", username="zoe-2", name="Zoe Kite"), updated_at=RECENT))
        self.platform.accounts["9"] = HistoryAccount(uid="9", username="zoe-2", name="Zoe Kite")
        _fetch_everything(self.platform)
        PlatformAccount.objects.get(uid=left_out).correct(automated=True, by=admin_user)

        self._assert_same("zoe-k")

    @pytest.mark.parametrize("is_removed", [False, True])
    def test_later_commits_under_the_address_of_a_removed_tool_count_as_without_it(self, is_removed, admin_user):
        bo = self.platform.accounts["8"]
        self.platform.accounts["7"] = ZOE.model_copy(update={"email": mail("bo")})
        PlatformAccount.objects.filter(uid="7").update(email=mail("bo"))
        commits_by(
            HistoryMergeRequest.objects.get(iid=3), [(PlatformAccount.objects.get(uid="8"), "Bo", mail("bo"), 1, 0)]
        )
        PlatformAccount.objects.get(uid="7").correct(automated=True, by=admin_user)
        if is_removed:
            assert _remove("zoe-k").shared_addresses == [mail("bo")]
        daivs = commit("d1", "daiv-bot", mail("daiv"))
        self.platform.projects[0].items.append(item(6, author=BOT_ACCOUNT, updated_at=RECENT + timedelta(hours=1)))
        self.platform.commits["g/a", 6] = authorship(daivs, commit("c6", "Bo", mail("bo"), account=bo))

        _turn(self.platform)

        assert _report()["outcomes"].after_commits == 0

    @pytest.mark.parametrize("is_removed", [False, True])
    def test_commits_added_after_the_removal_count_as_without_it(self, is_removed, admin_user):
        namesake = account("9", "zoe-2", name="Zoe Kite", provider=self.provider)
        merge_request(MergeHistorySync.objects.get(), 7, namesake)
        namesake.correct(automated=True, by=admin_user)
        before = _report()["outcomes"].after_commits
        if is_removed:
            _remove("zoe-k")
        self.platform.accounts["9"] = HistoryAccount(uid="9", username="zoe-2", name="Zoe Kite")
        daivs = commit("d1", "daiv-bot", mail("daiv"))
        self.platform.commits["g/a", 2] = authorship(daivs, _commit(self.platform, "c6", "zoe-k", mail("zoe"), ZOE))
        items = self.platform.projects[0].items
        items[1] = items[1].model_copy(update={"head_sha": "pushed", "updated_at": RECENT + timedelta(hours=1)})

        _turn(self.platform)

        assert _report()["outcomes"].after_commits == before + 1

    def test_a_correction_after_the_removal_decides_again(self, admin_user):
        namesake = account("9", "zoe-2", name="Zoe Kite", provider=self.provider)
        merge_request(MergeHistorySync.objects.get(), 7, namesake)
        PlatformAccount.objects.get(uid="7").correct(automated=True, by=admin_user)
        _remove("zoe-k")
        assert _report()["outcomes"].after_commits == 0
        assert MergeRequestAuthorship.objects.filter(counts_as_person=False, email=mail("namesake")).exists()

        PlatformAccount.objects.get(uid="9").correct(automated=True, by=admin_user)
        PlatformAccount.objects.get(uid="9").correct(automated=False, by=admin_user)

        assert MergeRequestAuthorship.objects.get(email=mail("namesake")).counts_as_person is None


def test_a_code_is_the_same_for_an_address_in_any_case_and_as_long_as_held():
    long = "a" * AUTHOR_MAX_LENGTH + "@example.com"

    assert AddressCodes.of(f" {mail('ZOE')} ") == AddressCodes.of(mail("zoe"))
    assert AddressCodes.of(long) == AddressCodes.of(long[:AUTHOR_MAX_LENGTH])
