from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from inspect import isclass
from typing import TYPE_CHECKING, Any

from django.conf import settings

from langchain_core.messages import AnyMessage  # noqa: TC002
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langgraph.checkpoint.redis.jsonplus_redis import JsonPlusRedisSerializer
from langgraph.graph.message import add_messages
from pydantic import BaseModel

from core.checkpoint_types import registered_checkpoint_types

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver

logger = logging.getLogger("daiv.checkpointer")

# ``_DeltaSnapshot`` wraps a full channel value when ``DeltaChannel`` writes a periodic
# snapshot into ``channel_values`` (see ``aresolve_thread_messages`` and the lossy-legacy
# unwrap in ``_unwrap_delta_snapshot``). It is a beta langgraph type; import defensively so
# a relocation can't break module import. ``langgraph-checkpoint-redis`` 0.5.2 now
# round-trips ``_DeltaSnapshot`` natively on both the encode path
# (``_preprocess_redis_json`` emits a ``{"__delta_snapshot__": True, "value": ...}`` marker)
# and the decode path (``_revive_if_needed`` reconstructs it from that marker), so the
# bespoke ``DAIVRedisSerializer`` overrides that existed to prevent Sentry DAIV-1S are gone
# (see the class docstring). This import is now only needed by ``_unwrap_delta_snapshot``,
# which unwraps a *live* ``_DeltaSnapshot`` a 0.5.2 read path hands back. With it ``None``
# (langgraph relocated the type) that helper degrades to its lossy-legacy heuristic, so a
# relocation log stays visible rather than silently misfiring.
try:
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
except ImportError:  # pragma: no cover - defensive against langgraph beta churn
    _DeltaSnapshot = None  # ty: ignore[invalid-assignment]
    logger.error(
        "langgraph._DeltaSnapshot is no longer importable from langgraph.checkpoint.serde.types; "
        "_unwrap_delta_snapshot will fall back to its lossy-legacy heuristic instead of unwrapping "
        "a live _DeltaSnapshot. Update the import path."
    )


class DAIVRedisSerializer(JsonPlusRedisSerializer):
    """Redis checkpoint serializer that round-trips DAIV domain pydantic models.

    The stock ``_default_handler`` encodes plain pydantic models from ``obj.__dict__``; this
    class overrides it to emit ``model_dump(mode="json")`` so nested models and types serialise
    cleanly (the agent stores a :class:`~codebase.base.MergeRequest` in ``GitState.merge_request``).
    LangChain objects (messages) carry ``to_json`` and keep flowing through the parent's safe path
    untouched.

    ``set`` no longer needs an override here. A checkpointed ``set`` (e.g.
    ``loaded_tool_names``) was silently nulled by older ``JsonPlusRedisSerializer`` revivers;
    ``langgraph-checkpoint-redis`` reconstructs it upstream in ``_revive_if_needed``, so the
    bespoke ``_reviver`` this class used to carry is gone. ``tests/unit_tests/core/test_checkpointer.py``
    guards the round-trip (mechanism detailed there) so a downgrade or upstream regression fails
    loudly rather than nulling production sets.

    ``_DeltaSnapshot`` no longer needs an override here. deepagents >= 0.6 stores ``messages``
    in a langgraph ``DeltaChannel`` whose periodic snapshot blob is a ``_DeltaSnapshot``
    NamedTuple living in ``channel_values``. The stock redis serializer used to have no
    ``_DeltaSnapshot`` support -- it treated the NamedTuple as a plain tuple, orjson emitted a
    bare JSON array ``[value]``, and the read path returned a nested list ``[[msg, ...]]`` with
    the wrapper lost, which later made ``convert_to_messages([[msg, ...]])`` raise
    ``NotImplementedError: Message as a sequence must be (role string, template)`` (Sentry
    DAIV-1S). This class used to carry bespoke ``_preprocess_interrupts`` / ``_revive_if_needed``
    overrides that round-tripped ``_DeltaSnapshot`` through an ``lc:2`` constructor envelope.
    ``langgraph-checkpoint-redis`` 0.5.2 fixed that upstream: ``_preprocess_redis_json`` now
    emits a ``{"__delta_snapshot__": True, "value": ...}`` marker and ``_revive_if_needed``
    reconstructs it, so the overrides (and the ``_DELTA_SNAPSHOT_ID`` / ``_is_delta_snapshot_envelope``
    machinery they needed) are gone -- the stock encode/decode paths round-trip it losslessly.
    ``_unwrap_delta_snapshot`` still unwraps a *live* ``_DeltaSnapshot`` on the messages read
    path, and tolerates the lossy legacy form from checkpoints written before the 0.5.2 fix.

    On the happy path decode round-trips: the redis read path (``_revive_if_needed``)
    reconstructs the ``lc:2`` envelope for any importable class by delegating to the base
    reviver (``_reviver`` → ``_revive_lc2``). But that reviver can fall back to returning the raw
    envelope ``dict`` on a reconstruction failure -- so if a model's schema drifts across a
    deploy (a field renamed/required/retyped, or the class relocated), a checkpointed model
    silently comes back as a ``dict`` with no log. Consumers must therefore not assume the
    revived value is the model: ``merge_request`` reads all go through
    ``automation.agent.git_state.checkpointed_merge_request``, which rejects a degraded value
    rather than letting an ``AttributeError`` surface far downstream. ``__init__`` passes the types
    apps registered with :func:`core.checkpoint_types.register_checkpoint_type` (``MergeRequest``,
    from ``AutomationConfig.ready()``) as ``allowed_json_modules``: in
    ``langgraph-checkpoint-redis`` 0.5.2 the read path consults it for real -- a class not on
    the allowlist (and not a known-safe LangGraph/LangChain type) is refused by
    ``_check_allowed_json_modules`` and revives to the raw ``dict`` with a warning, so the
    allowlist is now a runtime gate, not just the documented decode gate it was in 0.5.1.

    An exception a node raises (a failed publish's ``GitPushStaleError``) is checkpointed as LangGraph's ``ERROR``
    pending write. The stock encoder wraps it in an ``lc:2`` envelope that never revives (LangGraph refuses to rebuild
    exceptions) and, being off the allowlist, logs a warning each time a read loads that write, which the ``messages``
    history replay does on every transcript read. This class stores ``repr(exc)`` instead, as LangGraph's msgpack
    encoder does, and quietly revives the envelopes written before that to ``None``.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("allowed_json_modules", registered_checkpoint_types())
        super().__init__(**kwargs)

    def _reviver(self, value: dict[str, Any]) -> Any:
        if _is_exception_envelope(value):
            return None
        return super()._reviver(value)

    def _default_handler(self, obj: Any) -> Any:
        if isinstance(obj, BaseException):
            return repr(obj)
        # Intercept plain pydantic models (those without ``to_json``) and encode them
        # via ``model_dump(mode="json")`` rather than the stock ``__dict__`` path, so
        # nested models and types serialise cleanly. LangChain messages are pydantic
        # too but carry ``to_json``, so the guard yields them to the parent's safe path.
        if isinstance(obj, BaseModel) and not hasattr(obj, "to_json"):
            cls = type(obj)
            return {
                "lc": 2,
                "type": "constructor",
                # Module kept dotted (not split into parts) so it matches the
                # class-based allowlist entry ``(cls.__module__, cls.__name__)`` and
                # the reviver imports it cleanly.
                "id": [cls.__module__, cls.__name__],
                "kwargs": obj.model_dump(mode="json"),
            }
        return super()._default_handler(obj)


def _is_exception_envelope(value: dict[str, Any]) -> bool:
    """Whether ``value`` is the ``lc:2`` envelope the stock encoder wrote for a checkpointed exception."""
    id_ = value.get("id")
    if value.get("lc") != 2 or not isinstance(id_, list) or len(id_) < 2 or not all(isinstance(p, str) for p in id_):
        return False
    *module, name = id_
    # Looked up, not imported: importing what a checkpoint names is the allowlist's call.
    cls = getattr(sys.modules.get(".".join(module)), name, None)
    return isclass(cls) and issubclass(cls, BaseException)


@asynccontextmanager
async def open_checkpointer() -> AsyncGenerator[AsyncRedisSaver]:
    """Yield a configured AsyncRedisSaver using project settings.

    Single source of truth for the Redis connection + TTL. The default serializer is
    swapped for :class:`DAIVRedisSerializer` so domain pydantic models in agent state
    survive the checkpoint round-trip.
    """
    async with AsyncRedisSaver.from_conn_string(
        settings.DJANGO_REDIS_CHECKPOINT_URL, ttl={"default_ttl": settings.DJANGO_REDIS_CHECKPOINT_TTL_MINUTES}
    ) as cp:
        cp.serde = DAIVRedisSerializer()
        yield cp


def _unwrap_delta_snapshot(value: Any) -> Any:
    """Unwrap a ``DeltaChannel`` snapshot to its stored value; pass anything else through.

    Two encodings are unwrapped:

    * A live ``_DeltaSnapshot`` NamedTuple -- what the stock ``langgraph-checkpoint-redis``
      0.5.2 serializer round-trips (``_preprocess_redis_json`` / ``_revive_if_needed`` reconstruct
      it from the ``__delta_snapshot__`` marker) for checkpoints written after 0.5.2 -- yields
      its ``.value``.
    * The *lossy legacy* form from a checkpoint written BEFORE that fix: the stock serializer emitted
      the single-field NamedTuple as a bare JSON array ``[value]``, so a ``messages`` snapshot comes
      back doubly-nested as ``[[msg, ...]]`` with the wrapper lost. Such checkpoints still live in
      Redis until their TTL expires, so reading one (e.g. rendering an old session in the dashboard)
      must unwrap the inner list rather than feed ``[[msg, ...]]`` to ``add_messages`` -- which unpacks
      the inner list as ``(role, template)`` and raises ``NotImplementedError: Message as a sequence
      must be (role string, template)`` (Sentry DAIV-1S / DAIV-1T).

    The lossy heuristic (length-1 list whose sole element is a list) is unambiguous for the ``messages``
    channel this helper serves: a genuine messages list holds messages (objects or ``lc`` envelope
    dicts), never lists, so it never misfires -- and a lossy empty snapshot ``[[]]`` correctly unwraps
    to ``[]``. A genuine list is returned unchanged (identity preserved) so the inline fast-path caller
    can keep returning it as-is.
    """
    if _DeltaSnapshot is not None and isinstance(value, _DeltaSnapshot):
        return value.value
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], list):
        return value[0]
    return value


async def aresolve_thread_messages(
    cp: BaseCheckpointSaver, config: RunnableConfig, channel_values: dict[str, Any]
) -> list[AnyMessage]:
    """Return a thread's full ``messages`` list, reconstructing ``DeltaChannel`` state.

    deepagents >= 0.6 declares the agent's ``messages`` key as langgraph's (beta)
    ``DeltaChannel``. Its ``checkpoint()`` returns a sentinel on non-snapshot supersteps,
    so ``messages`` is **absent** from the checkpoint's ``channel_values`` on essentially
    every finished chat (snapshots only land every ~50 message updates). The accumulated
    list must instead be replayed from ancestor writes via the
    ``aget_delta_channel_history`` contract. ``langgraph-checkpoint-redis`` 0.5.1 does not
    reconstruct delta channels inside ``aget_tuple`` (by design — that is what keeps the
    checkpoint O(N)), so a raw ``channel_values["messages"]`` read comes back empty and
    the transcript renders blank on reload.

    Resolution order:

    * ``messages`` resolves to a list in ``channel_values`` (a plain inline list from
      deepagents < 0.6 ``add_messages``, or a ``_DeltaSnapshot`` wrapping one) — return it.
    * otherwise (absent on a non-snapshot delta step) — replay ``seed + writes`` from the
      delta history.

    The replay folds writes through the public ``add_messages`` reducer. deepagents' own
    ``_messages_delta_reducer`` is ``add_messages`` semantics (id-dedup, ``RemoveMessage``
    tombstones, ``REMOVE_ALL_MESSAGES`` reset) minus per-chunk coercion — and only full
    messages are ever checkpointed — so the reconstruction is identical without importing
    that internal symbol. Returns ``[]`` when nothing is recoverable.
    """
    raw = _unwrap_delta_snapshot(channel_values.get("messages"))
    if isinstance(raw, list):
        return raw

    # ``channel_values`` is passed in (already fetched by the caller) so the inline path
    # above serves legacy threads without a walk; only the delta path pays for the history
    # replay, which re-reads the latest tuple internally to seed its parent-chain walk.
    history = await cp.aget_delta_channel_history(config=config, channels=["messages"])
    entry = history.get("messages") or {}
    seed = _unwrap_delta_snapshot(entry.get("seed"))
    messages: list[AnyMessage] = list(seed) if isinstance(seed, list) else []
    # PendingWrite is ``(task_id, channel, value)``; fold each channel write oldest-to-newest.
    for write in entry.get("writes") or []:
        messages = add_messages(messages, write[2])
    return messages


async def aread_thread_values(cp: BaseCheckpointSaver, thread_id: str) -> dict[str, Any] | None:
    """The thread's latest channel values with ``messages`` resolved (see :func:`aresolve_thread_messages`), or
    ``None`` when it has no checkpoint: never written, or expired."""
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    checkpoint = await cp.aget_tuple(config)
    if checkpoint is None:
        return None
    channel_values = (checkpoint.checkpoint or {}).get("channel_values", {})
    return {**channel_values, "messages": await aresolve_thread_messages(cp, config, channel_values)}
