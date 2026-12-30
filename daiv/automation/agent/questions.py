"""The ask-the-user question: its schema, its rendering, and how a thread shows one is pending.

A turn that asks leaves three messages at the end of the checkpoint: the ``AIMessage`` whose only tool call is
``ask_user_question``, the tool's successful ``ToolMessage`` (content exactly ``QUESTION_DELIVERED``), and the
tool-call-free message ``AskUserQuestionMiddleware`` answers the next model call with. That tail is the whole
record; nothing is stored in agent state, and the user's next message clears it by no longer being last.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any

from langchain_core.messages import AIMessage, ToolMessage
from pydantic import BaseModel, Field, field_validator

from automation.agent.hooks.replies import hook_reply

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.messages import AnyMessage, ToolCall

ASK_USER_QUESTION_TOOL_NAME = "ask_user_question"

QUESTION_DELIVERED = "Question delivered to the user. This turn is over; their answer arrives as the next user message."
NO_PREFERENCE = "No preference"
SKIP_ANSWER = "Skip these questions — use your best judgment and state the assumptions you made."
NOT_ALONE_ERROR = f"`{ASK_USER_QUESTION_TOOL_NAME}` must be the only tool call in the message; nothing was asked."

_FREE_TEXT_HINT = "_If none of the options fit, reply in your own words._"
_MULTI_SELECT_HINT = "_Pick any that apply._"
_QUESTION_SENTENCE_END = re.compile(r"\?(?=\s|$)|？")


class Option(BaseModel):
    label: str = Field(min_length=1, description="The choice as the user sees it: 1 to 5 words.")
    description: str = Field(min_length=1, description="What picking this option means.")

    @field_validator("label")
    @classmethod
    def _at_most_five_words(cls, label: str) -> str:
        if len(label.split()) > 5:
            raise ValueError("label must be 1 to 5 words")
        return label


class Question(BaseModel):
    header: str = Field(min_length=1, max_length=24, description="A short chip label, 1 to 24 characters.")
    question: str = Field(min_length=1, description="The full question, ending with '?'.")
    options: list[Option] = Field(
        default_factory=list,
        max_length=4,
        description="No options for a free-text question, otherwise 2 to 4. Never add an 'Other' option.",
    )
    multi_select: bool = Field(default=False, description="Whether the user may pick more than one option.")

    @field_validator("question")
    @classmethod
    def _asks_something(cls, question: str) -> str:
        if not _QUESTION_SENTENCE_END.search(question):
            raise ValueError("question must contain a sentence ending with '?'")
        return question

    @field_validator("options")
    @classmethod
    def _zero_or_two_to_four(cls, options: list[Option]) -> list[Option]:
        if len(options) == 1:
            raise ValueError("give no options for a free-text question, or 2 to 4")
        if len({option.label for option in options}) != len(options):
            raise ValueError("option labels must be unique")
        return options


QuestionList = Annotated[list[Question], Field(min_length=1, max_length=4)]


class AskUserQuestionInput(BaseModel):
    questions: QuestionList


def render_questions(payload: dict[str, Any]) -> str:
    """Transport-neutral markdown for a question payload: posted to issues and MRs, and the job API's ``result``."""
    blocks: list[str] = []
    for question in payload["questions"]:
        blocks.append(f"**{question['header']}**: {question['question']}")
        options = question.get("options") or []
        if options:
            blocks.append(
                "\n".join(
                    f"{number}. **{option['label']}**: {option['description']}"
                    for number, option in enumerate(options, start=1)
                )
            )
            if question.get("multi_select"):
                blocks.append(_MULTI_SELECT_HINT)
    blocks.append(_FREE_TEXT_HINT)
    return "\n\n".join(blocks)


def question_lines(payload: dict[str, Any] | None) -> str:
    """One ``Header: question`` line per question, for the needs-input envelope summary (no options)."""
    lines: list[str] = []
    for question in (payload or {}).get("questions") or []:
        text = " ".join(str(question.get("question") or "").split())
        if not text:
            continue
        header = question.get("header")
        lines.append(f"{header}: {text}" if header else text)
    return "\n".join(lines)


def delivered_question_call(messages: Sequence[AnyMessage]) -> ToolCall | None:
    """The ``ask_user_question`` call whose successful delivery is the last message, or ``None``."""
    if len(messages) < 2:
        return None
    caller, delivered = messages[-2], messages[-1]
    if not (
        isinstance(delivered, ToolMessage)
        and delivered.name == ASK_USER_QUESTION_TOOL_NAME
        and delivered.content == QUESTION_DELIVERED
    ):
        return None
    if not isinstance(caller, AIMessage) or len(caller.tool_calls) != 1:
        return None
    call = caller.tool_calls[0]
    if call["name"] != ASK_USER_QUESTION_TOOL_NAME or call["id"] != delivered.tool_call_id:
        return None
    return call


def _question_close_call(messages: Sequence[Any], index: int) -> ToolCall | None:
    """The ``ask_user_question`` call ``messages[index]`` closes the turn on, or ``None`` if it is no close message."""
    message = messages[index]
    if index < 2 or not _is_agent_prose(message):
        return None
    return delivered_question_call(messages[index - 2 : index])


def _is_agent_prose(message: Any) -> bool:
    return isinstance(message, AIMessage) and not message.tool_calls and hook_reply(message) is None


def closing_replies_start(messages: Sequence[Any]) -> int:
    """The index of the first of the assistant replies without tool calls that end ``messages``: the agent's own
    close, which notices a middleware mints after the agent loop (a publish failure, say) can follow. A reply DAIV
    wrote for a plugin's hook stands for that close when the hook ended the agent's work. One for a message the hook
    stopped ended a turn of its own, even when the same message was sent again under its old id."""
    index = len(messages) - 1
    while index > 0 and _is_agent_prose(messages[index]) and _closes_work(messages[index - 1]):
        index -= 1
    return index


def _closes_work(message: Any) -> bool:
    return _is_agent_prose(message) or bool((hook_reply(message) or {}).get("after_work"))


def pending_question(messages: Sequence[AnyMessage]) -> dict[str, Any] | None:
    """The validated payload of the question a thread's last turn ended on, or ``None``."""
    call = _question_close_call(messages, closing_replies_start(messages)) if messages else None
    if call is None:
        return None
    return AskUserQuestionInput.model_validate(call["args"]).model_dump()


def is_question_close(messages: Sequence[Any], index: int) -> bool:
    """Whether ``messages[index]`` is the close message a question turn ends on."""
    return _question_close_call(messages, index) is not None
