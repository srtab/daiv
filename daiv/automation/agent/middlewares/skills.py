from __future__ import annotations

import logging
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, cast, override

from django.utils import translation
from django.utils.translation import gettext as _

from deepagents.middleware.skills import SkillMetadata, SkillsState
from deepagents.middleware.skills import SkillsMiddleware as DeepAgentsSkillsMiddleware
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import PrivateStateAttr
from langchain.tools import ToolRuntime, tool  # noqa: TC002
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.prompts import PromptTemplate
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime  # noqa: TC002
from langgraph.types import Command
from plugins.runs import PLUGINS_PATH
from skills.constants import SKILLS_PATH
from skills.models import SkillInvocation
from skills.services import record_invocation

from automation.agent.configured_models import ConfiguredModels
from automation.agent.constants import SKILLS_TOOL_NAME
from automation.agent.context import RuntimeCtx, message_language  # noqa: TC001
from automation.agent.memory_marks import SkillMarks, leave_out_of_memory
from automation.agent.middlewares.file_system import WRITE_TOOL_NAMES
from automation.agent.middlewares.summarization import COMPACTION_WINDOW_FRACTION
from automation.agent.plugin_skills import PluginSkills
from automation.agent.sent_prompt import Fact, LinesFact, Mention
from automation.agent.synthetic import is_person_message
from automation.agent.usage_tracking import chat_model_name, resolve_context_window
from automation.agent.utils import extract_body_from_frontmatter, extract_text_content, streamed_assistant_message
from core.model_choice import EMPTY_CHOICE, parse_model_choice
from slash_commands.parser import parse_slash_command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from langchain.agents.middleware import ModelRequest, ModelResponse
    from langchain.agents.middleware.types import ModelCallResult, ToolCallRequest
    from langchain.chat_models import BaseChatModel
    from langchain_core.runnables import RunnableConfig
    from langchain_core.tools import BaseTool
    from skills.bundle import SkillText
    from skills.catalog import CatalogSkill

    from core.model_choice import ModelChoice


logger = logging.getLogger("daiv.tools")

SKILL_ARGUMENTS_PLACEHOLDER = "$ARGUMENTS"
SKILL_MODE_READ_ONLY = "read-only"


def _keep_read_only(old: str | None, new: str | None) -> str | None:
    """Read-only mode lasts until cleared (``None``): another skill's mode, even one set in the same turn, keeps it."""
    return old if old == SKILL_MODE_READ_ONLY and new is not None else new


def _last_write_wins(old: str | None, new: str | None) -> str | None:
    """Parallel skill calls each write the model and level in one step; without a reducer LangGraph rejects the
    second write."""
    return new


def _estimated_request_tokens(request: ModelRequest) -> int:
    """``request``'s size: the latest call's measured prompt and reply, which count everything the stack adds, plus the
    messages since; an approximate count of the whole request before any call reports usage."""
    for index in range(len(request.messages) - 1, -1, -1):
        message = request.messages[index]
        if isinstance(message, AIMessage) and (usage := message.usage_metadata):
            since = count_tokens_approximately(request.messages[index + 1 :])
            return usage["input_tokens"] + usage["output_tokens"] + since
    counted = [request.system_message, *request.messages] if request.system_message else request.messages
    return count_tokens_approximately(counted, tools=request.tools)


class DAIVSkillsState(SkillsState):
    """Extended skills state that tracks the active skill's mode, model and thinking level."""

    active_skill_mode: NotRequired[Annotated[str | None, PrivateStateAttr, _keep_read_only]]
    active_skill_model: NotRequired[Annotated[str | None, PrivateStateAttr, _last_write_wins]]
    active_skill_thinking_level: NotRequired[Annotated[str | None, PrivateStateAttr, _last_write_wins]]


ACTIVE_SKILL_KEYS = ("active_skill_mode", "active_skill_model", "active_skill_thinking_level")


class SkillModelMiddleware(AgentMiddleware):
    """Serves a call on ``run_model`` on the active skill's model and thinking level (``active_skill_model`` and
    ``active_skill_thinking_level``, see ``SkillsMiddleware``); a level alone runs the run's model at that level.

    Registered right inside ``ModelFallbackMiddleware``, so the middlewares inside it (deferred tools, the context
    meter, prompt caching) see the model that serves the call. A fallback model's call passes through, and
    ``run_model`` serves a call the skill model fails and the rest of that skill invocation, at the run's level, so the
    chain is skill model, run model, fallbacks. A later invocation of the skill skips the failed model and level and
    runs the next model in line at the skill's level. The run's model also keeps any call whose request would not
    fit the skill model's window, since compaction is tuned to it.
    """

    def __init__(self, configured_models: ConfiguredModels, *, run_model: BaseChatModel) -> None:
        super().__init__()
        self._models = configured_models
        self._run_model = run_model

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelCallResult:
        if (skill := self._skill_model(request)) is None:
            return await handler(request)
        spec, level, skill_model = skill
        try:
            return await handler(request.override(model=skill_model))
        except GraphBubbleUp:
            raise
        except Exception as error:
            # Safe to continue: the run's model serves this call and the rest of this skill invocation.
            self._models.call_failed(spec, level, error)
        return await handler(request)

    def _skill_model(self, request: ModelRequest) -> tuple[str, str, BaseChatModel] | None:
        """The active skill's spec, level and model for ``request``, or ``None`` to keep ``request.model``: a fallback
        model's call, no skill model or level, one that cannot be built or failed a call, or a request that does not
        fit its window."""
        if request.model is not self._run_model:
            return None
        level = request.state.get("active_skill_thinking_level") or ""
        if not (spec := request.state.get("active_skill_model") or (level and self._models.run_spec)):
            return None
        if (model := self._models.build(spec, level)) is None:
            return None
        return (spec, level, model) if self._fits_context_window(request, model, spec) else None

    def _fits_context_window(self, request: ModelRequest, model: BaseChatModel, spec: str) -> bool:
        window = resolve_context_window(model, chat_model_name(model))
        if window is None:
            return True
        run_window = resolve_context_window(request.model, chat_model_name(request.model))
        if run_window is not None and window.tokens >= run_window.tokens:
            return True
        if _estimated_request_tokens(request) <= window.tokens * COMPACTION_WINDOW_FRACTION:
            return True
        logger.info("[%s] Context exceeds skill model '%s' window; the run's model serves this call", self.name, spec)
        return False


SKILLS_TOOL_DESCRIPTION = """Execute a skill within the main conversation.

Usage notes:
  - Use this tool with the skill name and optional arguments
  - If the skill does not exist, the tool will return an error.
  - Only use skills listed in <available_skills>.

Examples:
  - `skill: "pdf"` - invoke the pdf skill
  - `skill: "code-review", skill_args: ["my-branch"]` - invoke with arguments
"""

SKILLS_SYSTEM_PROMPT = f"""\
## Skills

**When to Use Skills:**
- When users ask you to perform tasks, check if any of the available skills below can help complete the task more effectively. Skills provide specialized capabilities and domain knowledge.
- When users ask you to run a "slash command" or reference "/" (e.g., "/security-audit", "/code-review"), they are referring to a skill. Use the `{SKILLS_TOOL_NAME}` tool to invoke the corresponding skill.

<example>
  User: "run /code-review"
  Assistant: [Calls `{SKILLS_TOOL_NAME}` tool with skill name: "code-review"]
  ...
</example>
<example>
  User: "Plan to fix issue #42."
  Assistant: [Calls `{SKILLS_TOOL_NAME}` tool with skill name: "plan"]
  ...
</example>

**Important:**
- When a skill in <available_skills> matches the request, call the `{SKILLS_TOOL_NAME}` tool before other work on it. Naming a skill in text without calling the tool does nothing.
- Only use skills listed in <available_skills> below, but creation is possible
- Do not invoke a skill that is already running.

**Skill assets:** Each skill lives at `<location>/<skill-name>/` under one of the locations below. The bash working directory is the repository checkout, **not** the skill's root, so a SKILL.md reference to `scripts/foo.py` is `<location>/<skill-name>/scripts/foo.py` (per-repo skills resolve under their `.agents/skills` / `.claude/skills` / `.cursor/skills` source root, not under the bash CWD). Invoke by absolute path; do not probe the bash CWD for skill assets.

{{skills_locations}}{{skills_load_warnings}}

{{skills_list}}"""  # noqa: E501


PLUGIN_SKILLS_LOCATION = (
    f"**Plugin Skills**, named `<plugin>:<skill>`: `{PLUGINS_PATH}/<plugin>/`, read-only. "
    f"The `{SKILLS_TOOL_NAME}` tool's result gives each one's root."
)

UNLISTED_SKILLS_NOTE = (
    "Some plugin skills are left out of <available_skills>, for users alone to start. When the user's message "
    f"invokes a `/<plugin>:<skill>` that is not listed, call the `{SKILLS_TOOL_NAME}` tool with that name anyway; "
    "never invoke an unlisted skill on your own."
)

AVAILABLE_SKILLS_TEMPLATE = PromptTemplate.from_template(
    """<available_skills>
  {{#skills_list}}
  <skill>
    <name>{{name}}</name>
    <description>{{description}}</description>
  </skill>
  {{/skills_list}}
</available_skills>""",
    template_format="mustache",
)


class SkillMarksMiddleware(AgentMiddleware):
    """Marks a subagent's results that hold a skill, as ``SkillsMiddleware`` does the main agent's. It sits inside the
    filesystem middleware, which saves a long result by its mark."""

    def __init__(self, skill_text: SkillText | None = None) -> None:
        super().__init__()
        self._marks = SkillMarks(skill_text)

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
    ) -> ToolMessage | Command:
        result = await handler(request)
        await self._marks.amark(request.tool_call, result)
        return result


class SkillsMiddleware(DeepAgentsSkillsMiddleware):
    """
    Middleware that loads, at every run, the metadata of the skills in the workspace: the run's own, which the workspace
    placed in ``/workspace/skills``, and the repository's. ``provisioning_errors`` is what the workspace left out.

    It marks the results that hold a skill (``SkillMarks``), given ``skill_text``, so that repository memory leaves them
    out.

    An invoked skill sets ``active_skill_model``, the model spec (``slug:model``), and ``active_skill_thinking_level``
    its calls run at until the user's next follow-up: each its ``configured_models`` entry's, or, for a personal skill,
    the one set on its page; else the ``metadata.model`` / ``metadata.thinking_level`` of a skill DAIV placed (see
    ``ConfiguredModels.skill_choice``); ``None`` when unset or, for the model, when it cannot be built. A repository's
    skill files come from the branch the run works on, which anyone who opens a merge request controls, so their
    ``metadata.model`` and ``metadata.thinking_level`` are ignored. ``SkillModelMiddleware`` serves the calls on them.

    ``plugin_skills`` are added to the loaded skills wherever these are read, over one of the same name, and stay out of
    the state.
    """

    state_schema = DAIVSkillsState
    # DAIV never sets ``pinned_skills``, so the inherited hook is a no-op that costs a superstep every turn.
    before_model = AgentMiddleware.before_model
    abefore_model = AgentMiddleware.abefore_model

    def __init__(
        self,
        *args,
        skill_text: SkillText | None = None,
        provisioning_errors: Sequence[str] = (),
        configured_models: ConfiguredModels | None = None,
        plugin_skills: PluginSkills | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._plugin_skills = PluginSkills() if plugin_skills is None else plugin_skills
        self._models = configured_models or ConfiguredModels("skill")
        self.system_prompt_template = SKILLS_SYSTEM_PROMPT
        self.tools = [self._skill_tool_generator()]
        self._marks = SkillMarks(skill_text)
        self._provisioning_errors = tuple(provisioning_errors)

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(
        self, state: DAIVSkillsState, runtime: Runtime[RuntimeCtx], config: RunnableConfig
    ) -> dict[str, Any]:  # ty: ignore[incompatible-method-override]
        """Load the skills' metadata anew: the checkpoint's may be another person's, or name skills that are gone. Then
        end a run that is asked for Disabled skills alone, once the repository turns out to have none of their names."""
        active = {key: state[key] for key in ACTIVE_SKILL_KEYS if state.get(key) is not None}
        clear_skill_state = bool(active) and self._has_user_followup(state["messages"])
        if clear_skill_state:
            logger.info("[%s] Clearing active skill state %s on user follow-up", self.name, active)

        loaded = await super().abefore_agent(
            cast("DAIVSkillsState", {**state, "skills_metadata": None}),
            runtime,  # ty: ignore[invalid-argument-type]
            config,
        )
        errors = [*(loaded or {}).get("skills_load_errors", []), *self._provisioning_errors]
        skills_update = {**(loaded or {}), "skills_load_errors": list(dict.fromkeys(errors))}

        if clear_skill_state:
            skills_update |= dict.fromkeys(ACTIVE_SKILL_KEYS)

        loaded_names = {skill["name"] for skill in skills_update.get("skills_metadata") or []}  # ty: ignore[not-iterable]
        if disabled := self._only_disabled_skills(state["messages"], runtime.context, loaded_names):
            logger.info("[%s] Ending a run asked only for disabled skills: %s", self.name, list(disabled))
            with translation.override(message_language(runtime.context)):
                text = "\n\n".join(self._disabled_text(skill) for skill in disabled.values())
            reply = await streamed_assistant_message(text, config)
            leave_out_of_memory(reply)
            skills_update |= {"messages": [reply], "jump_to": "end"}

        return skills_update

    def _only_disabled_skills(
        self, messages: Sequence[AnyMessage], context: RuntimeCtx, loaded_names: Collection[str]
    ) -> dict[str, CatalogSkill]:
        """The Disabled skills the run's requests name, when every one of them asks for one and nothing else; else none.
        What follows the name is the skill's, up to another command."""
        requests = context.requests
        if requests is None:
            if not is_person_message(messages[-1]):
                return {}
            requests = (extract_text_content(messages[-1].content) or "",)
        disabled: dict[str, CatalogSkill] = {}
        for request in requests:
            command = parse_slash_command(request, context.bot_username)
            if command is None or not (text := request.strip()).startswith(command.raw):
                return {}
            if any(parse_slash_command(line, context.bot_username) for line in text.splitlines()[1:]):
                return {}
            name = command.command
            skill = context.skills.disabled(name)
            if skill is None or name in loaded_names or self._plugin_skills.get(name) is not None:
                return {}
            disabled[name] = skill
        return disabled

    @staticmethod
    def _disabled_text(skill: CatalogSkill) -> str:
        text = _("`/%(name)s` is disabled, so I didn’t run it.") % {"name": skill.name}
        if skill.is_personal:
            return text
        remedy = _("An admin can turn it on again.")
        return f"{text} {remedy}"

    @override
    def _format_skills_locations(self) -> str:
        locations = super()._format_skills_locations()
        return f"{locations}\n{PLUGIN_SKILLS_LOCATION}" if self._plugin_skills else locations

    @override
    def _format_skills_load_warnings(self, errors: list[str]) -> str:
        return super()._format_skills_load_warnings([*self._plugin_skills.warnings, *errors])

    @override
    def _format_skills_list(self, skills: list[SkillMetadata]) -> str:
        """
        Format the skills list for the system prompt.

        Args:
            skills: The list of skills.

        Returns:
            The formatted skills list.
        """
        listed = self._list_skills(self._plugin_skills.listed_with(skills))
        return f"{listed}\n\n{UNLISTED_SKILLS_NOTE}" if self._plugin_skills.has_unlisted else listed

    def _list_skills(self, skills: list[SkillMetadata]) -> str:
        if not skills:
            paths = [f"{source_path}" for source_path in self.sources]
            return f"(No skills available yet. You can create skills in {' or '.join(paths)})"

        return AVAILABLE_SKILLS_TEMPLATE.format(skills_list=skills)

    def _skill_lines(self, state: Mapping[str, Any]) -> list[str]:
        skills = self._plugin_skills.listed_with(state.get("skills_metadata") or [])
        return [f"{skill['name']}: {' '.join(skill['description'].split())}" for skill in skills]

    def prompt_mentions(self, state: Mapping[str, Any]) -> list[Mention]:
        warnings = [*self._plugin_skills.warnings, *(state.get("skills_load_errors") or [])]
        return [Mention.of(line) for line in (*self._skill_lines(state), *warnings)]

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        lines = "\n".join(self._skill_lines(request.state))
        plugins = PLUGIN_SKILLS_LOCATION if self._plugin_skills else ""
        if self._plugin_skills.has_unlisted:
            plugins = f"{plugins}\n\n{UNLISTED_SKILLS_NOTE}"
        warnings = self._format_skills_load_warnings(request.state.get("skills_load_errors") or []).strip()
        return [
            LinesFact(key="skills", value=lines, statement="The list of available skills"),
            Fact(key="plugin_skills", value=plugins, statement=plugins or "This run has no plugin skills."),
            Fact(key="skill_warnings", value=warnings, statement=warnings or "Every skill loaded without a warning."),
        ]

    @override
    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
    ) -> ToolMessage | Command:
        """Refuse write-tool execution when the active skill declares read-only mode, and mark what memory leaves out.

        Enforced at the tool layer rather than by stripping tools from the model request,
        so the cached prompt prefix (which includes the tool list) stays stable across
        skill activation and skill exit. Filtering at request-time invalidates the
        Anthropic prompt cache and forces a full prefix re-create on the next call.
        """
        if request.tool_call["name"] in WRITE_TOOL_NAMES and (
            request.state.get("active_skill_mode") == SKILL_MODE_READ_ONLY
            or self._calls_read_only_skill_this_turn(request.state)
        ):
            return ToolMessage(
                content=(
                    f"Refused: tool '{request.tool_call['name']}' is unavailable while a read-only skill is active. "
                    "Read-only skills must not modify files. Wait for the user's follow-up before writing."
                ),
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        result = await handler(request)
        await self._marks.amark(request.tool_call, result)
        return result

    def _calls_read_only_skill_this_turn(self, state: dict) -> bool:
        """Whether the turn being executed also calls a read-only skill.

        The skill tool's mode update lands only after every call of the turn has run, so a write
        called beside it still sees the previous ``active_skill_mode``.
        """
        last_ai = next((m for m in reversed(state.get("messages", [])) if isinstance(m, AIMessage)), None)
        if last_ai is None:
            return False

        read_only_skills = {
            skill["name"]
            for skill in state.get("skills_metadata", [])
            if skill.get("metadata", {}).get("mode") == SKILL_MODE_READ_ONLY
            and self._plugin_skills.get(skill["name"]) is None
        }
        return any(
            call["name"] == SKILLS_TOOL_NAME and call["args"].get("skill") in read_only_skills
            for call in last_ai.tool_calls
        )

    @staticmethod
    def _has_user_followup(messages: list[AnyMessage]) -> bool:
        """Check if the user has sent a follow-up message after the agent replied while a skill was active.

        The pattern we look for (walking backwards from the end):
        1. The latest message is a HumanMessage (user follow-up)
        2. Before it, past any synthetic messages, there's an AIMessage (agent's plan/response) rather than
           another message a person wrote
        """
        if len(messages) < 2:
            return False

        if not isinstance(messages[-1], HumanMessage):
            return False

        # Walk backwards to find an AIMessage before this HumanMessage
        for i in range(len(messages) - 2, -1, -1):
            msg = messages[i]
            if isinstance(msg, AIMessage):
                return True
            if is_person_message(msg):
                # Hit another human message before finding an AI message — no agent response yet
                break

        return False

    def _file_choice(self, loaded_skill: SkillMetadata) -> ModelChoice:
        """The ``metadata`` model and thinking level of a skill DAIV placed, which live under ``SKILLS_PATH``."""
        metadata = loaded_skill.get("metadata", {})
        if not loaded_skill["path"].startswith(f"{SKILLS_PATH}/"):
            if metadata.keys() & {"model", "thinking_level"}:
                logger.info("[%s] Ignoring model metadata of repository skill '%s'", self.name, loaded_skill["name"])
            return EMPTY_CHOICE
        return parse_model_choice(
            metadata, source=f"skill '{loaded_skill['name']}' metadata", log_level=logging.WARNING
        )

    def _skill_tool_generator(self) -> BaseTool:
        """Generate a skill tool."""

        async def skill_tool(
            skill: Annotated[str, "The skill name. E.g. 'code-review' or 'web-research'"],
            # Not `ToolRuntime[RuntimeCtx]`: pydantic would walk all of `RuntimeCtx` on every agent build.
            runtime: ToolRuntime,
            skill_args: Annotated[str | None, "Optional arguments to pass to the skill."] = None,
        ) -> str | Command:
            """
            Tool to execute a skill.
            """
            available_skills = runtime.state["skills_metadata"]
            plugin_skill = self._plugin_skills.get(skill)

            if plugin_skill is not None:
                loaded_skill = plugin_skill.metadata
                skill_root = plugin_skill.root
                body, error = await plugin_skill.aload(self._backend, skill_args)
                if error:
                    return f"error: Failed to launch skill '{skill}': {error}."
            else:
                loaded_skill = next(
                    (skill_metadata for skill_metadata in available_skills if skill_metadata["name"] == skill), None
                )

                if loaded_skill is None:
                    available_skills_names = [
                        skill_metadata["name"] for skill_metadata in self._plugin_skills.listed_with(available_skills)
                    ]
                    available = f"Available skills: {', '.join(available_skills_names)}."
                    if (disabled := runtime.context.skills.disabled(skill)) is not None:  # ty: ignore[missing-attribute]
                        remedy = "They" if disabled.is_personal else "An admin"
                        return (
                            f"error: Skill '{skill}' is disabled, so it can't run. Tell the user that it is disabled. "
                            f"{remedy} can turn it on again on the Skills page. {available}"
                        )
                    return f"error: Skill '{skill}' not found. {available}"

                skill_root = str(Path(loaded_skill["path"]).parent)
                responses = await self._backend.adownload_files([loaded_skill["path"]])
                if responses[0].error:
                    return f"error: Failed to launch skill '{skill}': {responses[0].error}."

                body = extract_body_from_frontmatter(responses[0].content.decode("utf-8").strip())  # ty: ignore[missing-union-attribute]

                try:
                    # Positional args like $1, $2
                    for i, a in enumerate(shlex.split(skill_args or ""), start=1):
                        body = body.replace(f"${i}", a).replace(f"{SKILL_ARGUMENTS_PLACEHOLDER}[{i}]", a)
                except ValueError:
                    logger.warning(
                        "[%s] Failed to apply positional arguments, falling back to named arguments",
                        self.name,
                        exc_info=True,
                    )

                # Named args, only $ARGUMENTS supported
                if skill_args and (arg_str := skill_args.strip()):
                    body = (
                        body.replace(SKILL_ARGUMENTS_PLACEHOLDER, arg_str)
                        if SKILL_ARGUMENTS_PLACEHOLDER in body
                        else f"{body}\n\n{SKILL_ARGUMENTS_PLACEHOLDER}: {arg_str}"
                    )

            # Skill names can collide between the global tree and per-repo .agents/skills/,
            # so inject the resolved root for relative references inside SKILL.md.
            body = (
                f"<skill_root>{skill_root}</skill_root>\n"
                f"Relative paths in this skill resolve under the skill root above.\n\n{body}"
            )

            skill_mode = loaded_skill.get("metadata", {}).get("mode")
            placed = runtime.context.skills.placed(skill, loaded_skill["path"])  # ty: ignore[missing-attribute]
            own = self._models.entry(skill) if placed is None else placed.chosen(self._models.entries)
            on_page = EMPTY_CHOICE if plugin_skill is None else plugin_skill.choice
            choice = self._models.skill_choice(skill, on_page, own, self._file_choice(loaded_skill))
            update: dict = {
                "messages": [ToolMessage(content=body, tool_call_id=runtime.tool_call_id)],
                "active_skill_model": choice.model or None,
                "active_skill_thinking_level": choice.thinking_level or None,
            }
            if skill_mode:
                update["active_skill_mode"] = skill_mode

            await record_invocation(
                name=skill,
                skill_path=loaded_skill["path"],
                runtime=runtime,  # ty: ignore[invalid-argument-type]
                source=SkillInvocation.Source.PLUGIN if plugin_skill is not None else None,
                plugin_id=plugin_skill.plugin.plugin_id if plugin_skill is not None else None,
            )

            return Command(update=update)

        return tool(SKILLS_TOOL_NAME, description=SKILLS_TOOL_DESCRIPTION)(skill_tool)
