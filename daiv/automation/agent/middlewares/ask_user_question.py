from __future__ import annotations

from typing import TYPE_CHECKING

from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime, tool  # noqa: TC002
from langchain_core.messages import AIMessage, ToolMessage

from automation.agent.prompts import (
    ASK_USER_QUESTION_SYSTEM_PROMPT,
    NOBODY_CAN_ANSWER,
    OUTPUT_PROMPT_WITH_UPDATES,
    OUTPUT_PROMPT_WITHOUT_UPDATES,
)
from automation.agent.questions import (
    ASK_USER_QUESTION_TOOL_NAME,
    NOT_ALONE_ERROR,
    QUESTION_DELIVERED,
    QuestionList,
    delivered_question_call,
    render_questions,
)
from automation.agent.sent_prompt import Fact

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult, ToolCallRequest
    from langgraph.types import Command

    from automation.agent.middlewares.stable_prompt import StablePromptMiddleware

ASK_USER_QUESTION_DESCRIPTION = (
    "Ask the user 1 to 4 questions and end your turn. Use it when the request is ambiguous in a way that changes "
    "the work, or when the decision is the user's. Offer 2 to 4 options when the choices are clear, or none for a "
    "free-text question; the user can always answer in their own words, so never add an 'Other' option. It must be "
    "the only tool call in the message. The user's answer arrives as the next user message."
)


@tool(ASK_USER_QUESTION_TOOL_NAME, description=ASK_USER_QUESTION_DESCRIPTION)
def ask_user_question(questions: QuestionList, runtime: ToolRuntime) -> ToolMessage:
    caller = next(
        (
            message
            for message in reversed(runtime.state["messages"])
            if isinstance(message, AIMessage) and any(call["id"] == runtime.tool_call_id for call in message.tool_calls)
        ),
        None,
    )
    if caller is None or len(caller.tool_calls) != 1:
        return ToolMessage(
            content=NOT_ALONE_ERROR, tool_call_id=runtime.tool_call_id, name=ASK_USER_QUESTION_TOOL_NAME, status="error"
        )
    return ToolMessage(content=QUESTION_DELIVERED, tool_call_id=runtime.tool_call_id, name=ASK_USER_QUESTION_TOOL_NAME)


class AskUserQuestionMiddleware(AgentMiddleware):
    """Binds ``ask_user_question`` and, once a question is delivered, answers the next model call with its rendering.

    Not ``return_direct``: that would also end the turn on an invalid call, which must loop back to the model.

    ``enabled`` is whether anybody can answer during this run. When nobody can, the tool refuses, and a session whose
    prompt never offered it does without; one whose prompt ``stable_prompt`` still sends keeps it bound, so its tools
    stay as they were first sent.
    """

    def __init__(self, *, enabled: bool, stable_prompt: StablePromptMiddleware) -> None:
        super().__init__()
        self._enabled = enabled
        self._stable_prompt = stable_prompt
        self.tools = [ask_user_question]

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        if (call := delivered_question_call(request.state["messages"])) is not None:
            return AIMessage(content=render_questions(call["args"]))
        if not self._enabled and self._stable_prompt.kept(request) is None:
            tools = [tool for tool in request.tools if getattr(tool, "name", None) != ASK_USER_QUESTION_TOOL_NAME]
            return await handler(request.override(tools=tools))
        section = ASK_USER_QUESTION_SYSTEM_PROMPT
        system_prompt = f"{request.system_prompt}\n\n{section}" if request.system_prompt else section
        return await handler(request.override(system_prompt=system_prompt))

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
    ) -> ToolMessage | Command:
        if not self.refuses(request):
            return await handler(request)
        return ToolMessage(
            content=f"Nothing was asked. {NOBODY_CAN_ANSWER}",
            tool_call_id=request.tool_call["id"],
            name=ASK_USER_QUESTION_TOOL_NAME,
            status="error",
        )

    def refuses(self, request: ToolCallRequest) -> bool:
        """Whether the call asks a question that nobody can answer."""
        return not self._enabled and request.tool_call["name"] == ASK_USER_QUESTION_TOOL_NAME

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        if self._enabled:
            statement = (
                f"The user can answer questions in this run. Ask with `{ASK_USER_QUESTION_TOOL_NAME}` when you need to."
                f"\n\n{OUTPUT_PROMPT_WITH_UPDATES}"
            )
        else:
            statement = (
                f"{NOBODY_CAN_ANSWER} Don't call `{ASK_USER_QUESTION_TOOL_NAME}`. When in doubt about a risky action, "
                f"leave it undone and say so in your reply.\n\n{OUTPUT_PROMPT_WITHOUT_UPDATES}"
            )
        return [Fact(key="can_ask", value=str(self._enabled), statement=statement)]
