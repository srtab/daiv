"""Where one requester's waking requests split into runs.

Three requests run alone. A builtin slash command, as ``SlashCommandMiddleware`` answers it only when it opens a run's
request, and then ends the run: its run takes nothing else, remembered events included. A leg follow-up, so it stays
unattended and answers only its coordinator, and a merge request job, so each job gets its own result: their runs still
take the branch's remembered events as context, unless their request is a builtin slash command
(:meth:`RequestSplits.takes_context`).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from codebase.base import Scope
from sessions.inbox.kinds import OWN_RUN_KINDS, PERSON_KINDS
from sessions.inbox.render import RunInput
from slash_commands.parser import parse_slash_command
from slash_commands.registry import slash_command_registry

if TYPE_CHECKING:
    import uuid
    from collections.abc import Iterator

    from sessions.models import InboxEvent
    from slash_commands.parser import SlashCommandCommand

_MENTIONED = re.compile(r"(?<![\w@])@([\w.-]+)")


class RequestSplits:
    """``asked``, one requester's waking events for a branch oldest first, split into the runs that take them in turn
    (:attr:`splits`): a builtin slash command or a request posted with its own run (:meth:`runs_alone`) alone, and the
    requests between two of them together."""

    def __init__(self, asked: list[InboxEvent]):
        self.splits: list[list[InboxEvent]] = []
        joinable = False
        for event in asked:
            alone = self.runs_alone(event)
            if joinable and not alone:
                self.splits[-1].append(event)
            else:
                self.splits.append([event])
            joinable = not alone

    @staticmethod
    def runs_alone(event: InboxEvent) -> bool:
        """Whether the waking ``event`` takes a run of its own: one posted with its own run (a leg follow-up or a merge
        request job), or a person's request that is a builtin slash command (:meth:`is_builtin_command`)."""
        if event.kind in OWN_RUN_KINDS:
            return event.wake
        return event.kind in PERSON_KINDS and event.wake and RequestSplits.is_builtin_command(event)

    @staticmethod
    def takes_context(event: InboxEvent) -> bool:
        """Whether the run ``event`` opens also takes the branch's remembered events: every request but a builtin slash
        command, one posted with its own run included."""
        return event.kind not in (PERSON_KINDS | OWN_RUN_KINDS) or not RequestSplits.is_builtin_command(event)

    @staticmethod
    def is_builtin_command(event: InboxEvent) -> bool:
        """Whether the request ``event`` makes, as a run renders it (:meth:`RunInput.request`), is a builtin slash
        command. Inbox runs run in the GLOBAL scope (``run_job_task``).

        The bot's username is not known here, so a command after any mention counts: a wrong match costs only a run of
        its own, while a command that joined other requests would answer for all of them, or be read as prose."""
        return any(
            slash_command_registry.get_commands(scope=Scope.GLOBAL, command=command.command)
            for command in RequestSplits.commands_in(RunInput([event]).request())
        )

    @staticmethod
    def commands_in(text: str) -> Iterator[SlashCommandCommand]:
        """The slash command ``text`` makes after each name it mentions, or bare when it mentions none."""
        for name in set(_MENTIONED.findall(text)) or {""}:
            if (command := parse_slash_command(text, name)) is not None:
                yield command

    def holding(self, run_id: uuid.UUID) -> int:
        """The index of the split the next run ``run_id`` serves: the last holding one of its events, else the first.
        Each split before it gets a run of its own."""
        return max(
            (index for index, requests in enumerate(self.splits) if any(e.run_id == run_id for e in requests)),
            default=0,
        )
