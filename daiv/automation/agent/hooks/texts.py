from __future__ import annotations

import html
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypedDict

from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import AIMessage
from plugins.conf import settings

from automation.agent.hooks.replies import ENDED_BY_ANOTHER, Stop, hook_reply, is_kept_from_agent

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from langchain.agents.middleware import ModelResponse
    from langchain_core.messages import AnyMessage
    from plugins.runs import RunPlugin

    from automation.agent.hooks.answers import HookResult
    from automation.agent.hooks.runner import HookOutcome

HOOK_TEXT_KWARG = "daiv_hook_text"
TURN_ENDED_KWARG = "daiv_turn_ended_by_hook"
REPLACED_KWARG = "daiv_result_replaced"
RESULT_REPLACED = "A plugin's hook replaced this result."


class HookText(TypedDict):
    """What one hook told the agent, with the plugin that declares it and the ``SessionSource`` it ran for, empty for a
    hook that ran for a message or a tool call."""

    plugin_id: int | None
    plugin: str
    digest: str
    source: str
    text: str


class HookTexts:
    """The hook text a run's agent is shown.

    Each text is stored beside the message it belongs to, never in its content, so whatever else reads the session finds
    none. A model request gets it in a copy, and only the text of ``plugin_ids``, the plugins of this run.

    That copy also leaves out the messages a hook kept from the agent, and what a plugin outside ``plugin_ids`` said
    when it ended a turn (:mod:`automation.agent.hooks.replies`). Beside a result that a hook replaced it says so,
    whatever the plugins of this run.
    """

    _BLOCKED: ClassVar[dict[Stop, str]] = {
        Stop.BLOCKED: "This plugin's hook blocked the call",
        Stop.FAILED: "This plugin's hook failed, and it blocks the call then",
        Stop.DEFERRED: "This plugin's hook leaves the call to a person",
        Stop.ASKED: "This plugin's hook asks for a person's approval",
    }
    CUT = "\n[A plugin's hook printed more than DAIV passes on. The rest was left out.]"

    def __init__(self, plugin_ids: Collection[int | None] = ()) -> None:
        self._plugin_ids = frozenset(plugin_ids)
        self._attached: dict[str, list[HookText]] = {}

    @classmethod
    def of(cls, plugins: Iterable[RunPlugin]) -> Self:
        """The text of ``plugins``, or none while hooks are turned off."""
        return cls([plugin.plugin_id for plugin in plugins] if settings.HOOKS_ENABLED else ())

    @staticmethod
    def entry(plugin: RunPlugin, text: str, *, source: str = "") -> HookText:
        return HookText(
            plugin_id=plugin.plugin_id, plugin=plugin.name, digest=plugin.archive_digest, source=source, text=text
        )

    @classmethod
    def about_call(cls, results: Sequence[tuple[RunPlugin, HookResult]], outcome: HookOutcome) -> list[HookText]:
        """What the ``results`` of a tool call's hooks tell the agent, within the limits: which plugins decided its
        ``outcome`` and why, then what each hook adds."""
        decided = [(cls._BLOCKED[stop], plugin, reason) for plugin, stop, reason in outcome.blocks]
        if not decided and outcome.change is not None:
            plugin, rewrite = outcome.change
            decided = [("This plugin's hook changed the call's input", plugin, rewrite.detail)]
        told = [(f"{lead}:\n" if reason else f"{lead}.", cls.entry(plugin, reason)) for lead, plugin, reason in decided]
        told += [("", cls.entry(plugin, result.text)) for plugin, result in results if result.text]
        return cls._led(told)

    @classmethod
    def about_result(cls, results: Sequence[tuple[RunPlugin, HookResult]]) -> list[HookText]:
        """What the ``results`` of the hooks that ran after a tool call tell the agent, within the limits."""
        told = []
        for plugin, result in results:
            if result.failed:
                told.append(("This plugin's hook failed, so it could not check this result.", cls.entry(plugin, "")))
            elif result.objects:
                lead = "This plugin's hook objected to the result"
                told.append((f"{lead}:\n" if result.text else f"{lead}.", cls.entry(plugin, result.text)))
            elif result.text:
                told.append(("", cls.entry(plugin, result.text)))
        return cls._led(told)

    @classmethod
    def _led(cls, told: Sequence[tuple[str, HookText]]) -> list[HookText]:
        """The texts of ``told``, cut to the limits, each after its lead in DAIV's words."""
        cut = cls.cut(text for _lead, text in told)
        return [HookText({**text, "text": lead + text["text"]}) for (lead, _text), text in zip(told, cut, strict=True)]

    @classmethod
    def about_subagent(cls, ended: HookText) -> HookText:
        """What the agent that started a subagent is told when a hook ended its turn."""
        lead = "This plugin's hook ended the subagent's turn"
        return HookText({**ended, "text": f"{lead}:\n{ended['text']}" if ended["text"] else f"{lead}."})

    @classmethod
    def cut(cls, texts: Iterable[HookText]) -> list[HookText]:
        """``texts`` of one event, each and all together within the limits. One that was cut says so."""
        left = settings.HOOK_EVENT_TEXT_MAX_CHARACTERS
        kept = []
        for text in texts:
            limit = min(settings.HOOK_TEXT_MAX_CHARACTERS, left)
            whole = text["text"]
            left -= min(len(whole), limit)
            kept.append(text if len(whole) <= limit else HookText({**text, "text": whole[:limit] + cls.CUT}))
        return kept

    def attach[MessageT: AnyMessage](self, message: MessageT, texts: Sequence[HookText]) -> MessageT:
        """A copy of ``message`` that holds ``texts`` too."""
        if not texts:
            return message
        if message.id:
            self._attached[message.id] = list(texts)
        return self._with(message, texts)

    def keep(self, response: ModelResponse | ExtendedModelResponse) -> ModelResponse | ExtendedModelResponse:
        """``response`` whose state update doesn't undo :meth:`attach`: a middleware that replaces a message of the
        state during the call that attached text to it knows only the message without it."""
        if not self._attached or not isinstance(response, ExtendedModelResponse) or response.command is None:
            return response
        update = response.command.update
        if not isinstance(update, dict) or not isinstance(update.get("messages"), list):
            return response
        messages = [self._with(message, self._lost(message)) for message in update["messages"]]
        return replace(response, command=replace(response.command, update={**update, "messages": messages}))

    def _lost(self, message: AnyMessage) -> list[HookText]:
        held = message.additional_kwargs.get(HOOK_TEXT_KWARG, [])
        return [text for text in self._attached.get(message.id or "", []) if text not in held]

    @staticmethod
    def _with[MessageT: AnyMessage](message: MessageT, texts: Sequence[HookText]) -> MessageT:
        if not texts:
            return message
        held = message.additional_kwargs.get(HOOK_TEXT_KWARG, [])
        return message.model_copy(
            update={"additional_kwargs": {**message.additional_kwargs, HOOK_TEXT_KWARG: [*held, *texts]}}
        )

    def render(self, messages: list[AnyMessage]) -> list[AnyMessage]:
        """``messages`` as the model is sent them, the same list when nothing changes."""
        rendered = [self._rendered(message) for message in messages if not is_kept_from_agent(message)]
        if len(rendered) == len(messages) and all(new is old for new, old in zip(rendered, messages, strict=True)):
            return messages
        return rendered

    def _rendered(self, message: AnyMessage) -> AnyMessage:
        if (reply := hook_reply(message)) is not None and reply["plugin_id"] not in self._plugin_ids:
            return AIMessage(ENDED_BY_ANOTHER, id=message.id)
        texts = [
            text for text in message.additional_kwargs.get(HOOK_TEXT_KWARG, ()) if text["plugin_id"] in self._plugin_ids
        ]
        is_replaced = message.additional_kwargs.get(REPLACED_KWARG)
        if not texts and not is_replaced:
            return message
        block = f"\n\n{RESULT_REPLACED}" if is_replaced else ""
        block += "".join(self._block(text) for text in texts)
        content: Any = message.content
        content = content + block if isinstance(content, str) else [*content, {"type": "text", "text": block}]
        shown = (HOOK_TEXT_KWARG, REPLACED_KWARG)
        kwargs = {key: value for key, value in message.additional_kwargs.items() if key not in shown}
        return message.model_copy(update={"content": content, "additional_kwargs": kwargs})

    @staticmethod
    def _block(text: HookText) -> str:
        body = text["text"].strip().replace("</", "&lt;/")
        return f'\n\n<plugin-hook plugin="{html.escape(text["plugin"])}">\n{body}\n</plugin-hook>'
