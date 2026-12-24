"""Tests for the chat model subclasses.

For ``ChatOpenRouter``, covers only DAIV's custom behavior (per project convention): reasoning capture
(streaming and not) and round-trip, the ``is_anthropic`` family flag, and the
OpenRouter base-URL default. The upstream ChatOpenAI machinery is not re-tested.
"""

import asyncio
from unittest import mock

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.load import dumpd, load
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

from automation.agent import model_call_slots
from automation.agent.chat_models import (
    DETAILS_KEY,
    FALLBACK_KEY,
    FINISH_STAMPED_KEYS,
    ChatOpenRouter,
    LimitedChatOpenAI,
    no_tool_calls_choice,
)
from automation.agent.model_call_slots import ModelCallSlot
from automation.agent.provider_clients import OPENROUTER_BASE_URL
from automation.agent.usage_tracking import REPORTED_COST_KEY
from tests.unit_tests.automation.agent.model_call_line import FakeCallLine
from tests.unit_tests.automation.agent.openai_stream import (
    MODEL,
    astream_message,
    chunk,
    fake_astream,
    fake_stream,
    finishing_chunks,
    openrouter_usage,
    stream_chunks,
    stream_message,
)

# Verbatim shape returned by openrouter for z-ai/glm-5.2 (no signature/id on this
# provider; anthropic/… blocks add them, and are echoed back the same way).
REASONING_BLOCK = {"type": "reasoning.text", "text": "Lisbon — call get_weather.", "format": "unknown", "index": 0}

# Carries fields DAIV knows nothing about, so any sanitizing or reconstructing shows
# up as a failure instead of passing silently.
OPAQUE_BLOCKS = [
    {
        "type": "reasoning.text",
        "text": "Inspect the base interface.",
        "provider": "z-ai",
        "opaque_metadata": {"sequence": 7, "signature": "do-not-modify"},
    },
    {"type": "reasoning.text", "text": "Then compare one sibling.", "provider_extension": ["a", "b"]},
]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        pytest.param(ChatAnthropic(model="claude-sonnet-5-5", api_key="x"), {"type": "none"}, id="anthropic"),
        pytest.param(ChatOpenAI(model="gpt-5.4", api_key="x"), "none", id="openai"),
        pytest.param(ChatOpenAI(model="gpt-5.4", api_key="x", use_responses_api=True), "none", id="openai-responses"),
        pytest.param(ChatOpenRouter(model="z-ai/glm-5.2", api_key="x"), "none", id="openrouter"),
    ],
)
def test_no_tool_calls_choice_forbids_tools_on_the_wire(model, expected):
    tool = {"name": "ls", "description": "List", "parameters": {"type": "object", "properties": {}}}
    bound = model.bind_tools([tool], tool_choice=no_tool_calls_choice(model))

    payload = model._get_request_payload([HumanMessage(content="hi")], **bound.kwargs)

    assert payload["tool_choice"] == expected


class TestChatOpenRouterReasoning:
    def test_extracts_streaming_reasoning_into_reasoning_content(self):
        model = ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x")

        gen = model._convert_chunk_to_generation_chunk(
            chunk({"content": "", "reasoning": "Let me think about 17*23."}), AIMessageChunk, {}
        )

        assert gen is not None
        assert gen.message.additional_kwargs["reasoning_content"] == "Let me think about 17*23."

    def test_content_only_chunk_has_no_reasoning_content(self):
        model = ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x")

        gen = model._convert_chunk_to_generation_chunk(chunk({"content": "391"}), AIMessageChunk, {})

        assert gen is not None
        assert "reasoning_content" not in gen.message.additional_kwargs

    def test_reasoning_content_merges_across_chunks(self):
        """AIMessageChunk addition concatenates string additional_kwargs, so the
        per-chunk reasoning deltas accumulate into the final message."""
        model = ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x")

        g1 = model._convert_chunk_to_generation_chunk(chunk({"reasoning": "Break it: "}), AIMessageChunk, {})
        g2 = model._convert_chunk_to_generation_chunk(chunk({"reasoning": "17*(20+3)."}), AIMessageChunk, {})

        merged = g1.message + g2.message
        assert merged.additional_kwargs["reasoning_content"] == "Break it: 17*(20+3)."


class TestChatOpenRouterNonStreamingCapture:
    """Subagents call ``ainvoke``, so capture must not be streaming-only."""

    def _response(self, message: dict) -> dict:
        choice = {"index": 0, "message": {"role": "assistant", **message}}
        return {"id": "c", "model": "z-ai/glm-5.2", "choices": [choice]}

    def test_captures_reasoning_details_from_non_streaming_response(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        result = model._create_chat_result(
            self._response({"content": None, "reasoning_details": [REASONING_BLOCK], "reasoning": "Lisbon."})
        )

        assert result.generations[0].message.additional_kwargs["reasoning_details"] == [REASONING_BLOCK]

    def test_captures_reasoning_string_for_display_and_transport(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        result = model._create_chat_result(self._response({"content": "hi", "reasoning": "thinking"}))

        additional_kwargs = result.generations[0].message.additional_kwargs
        assert additional_kwargs["reasoning_content"] == "thinking"
        assert additional_kwargs[FALLBACK_KEY] == "thinking"

    def test_response_without_reasoning_is_untouched(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        result = model._create_chat_result(self._response({"content": "hi"}))

        assert result.generations[0].message.additional_kwargs == {}


class TestChatOpenRouterReasoningRoundTrip:
    """Upstream ``_convert_message_to_dict`` drops ``additional_kwargs``; the payload
    hook is what puts reasoning back on the wire."""

    def test_reattaches_reasoning_details_to_assistant_message(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        messages = [
            HumanMessage("weather in Lisbon?"),
            AIMessage(
                content="",
                additional_kwargs={"reasoning_details": [REASONING_BLOCK]},
                tool_calls=[{"name": "get_weather", "args": {"city": "Lisbon"}, "id": "t1", "type": "tool_call"}],
            ),
            ToolMessage(content='{"temp_c": 19}', tool_call_id="t1"),
        ]

        payload = model._get_request_payload(messages)

        assistant = payload["messages"][1]
        assert assistant["reasoning_details"] == [REASONING_BLOCK]
        assert assistant["tool_calls"][0]["function"]["name"] == "get_weather"

    def test_leaves_non_assistant_messages_alone(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        payload = model._get_request_payload([HumanMessage("hi"), ToolMessage(content="{}", tool_call_id="t1")])

        assert all("reasoning_details" not in message for message in payload["messages"])

    def test_assistant_without_reasoning_gets_no_field(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        payload = model._get_request_payload([HumanMessage("hi"), AIMessage(content="hello")])

        assert "reasoning_details" not in payload["messages"][1]

    def test_display_only_reasoning_content_is_not_sent(self):
        """``reasoning_content`` feeds the chat UI; only ``reasoning_details`` round-trips."""
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        payload = model._get_request_payload([
            HumanMessage("hi"),
            AIMessage(content="hello", additional_kwargs={"reasoning_content": "thinking"}),
        ])

        assert "reasoning_content" not in payload["messages"][1]


class TestChatOpenRouterStreamingDetails:
    def test_preserves_streaming_reasoning_details(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        gen = model._convert_chunk_to_generation_chunk(chunk({"reasoning_details": OPAQUE_BLOCKS}), AIMessageChunk, {})

        assert gen.message.additional_kwargs[DETAILS_KEY] == OPAQUE_BLOCKS

    def test_reasoning_details_merge_in_original_order(self):
        """Blocks carry an ``index``; same-index deltas reassemble, distinct ones append
        in provider order rather than duplicating."""
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")

        g1 = model._convert_chunk_to_generation_chunk(
            chunk({"reasoning_details": [{"type": "reasoning.text", "text": "first ", "index": 0}]}), AIMessageChunk, {}
        )
        g2 = model._convert_chunk_to_generation_chunk(
            chunk({"reasoning_details": [{"type": "reasoning.text", "text": "block", "index": 0}]}), AIMessageChunk, {}
        )
        g3 = model._convert_chunk_to_generation_chunk(
            chunk({"reasoning_details": [{"type": "reasoning.text", "text": "second", "index": 1}]}), AIMessageChunk, {}
        )

        merged = g1.message + g2.message + g3.message

        assert merged.additional_kwargs[DETAILS_KEY] == [
            {"type": "reasoning.text", "text": "first block", "index": 0},
            {"type": "reasoning.text", "text": "second", "index": 1},
        ]

    def test_stored_details_are_isolated_from_the_provider_payload(self):
        """Blocks are deep-copied on capture, so later mutation of the raw chunk (or of
        an outbound payload built from it) cannot reach into agent state."""
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        blocks = [{"type": "reasoning.text", "text": "original", "index": 0}]

        gen = model._convert_chunk_to_generation_chunk(chunk({"reasoning_details": blocks}), AIMessageChunk, {})
        blocks[0]["text"] = "mutated"

        assert gen.message.additional_kwargs[DETAILS_KEY][0]["text"] == "original"


class TestChatOpenRouterReasoningFallback:
    def test_replays_reasoning_string_when_details_are_absent(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        message = AIMessage(content="hi", additional_kwargs={FALLBACK_KEY: "plain reasoning"})

        payload = model._get_request_payload([HumanMessage("hi"), message])

        assert payload["messages"][1]["reasoning"] == "plain reasoning"
        assert DETAILS_KEY not in payload["messages"][1]

    def test_prefers_reasoning_details_over_reasoning_string(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        message = AIMessage(
            content="hi", additional_kwargs={FALLBACK_KEY: "plain reasoning", DETAILS_KEY: OPAQUE_BLOCKS}
        )

        payload = model._get_request_payload([HumanMessage("hi"), message])

        assert payload["messages"][1][DETAILS_KEY] == OPAQUE_BLOCKS
        assert "reasoning" not in payload["messages"][1]


class TestChatOpenRouterOpaqueness:
    def test_unknown_provider_fields_survive_capture_and_replay(self):
        """The raw provider blocks, the stored value and the outbound value must be
        deep-equal — nothing sanitized, reordered or reconstructed from the display text."""
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        response = {
            "id": "c",
            "model": "z-ai/glm-5.2",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning": "Inspect the base interface.",
                        "reasoning_details": OPAQUE_BLOCKS,
                        "tool_calls": [
                            {
                                "id": "call_123",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path": "base.py"}'},
                            }
                        ],
                    },
                }
            ],
        }

        captured = model._create_chat_result(response).generations[0].message
        payload = model._get_request_payload([
            HumanMessage("review it"),
            captured,
            ToolMessage(content="class Handler: ...", tool_call_id="call_123"),
        ])

        assert captured.additional_kwargs[DETAILS_KEY] == OPAQUE_BLOCKS
        assert payload["messages"][1][DETAILS_KEY] == OPAQUE_BLOCKS

    def test_outbound_payload_does_not_alias_message_state(self):
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        message = AIMessage(content="hi", additional_kwargs={DETAILS_KEY: [dict(REASONING_BLOCK)]})

        payload = model._get_request_payload([HumanMessage("hi"), message])
        payload["messages"][1][DETAILS_KEY][0]["text"] = "tampered"

        assert message.additional_kwargs[DETAILS_KEY][0]["text"] == REASONING_BLOCK["text"]


class TestChatOpenRouterSerialization:
    def test_reasoning_transport_fields_survive_message_serialization(self):
        """Agent state is checkpointed through LangChain's serializer; transport fields
        are plain JSON, but assert it rather than assume it."""
        message = AIMessage(
            content="",
            additional_kwargs={
                "reasoning_content": "display text",
                FALLBACK_KEY: "display text",
                DETAILS_KEY: OPAQUE_BLOCKS,
            },
            tool_calls=[{"name": "read_file", "args": {"path": "a.py"}, "id": "t1", "type": "tool_call"}],
        )

        restored = load(dumpd(message))

        assert restored.additional_kwargs[DETAILS_KEY] == OPAQUE_BLOCKS
        assert restored.additional_kwargs[FALLBACK_KEY] == "display text"
        assert restored.tool_calls[0]["id"] == "t1"


class TestChatOpenRouterToolCycle:
    def test_reasoning_is_replayed_after_tool_result(self):
        """The regression test: provider returns reasoning + a tool call, a ToolMessage is
        appended, and the next request carries that reasoning on the assistant turn that
        made the call — not on the tool message."""
        model = ChatOpenRouter(model="z-ai/glm-5.2", api_key="x")
        provider_response = {
            "id": "c",
            "model": "z-ai/glm-5.2",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning": "I need to inspect the interface.",
                        "reasoning_details": [{"type": "reasoning.text", "text": "I need to inspect the interface."}],
                        "tool_calls": [
                            {
                                "id": "call_123",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"file_path": "/repo/file.py"}'},
                            }
                        ],
                    },
                }
            ],
        }

        assistant = model._create_chat_result(provider_response).generations[0].message
        payload = model._get_request_payload([
            HumanMessage("review /repo/file.py"),
            assistant,
            ToolMessage(content="print('hi')", tool_call_id="call_123"),
        ])

        wire_assistant, wire_tool = payload["messages"][1], payload["messages"][2]
        assert wire_assistant["role"] == "assistant"
        assert wire_assistant[DETAILS_KEY] == [{"type": "reasoning.text", "text": "I need to inspect the interface."}]
        assert wire_assistant["tool_calls"][0]["id"] == "call_123"
        assert wire_tool["role"] == "tool"
        assert DETAILS_KEY not in wire_tool
        assert "reasoning" not in wire_tool


class TestChatOpenRouterFamily:
    def test_is_anthropic_true_for_anthropic_model(self):
        assert ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x").is_anthropic is True

    def test_is_anthropic_false_for_non_anthropic_model(self):
        assert ChatOpenRouter(model="openai/gpt-5.4", api_key="x").is_anthropic is False


class TestChatOpenRouterRestampedMetadata:
    """A provider re-stamping the finish-only metadata keys must not concatenate them.

    See the module docstring in ``automation.agent.chat_models`` for the mechanism.
    """

    @staticmethod
    def _router() -> ChatOpenRouter:
        return ChatOpenRouter(model=MODEL, api_key="test")

    def test_the_pinned_key_set_is_what_upstream_stamps(self):
        """The link back to ``langchain_openai``: let *stock* ``ChatOpenAI`` say which keys a
        second finish chunk corrupts, rather than trusting the hardcoded tuple. A key upstream
        stamps but ``FINISH_STAMPED_KEYS`` omits is one the override still lets through, so
        this fails instead of the bug quietly returning.
        """

        def metadata(finish_chunks: int) -> dict:
            stock = ChatOpenAI(model=MODEL, api_key="test")
            return stream_message(stock, finish_chunks=finish_chunks).response_metadata

        once = metadata(1)
        twice = metadata(2)
        corrupted = {key for key, value in once.items() if twice.get(key) != value}

        assert corrupted == set(FINISH_STAMPED_KEYS)

    def test_two_finish_chunks_leave_every_key_clean(self):
        metadata = stream_message(self._router(), finish_chunks=2).response_metadata

        assert metadata["model_name"] == MODEL
        assert metadata["finish_reason"] == "stop"
        assert metadata["system_fingerprint"] == "fp_abc"
        assert metadata["service_tier"] == "default"

    async def test_the_async_transport_is_covered_too(self):
        """Every call under LangGraph reaches ``_astream`` — including the ``ainvoke`` a subagent
        makes, since an attached streaming handler is enough — so a sync-only fix would leave
        almost every turn corrupt."""
        metadata = (await astream_message(self._router(), finish_chunks=2)).response_metadata

        assert metadata["model_name"] == MODEL
        assert metadata["finish_reason"] == "stop"

    def test_a_single_finish_chunk_keeps_its_metadata(self):
        """The dedupe drops *repeats*, never the first occurrence."""
        metadata = stream_message(self._router(), finish_chunks=1).response_metadata

        assert metadata["model_name"] == MODEL
        assert metadata["finish_reason"] == "stop"

    def test_state_does_not_leak_between_streams_on_one_instance(self):
        """The dedupe state lives in the generator's frame, not on the model: one instance is
        shared across concurrent requests, so a second stream must still get its first
        occurrence rather than having it stripped as a repeat."""
        llm = self._router()

        seen = [stream_message(llm, finish_chunks=2).response_metadata.get("model_name") for _ in range(2)]

        assert seen == [MODEL, MODEL]

    def test_a_late_only_key_survives(self):
        """Per-key, not all-or-nothing: a key the first finish chunk omitted is still a first
        occurrence when a later one carries it."""
        chunks = finishing_chunks(MODEL, 2)
        del chunks[1]["service_tier"]
        assert stream_chunks(self._router(), chunks).response_metadata["service_tier"] == "default"


class TestChatOpenRouterReportedCost:
    @staticmethod
    def _streamed(*usages: dict) -> AIMessageChunk:
        chunks = finishing_chunks(MODEL, len(usages))
        for raw, usage in zip(chunks[1:], usages, strict=True):
            raw["usage"] = usage
        return stream_chunks(ChatOpenRouter(model=MODEL, api_key="test"), chunks)

    def test_a_streamed_call_carries_the_billed_cost(self):
        message = self._streamed(openrouter_usage(4.62e-7))

        assert message.response_metadata[REPORTED_COST_KEY] == 4.62e-7

    def test_a_byok_call_adds_the_upstream_charge_to_the_openrouter_fee(self):
        message = self._streamed(openrouter_usage(0.0005, byok=True, upstream=0.01))

        assert message.response_metadata[REPORTED_COST_KEY] == pytest.approx(0.0105)

    def test_a_byok_call_without_the_upstream_charge_reports_none(self):
        usage = openrouter_usage(0.0005, byok=True)
        usage["cost_details"] = None

        assert REPORTED_COST_KEY not in self._streamed(usage).response_metadata

    @pytest.mark.parametrize("cost", [None, True, -0.01, float("nan"), float("inf"), "0.002"])
    def test_a_cost_that_is_not_a_usd_amount_reports_none(self, cost):
        assert REPORTED_COST_KEY not in self._streamed(openrouter_usage(cost)).response_metadata

    def test_a_repeated_usage_chunk_keeps_the_first_cost_instead_of_crashing_the_merge(self):
        message = self._streamed(openrouter_usage(0.002), openrouter_usage(0.003))

        assert message.response_metadata[REPORTED_COST_KEY] == 0.002

    def test_a_non_streamed_call_carries_the_billed_cost(self):
        model = ChatOpenRouter(model=MODEL, api_key="x")
        response = {
            "id": "c",
            "model": MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
            "usage": openrouter_usage(0.0042),
        }

        result = model._create_chat_result(response)

        assert result.generations[0].message.response_metadata[REPORTED_COST_KEY] == 0.0042


class TestChatOpenRouterDefaults:
    def test_defaults_base_url_to_openrouter(self):
        model = ChatOpenRouter(model="anthropic/claude-haiku-4.5", api_key="x")
        assert model.openai_api_base == OPENROUTER_BASE_URL

    def test_explicit_base_url_is_respected(self):
        model = ChatOpenRouter(
            model="anthropic/claude-haiku-4.5", api_key="x", openai_api_base="https://proxy.example/v1"
        )
        assert model.openai_api_base == "https://proxy.example/v1"

    def test_is_a_chat_openai_subclass(self):
        # Load-bearing: AnthropicPromptCachingMiddleware detects OpenRouter-Anthropic
        # models via isinstance(model, ChatOpenAI).
        assert issubclass(ChatOpenRouter, ChatOpenAI)


class TestLimitedChatOpenAI:
    @pytest.fixture
    def line(self, monkeypatch) -> FakeCallLine:
        line = FakeCallLine()
        monkeypatch.setattr(model_call_slots, "redis_connections", line)
        monkeypatch.setattr(model_call_slots, "POLL_INTERVAL_S", 0.01)
        return line

    def test_a_short_slot_wait_goes_ahead_over_the_limit(self, line, monkeypatch):
        monkeypatch.setattr(model_call_slots, "SHORT_WAIT_S", 0.05)
        line.calls = ["earlier"]
        model = LimitedChatOpenAI(
            model="qwen4-35b", api_key="x", provider_slug="vllm", max_concurrent_calls=1, short_slot_wait=True
        )
        reply = {"model": "qwen4-35b", "choices": [{"message": {"role": "assistant", "content": "hi"}}]}
        model.client = mock.Mock()
        model.client.with_raw_response.create.return_value = mock.Mock(parse=lambda: reply)

        assert model.invoke("go").content == "hi"
        assert line.calls == ["earlier"]

    @pytest.fixture
    def model(self, line) -> LimitedChatOpenAI:
        """A model whose server answers only while the call holds a slot."""
        model = LimitedChatOpenAI(model="qwen4-35b", api_key="x", provider_slug="vllm", max_concurrent_calls=1)
        reply = {"model": "qwen4-35b", "choices": [{"message": {"role": "assistant", "content": "hi"}}]}

        def answer(result):
            assert len(line.calls) == 1, "the request went out without a slot"
            return result

        raw = mock.Mock(parse=lambda: reply)
        chunks = finishing_chunks("qwen4-35b", 1)
        model.client = mock.Mock(create=lambda **_: answer(fake_stream(chunks)))
        model.client.with_raw_response.create = lambda **_: answer(raw)
        model.async_client = mock.Mock(create=mock.AsyncMock(side_effect=lambda **_: answer(fake_astream(chunks))))
        model.async_client.with_raw_response.create = mock.AsyncMock(side_effect=lambda **_: answer(raw))
        return model

    def test_sync_calls_hold_a_slot_until_they_end(self, model, line):
        assert model.invoke("go").content == "hi"
        assert line.calls == []

        stream = model.stream("go")
        assert next(stream).content == "hi"
        assert len(line.calls) == 1
        list(stream)
        assert line.calls == []

    async def test_async_calls_hold_a_slot_until_they_end(self, model, line):
        assert (await model.ainvoke("go")).content == "hi"
        assert line.calls == []

        stream = model.astream("go")
        assert (await anext(stream)).content == "hi"
        assert len(line.calls) == 1
        async for _ in stream:
            pass
        assert line.calls == []

    async def test_an_abandoned_stream_releases_its_slot(self, model, line):
        stream = model.astream("go")
        await anext(stream)

        await stream.aclose()
        async with asyncio.timeout(5):
            while line.calls:
                await asyncio.sleep(0)

    async def test_the_wait_does_not_count_toward_the_stream_timeout(self, model, line):
        model.stream_chunk_timeout = 0.05
        async with ModelCallSlot("vllm", 1).aheld():
            call = asyncio.create_task(anext(model.astream("go")))
            await asyncio.sleep(0.2)
            assert len(line.calls) == 2
            assert not call.done()

        assert (await call).content == "hi"
