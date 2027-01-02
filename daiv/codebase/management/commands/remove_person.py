from __future__ import annotations

import time
import traceback
from contextlib import contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from codebase.removed_people import AddressCodes, PersonLookup, PersonNotRemovableError, PersonRemoval
from codebase.tasks import MERGE_HISTORY_TURN_KEY

if TYPE_CHECKING:
    from collections.abc import Generator

WAIT_SECONDS = 180
POLL_SECONDS = 1
# Longer than any removal; a command that was killed holds up the sync until then.
HOLD_SECONDS = 600


class Command(BaseCommand):
    help = (
        "Remove a person from the merge history behind Impact: their name, username and email addresses, in every "
        "repository. The figures stay the same, and later fetches don't bring the person back."
    )

    _done: str = ""
    _doing: str = ""

    def add_arguments(self, parser):
        parser.add_argument(
            "person", nargs="?", default="", help="Username, email address or git platform user ID of the person."
        )
        parser.add_argument("--dry-run", action="store_true", help="Say what would be removed without writing.")
        parser.add_argument(
            "--accept-new-key",
            action="store_true",
            help="After the encryption key changed, drop the address codes made with the old one. Takes no person.",
        )

    def handle(self, *args, person: str, dry_run: bool, accept_new_key: bool, **options):
        if bool(person.strip()) == accept_new_key:
            raise CommandError("Name a person, or pass --accept-new-key on its own.")
        try:
            if accept_new_key:
                self._accept_new_key(dry_run)
            else:
                self._remove(person, dry_run)
        except PersonNotRemovableError as err:
            raise CommandError(str(err)) from err
        except CommandError:
            raise
        except Exception as err:
            # The terminal alone: the details can name the person, and ``core.sentry`` sends nothing from here.
            self.stderr.write(traceback.format_exc())
            if self._done:
                raise CommandError(f"{self._done}, but {self._doing} failed.") from err
            raise CommandError("The command failed, and nothing was changed.") from err

    def _accept_new_key(self, dry_run: bool) -> None:
        if dry_run:
            self.stdout.write(f"Would drop {AddressCodes.count_outdated()} address code(s) made with another key.")
            return
        with self._no_turn():
            dropped = AddressCodes.drop_outdated()
            self._done, self._doing = "The old address codes were dropped", "letting the next fetch start"
        self._doing = "writing the result"
        self.stdout.write(self.style.SUCCESS(f"Dropped {dropped} address code(s) made with another key."))
        if dropped:
            self.stdout.write(
                "DAIV still recognizes the merge requests of removed people who have a platform account, and commits"
                " under that account's current name or public address. Other commits of removed people can come back"
                " with the next fetch: remove them again by the email address on those commits."
            )

    def _remove(self, person: str, dry_run: bool) -> None:
        if dry_run:
            self._tell("Would remove", self._about(self._removal_of(person)))
            return
        with self._no_turn():
            removal = self._removal_of(person)
            about = self._about(removal)
            removal.run()
            self._done, self._doing = "The person was removed", "letting the next fetch start"
        self._doing = "writing the result"
        self._tell("Removed", about)

    @staticmethod
    def _removal_of(person: str) -> PersonRemoval:
        if not AddressCodes.are_current():
            raise CommandError(
                "The encryption key changed since people were removed, so DAIV can't recognize them by address."
                " Restore the key, or run this command with --accept-new-key first."
            )
        return PersonRemoval(PersonLookup(person).find())

    @contextmanager
    def _no_turn(self) -> Generator[None]:
        """Wait for a running turn of the sync to end, and let none start meanwhile.

        Raises:
            CommandError: the turns leave no gap.
        """
        token = uuid4().hex
        gives_up_at = time.monotonic() + WAIT_SECONDS
        is_told = False
        while not cache.add(MERGE_HISTORY_TURN_KEY, token, timeout=HOLD_SECONDS):
            if time.monotonic() >= gives_up_at:
                raise CommandError("The merge history is still being fetched. Nothing was changed; try again.")
            if not is_told:
                self.stdout.write("Waiting for the merge history's fetch to end, up to three minutes.")
                is_told = True
            time.sleep(POLL_SECONDS)
        try:
            yield
        finally:
            if cache.get(MERGE_HISTORY_TURN_KEY) == token:
                cache.delete(MERGE_HISTORY_TURN_KEY)

    def _tell(self, verb: str, about: list[str]) -> None:
        person, *details = about
        self.stdout.write(self.style.SUCCESS(f"{verb} {person}"))
        for line in details:
            self.stdout.write(line)

    @staticmethod
    def _about(removal: PersonRemoval) -> list[str]:
        """Who is removed, then what goes and what is left; read before the removal, which erases it."""
        account = removal.account
        about = [
            f"commit author {account.name}, who has no account"
            if account.is_author
            else f"{account.username} ({account.name}), user ID {account.uid}",
            f"Addresses: {', '.join(removal.addresses) or 'none'}",
            f"Merge requests: {removal.merge_requests}. Commits: {removal.commits}.",
        ]
        if removal.shared_addresses:
            about.append(f"Addresses left, since others commit under them too: {', '.join(removal.shared_addresses)}")
        if removal.same_name:
            about.append("Commit authors left with the same name; if one is the same person, remove the address too:")
            about += [f"  {name}  {address or '(no address)'}" for name, address in removal.same_name]
        if removal.has_daiv_user:
            about.append("This person also has a DAIV user, which stays as it is.")
        return about
