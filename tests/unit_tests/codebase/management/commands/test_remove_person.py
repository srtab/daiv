from __future__ import annotations

import io

from django.core.cache import cache
from django.core.management import CommandError, call_command

import pytest
from allauth.socialaccount.models import SocialAccount

from accounts.models import User
from codebase import tasks as codebase_tasks
from codebase.management.commands import remove_person
from codebase.models import MergeHistorySync, PlatformAccount
from tests.unit_tests.codebase.history import account, author, commits_by, held_texts, mail, merge_request

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def zoe() -> PlatformAccount:
    cache.delete(codebase_tasks.MERGE_HISTORY_TURN_KEY)
    account("1", "daiv-bot", is_bot_user=True)
    zoe = account("7", "zoe-k", name="Zoe Kite")
    account("8", "zoe-2", name="Zoe Kite")
    namesake = author("Zoe Kite", mail("namesake"))
    commits_by(
        merge_request(MergeHistorySync.objects.track("g/a"), 1, zoe),
        [(zoe, "zoe-k", mail("zoe"), 3, 1), (namesake, "Zoe Kite", mail("namesake"), 1, 0)],
    )
    yield zoe
    cache.delete(codebase_tasks.MERGE_HISTORY_TURN_KEY)


@pytest.fixture
def clock(monkeypatch):
    """Time that only moves when the command waits."""

    class Clock:
        def __init__(self) -> None:
            self.now = 0.0
            self.at: dict = {}

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds
            for moment in [moment for moment in self.at if moment <= self.now]:
                self.at.pop(moment)()

    clock = Clock()
    monkeypatch.setattr(remove_person, "time", clock)
    return clock


def _run(*args: str) -> str:
    out = io.StringIO()
    call_command("remove_person", *args, stdout=out, stderr=out)
    return out.getvalue()


def test_it_says_who_was_removed_and_who_is_left():
    said = _run("zoe-k")

    assert "Removed zoe-k (Zoe Kite), user ID 7" in said
    assert f"Addresses: {mail('zoe')}" in said
    assert "Merge requests: 1. Commits: 3." in said
    assert f"  Zoe Kite  {mail('namesake')}" in said
    assert "DAIV user" not in said
    assert "zoe-k" not in held_texts()
    assert mail("zoe") not in held_texts().splitlines()
    assert cache.get(codebase_tasks.MERGE_HISTORY_TURN_KEY) is None


def test_a_dry_run_says_the_same_and_changes_nothing():
    before = held_texts()

    said = _run("zoe-k", "--dry-run")

    assert held_texts() == before
    assert said == _run("zoe-k").replace("Removed zoe-k", "Would remove zoe-k")


@pytest.mark.parametrize(
    "args", [["nobody"], ["daiv-bot"], [mail("nobody"), "--dry-run"], [], ["zoe-k", "--accept-new-key"]]
)
def test_it_ends_with_an_error_and_changes_nothing(args):
    before = held_texts()

    with pytest.raises(CommandError):
        _run(*args)

    assert held_texts() == before
    assert cache.get(codebase_tasks.MERGE_HISTORY_TURN_KEY) is None


@pytest.mark.parametrize("by", ["link", "address"])
def test_a_daiv_user_stays(by):
    user = User.objects.create_user("zoe", mail("zoe") if by == "address" else mail("other"), "x")
    if by == "link":
        SocialAccount.objects.create(user=user, provider="gitlab", uid="7")

    assert "also has a DAIV user, which stays as it is" in _run("zoe-k")

    assert User.objects.filter(pk=user.pk, username="zoe", email=user.email).exists()


def test_it_waits_for_a_running_turn_and_lets_none_start(clock, monkeypatch):
    cache.set(codebase_tasks.MERGE_HISTORY_TURN_KEY, 1)
    clock.at = {40: lambda: cache.delete(codebase_tasks.MERGE_HISTORY_TURN_KEY)}
    turns = []
    monkeypatch.setattr("codebase.merge_history.MergeHistoryTurn.run", lambda turn: turns.append(turn))
    run = remove_person.PersonRemoval.run

    def remove_while_a_turn_tries(removal) -> None:
        codebase_tasks.sync_merge_history_cron_task.func()
        run(removal)

    monkeypatch.setattr(remove_person.PersonRemoval, "run", remove_while_a_turn_tries)

    said = _run("zoe-k")

    assert clock.now == 40
    assert "Waiting" in said
    assert turns == []
    codebase_tasks.sync_merge_history_cron_task.func()
    assert len(turns) == 1


def test_it_gives_up_after_three_minutes(clock):
    cache.set(codebase_tasks.MERGE_HISTORY_TURN_KEY, 1)

    with pytest.raises(CommandError, match="still being fetched"):
        _run("zoe-k")

    assert clock.now == 180
    assert cache.get(codebase_tasks.MERGE_HISTORY_TURN_KEY) == 1
    assert "zoe-k" in held_texts()


def test_a_changed_key_has_to_be_accepted_first(monkeypatch):
    _run("zoe-k")
    monkeypatch.setattr("core.encryption._secret_material", lambda: b"another secret")

    with pytest.raises(CommandError, match="--accept-new-key"):
        _run(mail("namesake"))

    assert "Would drop 1 address code(s)" in _run("--accept-new-key", "--dry-run")
    assert "Dropped 1 address code(s)" in _run("--accept-new-key")
    assert PlatformAccount.objects.get(uid="7").address_codes == []
    assert "Removed" in _run(mail("namesake"))


def test_an_unexpected_error_undoes_everything_and_names_nobody_in_what_is_raised(monkeypatch):
    def fail(_removal, _answers) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(remove_person.PersonRemoval, "_keep_answers", fail)
    before = held_texts()

    with pytest.raises(CommandError) as info:
        _run("zoe-k")

    assert "zoe" not in str(info.value).lower()
    assert held_texts() == before
    assert cache.get(codebase_tasks.MERGE_HISTORY_TURN_KEY) is None


@pytest.mark.parametrize("args", [["zoe-k"], ["--accept-new-key"]])
@pytest.mark.parametrize("failing", ["letting the next fetch start", "writing the result"])
def test_a_failure_after_the_change_says_the_change_was_made(monkeypatch, args, failing):
    def fail(*_args, **_kwargs) -> None:
        raise OSError("gone")

    out = io.StringIO()
    if failing == "writing the result":
        out.write = fail
    else:
        monkeypatch.setattr(remove_person.cache, "get", fail)

    with pytest.raises(CommandError) as info:
        call_command("remove_person", *args, stdout=out, stderr=io.StringIO())

    made = "The person was removed" if args == ["zoe-k"] else "The old address codes were dropped"
    assert str(info.value) == f"{made}, but {failing} failed."
    assert PlatformAccount.objects.filter(uid="7", removed_at__isnull=False).exists() is (args == ["zoe-k"])
