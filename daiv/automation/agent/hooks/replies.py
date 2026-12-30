"""DAIV's reply to a message that a plugin's hook kept from the agent or ended the turn on, the marks that keep such
messages from every later agent, and the mark of a message the hooks have checked.

``questions``, ``utils`` and ``memory_marks`` read the marks, so nothing here imports them.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from django.utils.translation import gettext as _

from automation.agent.provider_errors import error_chain
from core.constants import PROMPT_HOOKS_NEVER_STARTED_MESSAGE

if TYPE_CHECKING:
    from langchain_core.messages import AnyMessage

    from automation.agent.hooks.runner import PluginStop

KEPT_KWARG = "daiv_kept_from_agent"
CHECKED_KWARG = "daiv_checked_by_hooks"
REPLY_KWARG = "daiv_hook_reply"

ENDED_BY_ANOTHER = "A plugin's hook ended this turn."
REASON_MAX_CHARACTERS = 500

CALL_BLOCKED = "A plugin's hook blocked this call."
CALL_NEEDS_PERSON = "This call needs a person's approval, which DAIV can't collect."
CALL_NEVER_CHECKED = (
    "A plugin's hook that checks this call could not be started, so the call did not run. Try the call again."
)
SUBAGENT_ENDED = "ERROR: A plugin's hook ended this subagent's turn before it was done."


class Stop(StrEnum):
    """Why a hook stops a message or a tool call: it blocked it, it failed and its plugin asks to block then, it left
    the call to a person, or it ended the turn."""

    BLOCKED = "blocked"
    FAILED = "failed"
    DEFERRED = "deferred"
    ASKED = "asked"
    ENDED = "ended"

    @property
    def is_block(self) -> bool:
        return self is not Stop.ENDED

    @property
    def needs_person(self) -> bool:
        return self in (Stop.DEFERRED, Stop.ASKED)

    @property
    def rank(self) -> int:
        """Its place among the ways to block, the strictest first."""
        return {Stop.DEFERRED: 1, Stop.ASKED: 2}.get(self, 0)


class HookReply(TypedDict):
    """The mark of a reply DAIV wrote for a hook: the plugin it names, whether it says that no hook started, and whether
    the agent had worked before it, which replies stored earlier don't say."""

    plugin_id: int | None
    never_started: bool
    after_work: NotRequired[bool]


class PromptHooksNeverStartedError(Exception):
    """DAIV could not ask the hooks that check a run's message, so the run failed before its agent read it."""

    def __init__(self) -> None:
        super().__init__("The hooks that check the run's message never started")

    @classmethod
    def ended(cls, exc: BaseException | None) -> bool:
        """Whether this is what ended the run that raised ``exc``."""
        return any(isinstance(candidate, cls) for candidate in error_chain(exc))


def keep_from_agent(message: AnyMessage) -> None:
    """Mark ``message``, so that no model request, summary or saved history holds it."""
    message.additional_kwargs[KEPT_KWARG] = True


def is_kept_from_agent(message: Any) -> bool:
    return bool((getattr(message, "additional_kwargs", None) or {}).get(KEPT_KWARG))


def mark_checked(message: AnyMessage) -> None:
    """Mark ``message`` as one that the hooks let the agent read, so that no later run checks it again."""
    message.additional_kwargs[CHECKED_KWARG] = True


def is_checked(message: Any) -> bool:
    return bool((getattr(message, "additional_kwargs", None) or {}).get(CHECKED_KWARG))


def mark_reply(
    message: AnyMessage, *, plugin_id: int | None = None, never_started: bool = False, after_work: bool = False
) -> None:
    message.additional_kwargs[REPLY_KWARG] = HookReply(
        plugin_id=plugin_id, never_started=never_started, after_work=after_work
    )


def hook_reply(message: Any) -> HookReply | None:
    """The mark of ``message`` when it is a reply DAIV wrote for a hook."""
    return (getattr(message, "additional_kwargs", None) or {}).get(REPLY_KWARG)


class ReplyText:
    """What DAIV replies when hooks stop a message, in the active language."""

    @classmethod
    def of(cls, stop: PluginStop) -> str:
        params = {"plugin": stop.plugin.name.replace("`", "'")}
        if stop.stop is Stop.FAILED:
            return _("`%(plugin)s` blocked this message because its hook failed.") % params
        if stop.stop is Stop.BLOCKED:
            if not stop.reason:
                return _("`%(plugin)s` blocked this message.") % params
            return cls.with_reason(_("`%(plugin)s` blocked this message:") % params, stop.reason)
        return cls.ended(stop.plugin.name, stop.reason)

    @classmethod
    def ended(cls, plugin: str, reason: str) -> str:
        params = {"plugin": plugin.replace("`", "'")}
        if not reason:
            return _("`%(plugin)s` ended this turn.") % params
        return cls.with_reason(_("`%(plugin)s` ended this turn:") % params, reason)

    @staticmethod
    def never_started() -> str:
        return _(PROMPT_HOOKS_NEVER_STARTED_MESSAGE)

    @staticmethod
    def with_reason(line: str, reason: str) -> str:
        """``line``, then a hook's ``reason`` cut and in a code block it can't close, so that GitLab and GitHub read no
        command, mention or markup in it."""
        shown = "\n".join(reason.splitlines())[:REASON_MAX_CHARACTERS]
        fence = "`" * max([3, *(len(run) + 1 for run in re.findall("`+", shown))])
        return f"{line}\n\n{fence}text\n{shown}\n{fence}"
