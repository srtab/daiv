import warnings

import pytest
from langchain_anthropic import convert_to_anthropic_tool
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from automation.agent.chat_models import ChatOpenRouter, LimitedChatOpenAI
from automation.agent.claude_model import ChatClaude
from automation.agent.deferred import inline as inline_module
from automation.agent.deferred.definitions import LOADED_TOOLS_ARTIFACT_KEY, LoadResult
from automation.agent.deferred.index import DeferredToolsIndex
from automation.agent.deferred.inline import (
    ANTHROPIC_FORMAT,
    OPENAI_FORMAT,
    InlineFormat,
    _supports_mid_conversation_system_messages,
    inline_format,
    with_inline_definitions,
)


class _DigestArgs(BaseModel):
    ticket: str = Field(description="Ticket identifier.")
    note_window: int = Field(default=5, description="Maximum number of notes.")


def _tool(name: str, args_schema: type[BaseModel] = _DigestArgs) -> StructuredTool:
    return StructuredTool.from_function(
        func=lambda **kwargs: "ok", name=name, description=f"{name} description.", args_schema=args_schema
    )


def _index(*names: str) -> DeferredToolsIndex:
    return DeferredToolsIndex([_tool(name) for name in names])


def _search_call(call_id: str, names: list[str]) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": "tool_search", "id": call_id, "args": {"select": names}, "type": "tool_call"}]
    )


def _search_result(call_id: str, names: list[str], *, status: str = "success") -> ToolMessage:
    return ToolMessage(
        content=f"Loaded {len(names)} tool(s).",
        tool_call_id=call_id,
        status=status,
        artifact={LOADED_TOOLS_ARTIFACT_KEY: names},
    )


def _load(call_id: str, names: list[str], *, status: str = "success") -> list[AIMessage | ToolMessage]:
    return [_search_call(call_id, names), _search_result(call_id, names, status=status)]


def _loaded_history() -> list[HumanMessage | AIMessage | ToolMessage]:
    return [HumanMessage("go"), *_load("ts", ["rt_digest"])]


def _tool_call(call_id: str, name: str) -> AIMessage:
    call = {"name": name, "id": call_id, "args": {"ticket": "A-1"}, "type": "tool_call"}
    return AIMessage(content="", tool_calls=[call])


def _declared(message: SystemMessage) -> list[str]:
    return [block["tool"]["definition"]["name"] for block in message.content]


def _anthropic(model: str = "claude-opus-5-5") -> ChatClaude:
    return ChatClaude(model=model, api_key="sk-ant-not-used")


class TestInlineFormat:
    @pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-opus-4-8"])
    def test_supported_anthropic_models_get_tool_additions(self, model):
        assert inline_format(_anthropic(model)) is ANTHROPIC_FORMAT

    @pytest.mark.parametrize("model", ["gpt-6-sol", "gpt-6-luna", "gpt-5.6-luna"])
    def test_openai_responses_model_gets_additional_tools(self, model):
        chat_model = ChatOpenAI(model=model, api_key="sk-not-used", use_responses_api=True)
        assert inline_format(chat_model) is OPENAI_FORMAT

    def test_a_provider_with_a_call_limit_gets_them_too(self):
        chat_model = LimitedChatOpenAI(
            model="gpt-6-luna", api_key="sk-not-used", provider_slug="gateway", max_concurrent_calls=4
        )
        assert inline_format(chat_model) is OPENAI_FORMAT

    def test_gpt_6_gets_additional_tools_without_the_responses_flag(self):
        chat_model = ChatOpenAI(model="gpt-6-luna", api_key="sk-not-used")
        assert inline_format(chat_model) is OPENAI_FORMAT

    @pytest.mark.parametrize(
        "model",
        [
            ChatOpenAI(model="gpt-5.6-luna", api_key="sk-not-used"),
            ChatOpenAI(model="gpt-6-sol", api_key="sk-not-used", use_responses_api=False),
            ChatOpenAI(model="gpt-6-astra", api_key="sk-not-used", use_responses_api=True),
            ChatOpenRouter(model="anthropic/claude-opus-5-5", api_key="sk-not-used"),
            ChatOpenRouter(model="openai/gpt-5.6-luna", api_key="sk-not-used", use_responses_api=True),
            None,
        ],
        ids=[
            "openai-chat-completions",
            "responses-flag-off",
            "unlisted-gpt",
            "openrouter-claude",
            "openrouter-gpt",
            "no-model",
        ],
    )
    def test_other_models_get_nothing(self, model):
        assert inline_format(model) is None

    @pytest.mark.parametrize("model", ["claude-sonnet-4-6"])
    def test_claude_model_langchain_would_hoist_gets_nothing(self, model):
        # langchain-anthropic raises on a non-leading system message for such a model, so it must not inline.
        # In 1.7.6 the gate moved to the model profile; claude-haiku-5-5 and claude-sonnet-5 now set
        # ``mid_conversation_system_messages=True`` and so no longer hoist, but claude-sonnet-4-6 still does.
        instance = _anthropic(model)
        assert not _supports_mid_conversation_system_messages(instance)
        assert inline_format(instance) is None

    def test_unlisted_claude_model_gets_nothing(self, monkeypatch):
        monkeypatch.setattr(inline_module.deferred_settings, "INLINE_TOOLS_MODELS", ["claude-fable-5"])
        assert inline_format(_anthropic("claude-opus-5-5")) is None

    def test_empty_setting_disables_it(self, monkeypatch):
        monkeypatch.setattr(inline_module.deferred_settings, "INLINE_TOOLS_MODELS", [])
        assert inline_format(_anthropic()) is None

    def test_embed_valve_off_disables_it(self, monkeypatch):
        monkeypatch.setattr(inline_module.deferred_settings, "EMBED_SCHEMAS_IN_RESULTS", False)
        assert inline_format(_anthropic()) is None


class TestBlocks:
    def test_anthropic_block_carries_the_tool_as_langchain_would_bind_it(self):
        entry = _index("rt_digest").get("rt_digest")

        assert ANTHROPIC_FORMAT.block(entry.definition) == {
            "type": "tool_addition",
            "tool": {"type": "tool_definition", "definition": convert_to_anthropic_tool(entry.tool)},
        }

    def test_anthropic_block_leaves_out_the_keys_an_inline_definition_rejects(self):
        tool = _tool("rt_digest")
        tool.extras = {"defer_loading": True, "cache_control": {"type": "ephemeral"}}

        block = ANTHROPIC_FORMAT.block(DeferredToolsIndex([tool]).get("rt_digest").definition)

        assert set(block["tool"]["definition"]) == {"name", "description", "input_schema"}

    def test_anthropic_block_skips_a_root_combinator_schema(self):
        tool = StructuredTool(
            name="rt_union",
            description="d",
            args_schema={"anyOf": [{"type": "object", "properties": {"a": {"type": "string"}}}]},
            func=lambda **kwargs: "ok",
        )
        assert ANTHROPIC_FORMAT.block(DeferredToolsIndex([tool]).get("rt_union").definition) is None

    def test_openai_block_is_a_responses_function(self):
        entry = _index("rt_digest").get("rt_digest")
        block = OPENAI_FORMAT.block(entry.definition)

        assert block["type"] == "additional_tools"
        assert block["role"] == "developer"
        [function] = block["tools"]
        assert function["type"] == "function"
        assert function["name"] == "rt_digest"
        assert function["parameters"] == convert_to_openai_tool(entry.tool)["function"]["parameters"]


class TestWithInlineDefinitions:
    def _insert(self, messages, loaded):
        index = _index("rt_digest", "rt_lookup", "zz_other")
        return with_inline_definitions(messages, index, loaded, ANTHROPIC_FORMAT)

    def test_declares_right_after_the_loading_result_when_it_is_last(self):
        messages = _loaded_history()

        result = self._insert(messages, {"rt_digest"})

        assert result[:3] == messages
        assert isinstance(result[3], SystemMessage)
        assert _declared(result[3]) == ["rt_digest"]

    def test_declares_before_the_next_assistant_turn(self):
        messages = [
            HumanMessage("go"),
            *_load("ts", ["rt_digest"]),
            _tool_call("c1", "rt_digest"),
            ToolMessage("digest", tool_call_id="c1"),
        ]

        result = self._insert(messages, {"rt_digest"})

        assert [type(m) for m in result] == [
            HumanMessage, AIMessage, ToolMessage, SystemMessage, AIMessage, ToolMessage,
        ]  # fmt: skip

    def test_skips_past_the_rest_of_the_batch_and_appended_reminders(self):
        messages = [
            HumanMessage("go"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "tool_search", "id": "ts", "args": {"select": ["rt_digest"]}, "type": "tool_call"},
                    {"name": "read_file", "id": "rf", "args": {"file_path": "/a"}, "type": "tool_call"},
                ],
            ),
            _search_result("ts", ["rt_digest"]),
            ToolMessage("file", tool_call_id="rf"),
            HumanMessage("Step budget reminder."),
        ]

        result = self._insert(messages, {"rt_digest"})

        assert result[:5] == messages
        assert _declared(result[5]) == ["rt_digest"]

    def test_tools_loaded_together_share_one_message_sorted_by_name(self):
        messages = [HumanMessage("go"), *_load("ts", ["zz_other", "rt_digest"])]

        result = self._insert(messages, {"zz_other", "rt_digest"})

        assert len(result) == 4
        assert _declared(result[3]) == ["rt_digest", "zz_other"]

    def test_tools_loaded_apart_are_declared_at_their_own_results(self):
        messages = [HumanMessage("go"), *_load("ts1", ["rt_digest"]), *_load("ts2", ["rt_lookup"])]

        result = self._insert(messages, {"rt_digest", "rt_lookup"})

        assert [type(m) for m in result] == [
            HumanMessage, AIMessage, ToolMessage, SystemMessage, AIMessage, ToolMessage, SystemMessage,
        ]  # fmt: skip
        assert _declared(result[3]) == ["rt_digest"]
        assert _declared(result[6]) == ["rt_lookup"]

    def test_a_reselected_tool_stays_at_its_first_result(self):
        messages = [HumanMessage("go"), *_load("ts1", ["rt_digest"]), *_load("ts2", ["rt_digest"])]

        result = self._insert(messages, {"rt_digest"})

        assert isinstance(result[3], SystemMessage)
        assert len(result) == len(messages) + 1

    def test_a_tool_without_a_visible_anchor_is_declared_after_the_first_human_turn(self):
        messages = [HumanMessage("summary of earlier work"), _tool_call("c1", "rt_digest")]

        result = self._insert(messages, {"rt_digest"})

        assert isinstance(result[0], HumanMessage)
        assert _declared(result[1]) == ["rt_digest"]
        assert result[2] is messages[1]

    def test_an_errored_result_is_not_an_anchor(self):
        messages = [HumanMessage("go"), *_load("ts1", ["rt_digest"], status="error"), *_load("ts2", ["rt_digest"])]

        result = self._insert(messages, {"rt_digest"})

        assert [type(m) for m in result] == [
            HumanMessage, AIMessage, ToolMessage, AIMessage, ToolMessage, SystemMessage,
        ]  # fmt: skip

    def test_unindexed_and_undeclarable_tools_add_nothing(self):
        messages = [HumanMessage("go"), *_load("ts", ["gone"])]

        assert self._insert(messages, {"gone"}) == messages
        undeclarable = InlineFormat(block=lambda definition: None, redefines=True)
        assert with_inline_definitions(messages, _index("gone"), {"gone"}, undeclarable) == messages


class _TicketArgs(BaseModel):
    ticket_id: str


class TestStoredDefinitions:
    """A result that keeps its definitions is declared from them, whatever the live tool has become."""

    OLD = _tool("rt_digest")
    NEW = _tool("rt_digest", _TicketArgs)

    @staticmethod
    def _load(call_id: str, tool: StructuredTool) -> list[AIMessage | ToolMessage]:
        call, result = _load(call_id, [tool.name])
        result.artifact = LoadResult.artifact(DeferredToolsIndex([tool]).deferred_entries())
        return [call, result]

    @staticmethod
    def _parameters(message) -> set[str]:
        [block] = message.content
        definition = block["tool"]["definition"] if "tool" in block else block["tools"][0]
        return set(definition.get("input_schema", definition.get("parameters"))["properties"])

    def _insert(self, messages, live, *, inline=ANTHROPIC_FORMAT, history=()):
        index = DeferredToolsIndex([live] if live else [])
        return with_inline_definitions(messages, index, {"rt_digest"}, inline, history)

    @pytest.mark.parametrize("inline", [ANTHROPIC_FORMAT, OPENAI_FORMAT])
    @pytest.mark.parametrize("live", [NEW, None], ids=["changed", "removed"])
    def test_the_history_keeps_its_bytes_when_the_live_tool_changes(self, live, inline):
        messages = [HumanMessage("go"), *self._load("ts", self.OLD), _tool_call("c1", "rt_digest")]

        before = self._insert(messages, self.OLD, inline=inline)

        assert self._parameters(before[3]) == {"ticket", "note_window"}
        assert self._insert(messages, live, inline=inline) == before

    def test_loading_a_changed_tool_again_declares_it_again_after_that_result(self):
        messages = [HumanMessage("go"), *self._load("ts1", self.OLD)]
        reloaded = [*messages, *self._load("ts2", self.NEW)]

        before, after = self._insert(messages, self.OLD), self._insert(reloaded, self.NEW)

        assert after[: len(before)] == before
        assert self._parameters(after[-1]) == {"ticket_id"}

    def test_loading_a_definition_that_cannot_be_declared_withdraws_the_earlier_one(self):
        union = _tool("rt_digest")
        union.args_schema = {"type": "object", "anyOf": [{"required": ["a"]}], "properties": {"a": {"type": "string"}}}
        messages = [HumanMessage("go"), *self._load("ts1", self.OLD), *self._load("ts2", union)]

        assert self._insert(messages, union) == messages

    def test_a_format_that_cannot_redefine_gets_the_latest_definition_only(self):
        messages = [HumanMessage("go"), *self._load("ts1", self.OLD), *self._load("ts2", self.NEW)]

        result = self._insert(messages, self.NEW, inline=OPENAI_FORMAT)

        assert result[:-1] == messages
        assert self._parameters(result[-1]) == {"ticket_id"}

    def test_a_reload_after_compaction_leaves_the_declaration_where_it_was(self):
        hidden = [HumanMessage("go"), *self._load("ts1", self.OLD)]
        shown = [HumanMessage("summary"), _tool_call("c1", "rt_digest"), ToolMessage("digest", tool_call_id="c1")]
        reload = self._load("ts2", self.OLD)

        before = self._insert(shown, self.NEW, history=[*hidden, *shown[1:]])
        after = self._insert([*shown, *reload], self.NEW, history=[*hidden, *shown[1:], *reload])

        assert self._parameters(before[1]) == {"ticket", "note_window"}
        assert after == [*before, *reload]


class TestOnTheWire:
    """The declarations as langchain sends them: a mid-conversation turn, never hoisted into ``system``."""

    def _anthropic_messages(self, messages):
        model = _anthropic()
        prompt = [SystemMessage("You are DAIV."), *messages]
        sent = with_inline_definitions(prompt, _index("rt_digest"), {"rt_digest"}, ANTHROPIC_FORMAT)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            return model._get_request_payload(sent)

    def test_anthropic_keeps_the_declaration_in_place(self):
        payload = self._anthropic_messages(_loaded_history())

        assert payload["system"] == "You are DAIV."
        assert [m["role"] for m in payload["messages"]] == ["user", "assistant", "user", "system"]
        assert payload["messages"][-1]["content"][0]["type"] == "tool_addition"
        assert "inline-tools-2026-09-15" in payload["betas"]

    def test_anthropic_accepts_it_after_an_appended_reminder(self):
        payload = self._anthropic_messages([*_loaded_history(), HumanMessage("Step budget reminder.")])

        assert [m["role"] for m in payload["messages"]] == ["user", "assistant", "user", "system"]

    def test_anthropic_payload_extends_the_previous_one(self):
        first = _loaded_history()
        later = [*first, _tool_call("c1", "rt_digest"), ToolMessage("digest", tool_call_id="c1")]

        sent_first = self._anthropic_messages(first)["messages"]
        sent_later = self._anthropic_messages(later)["messages"]

        assert sent_later[: len(sent_first)] == sent_first

    @pytest.mark.parametrize(
        "model",
        [
            ChatOpenAI(model="gpt-6-sol", api_key="sk-not-used", use_responses_api=True),
            ChatOpenAI(model="gpt-6-luna", api_key="sk-not-used"),
        ],
        ids=["responses-flag-on", "gpt-6-routed"],
    )
    def test_openai_responses_sends_an_additional_tools_item(self, model):
        index = _index("rt_digest")
        sent = with_inline_definitions(_loaded_history(), index, {"rt_digest"}, inline_format(model))

        payload = model._get_request_payload(sent, tools=[index.get("rt_digest").openai_schema])

        assert payload["input"][-1]["type"] == "additional_tools"
        assert payload["input"][-1]["tools"][0]["name"] == "rt_digest"
