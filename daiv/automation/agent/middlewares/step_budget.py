from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage
from langgraph.config import get_config

from automation.agent.chat_models import no_tool_calls_choice
from automation.agent.middlewares.reminders import call_with_reminder

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult
    from langchain_core.runnables import RunnableConfig
    from langgraph.pregel import Pregel

logger = logging.getLogger("daiv.agent")

MODEL_AND_TOOLS_STEPS = 2

WARN_REMAINING_TURNS = 20
FINALIZE_REMAINING_TURNS = 8

BUDGET_WARNING = (
    "<system-reminder>"
    "Step budget: roughly {turns} tool-call turns remain before this run is hard-stopped. "
    "Prioritize completing the core task. If your change is already implemented and the directly "
    "relevant verification has passed, finalize your answer now — skip optional polish, repeated "
    "test-suite runs, and investigations of pre-existing issues."
    "</system-reminder>"
)

BUDGET_FINALIZE = (
    "<system-reminder>"
    "Step budget exhausted: at most {turns} tool-call turns remain before this run is hard-stopped "
    "and all unsaved work is lost. Stop calling tools unless strictly necessary to persist your work, "
    "and produce your final answer NOW."
    "</system-reminder>"
)

BUDGET_FINAL_REPORT = (
    "<system-reminder>"
    "Step budget exhausted: this is your last reply and you cannot call tools in it. Write your final report now "
    "from what you have already established, in the format you were given. If you have found nothing so far, do not "
    "report a clean result, because your check is incomplete: reply "
    "`ERROR: stopped at the step limit before finishing.`"
    "</system-reminder>"
)

INCOMPLETE_REPORT_NOTICE = "INCOMPLETE: stopped at the step limit before finishing."

type Band = Literal["warn", "finalize", "final_report"]


@dataclass
class RunBudget:
    """One run's consumption: the ``langgraph_step`` it started at and the bands already announced to it."""

    baseline_step: int | None = None
    sent_bands: set[Band] = field(default_factory=set)


def _hook_nodes(graph: Pregel[Any, Any, Any, Any], hook: str) -> int:
    return sum(name.endswith(f".{hook}") for name in graph.nodes)


class StepBudgetMiddleware(AgentMiddleware):
    """
    Warn the model when the run approaches the graph ``recursion_limit``.

    Without this, the model has zero visibility into its step budget: runs that hit the
    limit raise ``GraphRecursionError`` mid-flight, skipping every ``after_agent`` hook
    (patch capture) and discarding otherwise-finished work.

    Implemented entirely inside ``wrap_model_call`` so it adds no graph node (a
    ``before_model`` hook — e.g. ``ModelCallLimitMiddleware`` — would itself inflate the
    per-turn superstep cost it is trying to guard). Each band (warning, then finalize) is
    announced once, on the first call inside it, and the reminder is saved into the thread
    ahead of the reply it produced (see ``reminders``), so the model keeps seeing it without
    the request changing behind an answer it already gave.

    Budget is measured *per run*, not against the absolute ``langgraph_step``. LangGraph
    applies ``recursion_limit`` relative to the resume point (it sets
    ``stop = resume_step + recursion_limit + 1`` on every entry), so each invocation gets a
    fresh budget. The raw ``langgraph_step`` instead accumulates across every turn on a
    thread (and survives ``/clear``, which cannot reset LangGraph's internal step counter
    under the same ``thread_id``), so comparing it directly to ``recursion_limit`` would trip
    the reminder on the first model call of any long-lived thread. We therefore capture the
    step this run started at (lazily, on the first model call) and count consumption from
    there. ``create_daiv_agent`` binds per-run state (sandbox, checkpointer, context) into the
    middleware stack, so the agent — and this instance — is necessarily rebuilt per invocation;
    the baseline and the bands already sent thus reset each run without needing a graph node.
    A subagent is built once per run and serves parallel ``task`` calls, so both are kept per
    checkpoint namespace, which differs for each of them.

    The bands are measured in tool-call turns, from the graph shape ``bind`` reads off the built
    agent; until then no reminder is sent.

    ``final_report`` forbids tool calls on the last model call that fits the limit, so the run ends on
    a report of what it has instead of a ``GraphRecursionError``. The report starts with
    ``INCOMPLETE_REPORT_NOTICE``, which the code-review skill reads as a gap in coverage. The choice
    depends on the model serving the call, so register such an instance after ``ModelFallbackMiddleware``,
    and before ``TruncatedResponseMiddleware`` so that a retried last reply is sent without tools too.
    """

    def __init__(
        self,
        warn_remaining_turns: int = WARN_REMAINING_TURNS,
        finalize_remaining_turns: int = FINALIZE_REMAINING_TURNS,
        *,
        final_report: bool = False,
    ):
        super().__init__()
        self.warn_remaining_turns = warn_remaining_turns
        self.finalize_remaining_turns = finalize_remaining_turns
        self.final_report = final_report
        self.steps_per_turn: int | None = None
        self.setup_steps = 0
        self._budgets: defaultdict[str, RunBudget] = defaultdict(RunBudget)

    def bind(self, graph: Pregel[Any, Any, Any, Any]) -> None:
        """Read the turn cost from ``graph``: a turn runs the model and tools nodes plus every ``before_model`` and
        ``after_model`` hook node, and each run first spends a superstep on every ``before_agent`` hook node."""
        per_turn_hooks = _hook_nodes(graph, "before_model") + _hook_nodes(graph, "after_model")
        self.steps_per_turn = MODEL_AND_TOOLS_STEPS + per_turn_hooks
        self.setup_steps = _hook_nodes(graph, "before_agent")

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        reminder = self._budget_reminder()
        if reminder is None:
            return await handler(request)
        band, text = reminder
        if band == "final_report":
            request = request.override(tool_choice=no_tool_calls_choice(request.model))
        response = await call_with_reminder(request, handler, text, kind="step_budget")
        self._budget(get_config()).sent_bands.add(band)
        return self._marked_incomplete(response) if band == "final_report" else response

    @staticmethod
    def _marked_incomplete(response: ModelResponse) -> ModelResponse:
        """``response`` with its report marked incomplete; an empty or ``ERROR:`` one already reads as a failure."""
        reply = response.result[-1]
        if not isinstance(reply, AIMessage) or reply.tool_calls:
            return response
        report = reply.text.strip()
        if not report or report.startswith("ERROR:"):
            return response
        marked = reply.model_copy(update={"content": f"{INCOMPLETE_REPORT_NOTICE}\n\n{report}"})
        return replace(response, result=[*response.result[:-1], marked])

    def _budget(self, config: RunnableConfig) -> RunBudget:
        """The budget of the run ``config`` belongs to; its namespace is the model node's without the node itself."""
        namespace = config.get("metadata", {}).get("langgraph_checkpoint_ns", "")
        return self._budgets[namespace.rpartition("|")[0]]

    def _budget_reminder(self) -> tuple[Band, str] | None:
        """The band this superstep is in and its reminder, or ``None`` when far from the limit or already sent."""
        config = get_config()
        limit = config.get("recursion_limit")
        step = config.get("metadata", {}).get("langgraph_step")
        if not limit or step is None:
            return None

        # Anchor the budget to where THIS run started (see class docstring): the first model
        # call records the baseline, and remaining is measured from supersteps consumed since.
        run = self._budget(config)
        if run.baseline_step is None:
            run.baseline_step = step
            if self.steps_per_turn is None:
                logger.error("StepBudgetMiddleware was never bound to its graph; this run gets no budget reminders.")
        if self.steps_per_turn is None:
            return None
        consumed = step - run.baseline_step
        if consumed < 0:
            # langgraph_step below the captured baseline means the per-run-rebuild invariant this
            # relies on has broken (see class docstring). Clamp so the budget reads as full rather
            # than reporting nonsense, and surface the anomaly instead of failing silently.
            logger.warning(
                "langgraph_step=%d is below the captured baseline=%d; treating run budget as full.",
                step,
                run.baseline_step,
            )
            consumed = 0

        remaining = limit - consumed
        # Tool rounds that still run: the setup steps before the baseline count against the limit, and they
        # cancel exactly with where the tools node falls inside a turn.
        turns = (remaining - self.setup_steps) // self.steps_per_turn
        budget = (limit - self.setup_steps) // self.steps_per_turn
        band: Band
        if self.final_report and turns <= 1:
            band, template = "final_report", BUDGET_FINAL_REPORT
        elif turns <= min(self.finalize_remaining_turns, budget // 4):
            band, template = "finalize", BUDGET_FINALIZE
        elif turns <= min(self.warn_remaining_turns, budget // 2):
            band, template = "warn", BUDGET_WARNING
        else:
            return None
        if band in run.sent_bands:
            return None

        logger.info(
            "Run has consumed %d of %d supersteps (%d remaining, %d per turn); injecting %s budget reminder.",
            consumed,
            limit,
            remaining,
            self.steps_per_turn,
            band,
        )
        return band, template.format(turns=max(turns, 0))
