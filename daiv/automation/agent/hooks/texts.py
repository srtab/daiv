from __future__ import annotations

import html
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Self, TypedDict

from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import AIMessage
from plugins.conf import settings

from automation.agent.hooks.replies import ENDED_BY_ANOTHER, hook_reply, is_kept_from_agent

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from langchain.agents.middleware import ModelResponse
    from langchain_core.messages import AnyMessage
    from plugins.runs import RunPlugin

HOOK_TEXT_KWARG = "daiv_hook_text"


class HookText(TypedDict):
    """What one hook told the agent, with the plugin that declares it and the ``SessionSource`` it ran for, empty for a
    hook that ran for a message."""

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
    when it ended a turn (:mod:`automation.agent.hooks.replies`).
    """

    CUT = "\n[A plugin's hook printed more than DAIV passes on. The rest was left out.]"

    def __init__(self, plugin_ids: Collection[int | None] = ()) -> None:
        self._plugin_ids = frozenset(plugin_ids)
        self._attached: dict[str, list[HookText]] = {}

    @classmethod
    def of(cls, plugins: Iterable[RunPlugin]) -> Self:
        """The text of ``plugins``, or none while hooks are turned off."""
        return cls([plugin.plugin_id for plugin in plugins] if settings.HOOKS_ENABLED else ())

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
        if not texts:
            return message
        block = "".join(self._block(text) for text in texts)
        content: Any = message.content
        content = content + block if isinstance(content, str) else [*content, {"type": "text", "text": block}]
        kwargs = {key: value for key, value in message.additional_kwargs.items() if key != HOOK_TEXT_KWARG}
        return message.model_copy(update={"content": content, "additional_kwargs": kwargs})

    @staticmethod
    def _block(text: HookText) -> str:
        body = text["text"].strip().replace("</", "&lt;/")
        return f'\n\n<plugin-hook plugin="{html.escape(text["plugin"])}">\n{body}\n</plugin-hook>'
