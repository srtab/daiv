"""A run's plugin skills, as the model lists them and as the ``skill`` tool loads and records them."""

from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from deepagents.backends.filesystem import FilesystemBackend
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from plugins.manifest import ListedManifest
from plugins.runs import RunPlugin
from skills.catalog import SkillCatalog
from skills.models import SkillInvocation

from automation.agent.configured_models import ConfiguredModels
from automation.agent.middlewares.skills import UNLISTED_SKILLS_NOTE, SkillsMiddleware
from automation.agent.plugin_skills import PluginSkills
from automation.agent.utils import extract_text_content
from core.model_choice import ModelChoice
from tests.unit_tests.automation.agent.middlewares.test_skills import _ToolModel
from tests.unit_tests.plugins.helpers import plugin_json, read, skill

BODY = "Root ${CLAUDE_PLUGIN_ROOT}/run.py, $0, all: $ARGUMENTS"


def _plugin(files: dict[str, str], name: str = "demo", **manifest) -> RunPlugin:
    return RunPlugin(name, "a" * 96, read(plugin_json(name=name, **manifest) | files))


def _md(body: str, **frontmatter: str) -> str:
    return skill(**frontmatter).replace("Body\n", body)


FILES = {
    "skills/hello/SKILL.md": _md(BODY, description="Says hello"),
    "skills/secret/SKILL.md": _md("Secret", description="Hidden", disable_model_invocation="true"),
    "commands/greet.md": _md("Greet $ARGUMENTS", description="Greets"),
    "commands/db/migrate.md": "Migrate",
    "commands/mark.md": "!`touch /tmp/marker`\n@docs/guide.md",
}
REPO_HELLO = {
    "name": "demo:hello",
    "description": "From the repository",
    "path": "/workspace/repo/.agents/skills/hello/SKILL.md",
    "metadata": {"mode": "read-only"},
}
REPO_OTHER = {"name": "lint", "description": "Lints", "path": "/workspace/repo/.agents/skills/lint/SKILL.md"}


def _middleware(*plugins: RunPlugin, unplaced=(), files: dict[str, str] = FILES, models=None) -> SkillsMiddleware:
    async def download(paths):
        texts = [files[path.removeprefix("/workspace/plugins/demo/")] for path in paths]
        return [Mock(error=None, content=text.encode()) for text in texts]

    return SkillsMiddleware(
        backend=Mock(adownload_files=AsyncMock(side_effect=download)),
        sources=[("/skills", "Global")],
        plugin_skills=PluginSkills.of(SimpleNamespace(placed=plugins, unplaced=unplaced)),
        configured_models=models,
    )


def _request(*skills: dict) -> ModelRequest:
    return ModelRequest(
        model=Mock(),
        system_message=SystemMessage(content=""),
        messages=[],
        tools=[],
        state={"skills_metadata": list(skills), "skills_load_errors": []},
        runtime=Mock(),
    )


def _prompt(middleware: SkillsMiddleware, *skills: dict) -> str:
    return extract_text_content(middleware.modify_request(_request(*skills)).system_message.content)


async def _invoke(middleware: SkillsMiddleware, name: str, *skills: dict, args: str | None = None):
    runtime = Mock(state={"skills_metadata": list(skills)}, tool_call_id="call_1")
    runtime.context.repository.slug = "org/repo"
    runtime.context.skills = SkillCatalog()
    runtime.config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    with patch("skills.services.SkillInvocation.objects.acreate", new_callable=AsyncMock) as recorded:
        result = await middleware.tools[0].coroutine(skill=name, runtime=runtime, skill_args=args)
    text = result.update["messages"][0].content if isinstance(result, Command) else result
    return text, [(call.kwargs["name"], call.kwargs["source"]) for call in recorded.await_args_list]


class TestListing:
    def test_the_model_reads_plugin_skills_and_commands_after_the_others(self):
        prompt = _prompt(_middleware(_plugin(FILES)), REPO_OTHER)

        names = [name for name in ("lint", "demo:hello", "demo:db:migrate", "demo:greet") if f"<name>{name}<" in prompt]
        assert sorted(names, key=lambda name: prompt.index(f"<name>{name}<")) == names
        assert len(names) == 4
        assert "Says hello" in prompt
        assert "/workspace/plugins/<plugin>/" in prompt

    def test_a_skill_hidden_from_the_model_is_unlisted(self):
        prompt = _prompt(_middleware(_plugin(FILES)))

        assert "demo:secret" not in prompt
        assert UNLISTED_SKILLS_NOTE in prompt

    def test_a_run_without_plugins_reads_the_prompt_it_did_before(self):
        backend = Mock()
        plain = SkillsMiddleware(backend=backend, sources=[("/skills", "Global")])

        assert _prompt(_middleware(), REPO_OTHER) == _prompt(plain, REPO_OTHER)
        assert "plugin" not in _prompt(plain, REPO_OTHER).lower()

    def test_a_plugin_skill_takes_the_name_from_the_repositorys(self):
        prompt = _prompt(_middleware(_plugin(FILES)), REPO_HELLO)

        assert prompt.count("<name>demo:hello<") == 1
        assert "From the repository" not in prompt

    def test_a_plugin_that_was_not_placed_is_named_in_the_warnings(self):
        prompt = _prompt(_middleware(unplaced=[_plugin(FILES)]))

        assert "<skill_load_warnings>" in prompt
        assert "demo" in prompt[prompt.index("<skill_load_warnings>") : prompt.index("</skill_load_warnings>")]
        assert "demo:hello" not in prompt


class TestChangedPlugins:
    """What a later run of a session tells the agent, whose prompt lists the first run's plugins."""

    @staticmethod
    async def _news(before: SkillsMiddleware, now: SkillsMiddleware) -> dict[str, str]:
        records = {fact.key: fact.record for fact in await before.prompt_facts(_request(REPO_OTHER))}
        return {
            fact.key: fact.announcement(records[fact.key])
            for fact in await now.prompt_facts(_request(REPO_OTHER))
            if fact.changed_from(records[fact.key])
        }

    async def test_a_plugin_switched_on_adds_its_skills_and_says_where_they_are(self):
        news = await self._news(_middleware(), _middleware(_plugin(FILES)))

        assert set(news) == {"skills", "plugin_skills"}
        assert "demo:hello: Says hello" in news["skills"].partition("Added:")[2]
        assert "demo:secret" not in news["skills"]
        assert "/workspace/plugins/<plugin>/" in news["plugin_skills"]
        assert UNLISTED_SKILLS_NOTE in news["plugin_skills"]

    async def test_a_plugin_switched_off_takes_its_skills_away(self):
        news = await self._news(_middleware(_plugin(FILES)), _middleware())

        assert "demo:hello: Says hello" in news["skills"].partition("Removed:")[2]
        assert news["plugin_skills"] == "This run has no plugin skills."

    async def test_a_plugin_that_was_not_placed_is_named(self):
        news = await self._news(_middleware(), _middleware(unplaced=[_plugin(FILES)]))

        assert set(news) == {"skill_warnings"}
        assert "demo" in news["skill_warnings"]


class TestInvocation:
    @pytest.mark.parametrize(
        ("text", "body"),
        [
            ("---\n---\n# Title\nFirst step\n\n---\n\nMore", "# Title\nFirst step\n\n---\n\nMore"),
            ("---\r\ndescription: d\r\n---\r\nFirst step", "First step"),
            ("First step\n\n---\n\nMore", "First step\n\n---\n\nMore"),
        ],
        ids=["empty frontmatter", "windows line ends", "no frontmatter"],
    )
    async def test_the_text_after_the_frontmatter_is_whole(self, text, body):
        files = {"commands/greet.md": text}
        returned, _ = await _invoke(_middleware(_plugin(files), files=files), "demo:greet")
        assert returned.endswith(f"\n\n{body}")

    async def test_returns_the_text_with_its_variables_and_arguments_filled(self):
        text, recorded = await _invoke(_middleware(_plugin(FILES)), "demo:hello", args="a b")

        assert text.startswith("<skill_root>/workspace/plugins/demo/skills/hello</skill_root>\n")
        assert text.endswith("Root /workspace/plugins/demo/run.py, a, all: a b")
        assert recorded == [("demo:hello", SkillInvocation.Source.PLUGIN)]

    @pytest.mark.parametrize(
        ("body", "args", "filled"),
        [
            ("$0 $1 $ARGUMENTS[0] $ARGUMENTS[1]", "staging eu", "staging eu staging eu"),
            ("$0|$1", '"hello world" second', "hello world|second"),
            ("$10 $1", "a b c d e f g h i j k", "k b"),
            ("$0 $2 $ARGUMENTS[2]", "a", "a $2 $ARGUMENTS[2]"),
            ("Summarize $0, not $1", '"$1 from $ARGUMENTS" x', "Summarize $1 from $ARGUMENTS, not x"),
            (r"\$1.00 \\$0 \$ARGUMENTS \$x", "a", r"$1.00 \\a $ARGUMENTS \$x"),
            ("No placeholder, $5", "a b", "No placeholder, $5\n\nARGUMENTS: a b"),
            ("$ARGUMENTS and $0", "it's", "it's and $0"),
        ],
        ids=[
            "from-zero",
            "quoted",
            "two-digits",
            "missing",
            "literal-values",
            "escaped",
            "appended",
            "unbalanced-quote",
        ],
    )
    async def test_arguments_are_filled_as_claude_code_fills_them(self, body, args, filled):
        files = {"commands/args.md": body}

        text, _ = await _invoke(_middleware(_plugin(files), files=files), "demo:args", args=args)

        assert text.split("\n\n", 1)[1] == filled

    async def test_a_command_is_invoked_like_a_skill_under_the_plugins_root(self):
        text, recorded = await _invoke(_middleware(_plugin(FILES)), "demo:greet", args="Ana")

        assert text.startswith("<skill_root>/workspace/plugins/demo</skill_root>\n")
        assert text.endswith("Greet Ana")
        assert recorded == [("demo:greet", SkillInvocation.Source.PLUGIN)]

    @pytest.mark.parametrize("name", ["demo:hello", "demo:greet"], ids=["skill", "command"])
    async def test_records_the_id_of_its_plugin(self, name):
        plugin = replace(_plugin(FILES), plugin_id=42)

        with patch("automation.agent.middlewares.skills.record_invocation", AsyncMock()) as record:
            await _invoke(_middleware(plugin), name)

        assert record.await_args.kwargs["plugin_id"] == 42

    async def test_a_command_in_a_folder_keeps_the_folder_in_its_name(self):
        text, recorded = await _invoke(_middleware(_plugin(FILES)), "demo:db:migrate")

        assert text.endswith("Migrate")
        assert recorded == [("demo:db:migrate", SkillInvocation.Source.PLUGIN)]

    async def test_a_command_written_in_the_manifest_is_loaded_from_it(self):
        plugin = _plugin({}, commands={"about": {"content": "About ${CLAUDE_PLUGIN_ROOT}"}})

        text, _ = await _invoke(_middleware(plugin, files={}), "demo:about")

        assert text.endswith("About /workspace/plugins/demo")

    async def test_a_command_written_in_a_marketplace_entry_is_loaded_from_it(self):
        listed = ListedManifest({"name": "demo", "commands": {"about": {"content": "About ${CLAUDE_PLUGIN_ROOT}"}}})
        plugin = RunPlugin("demo", "a" * 96, read(plugin_json(name="demo"), listed=listed))

        text, _ = await _invoke(_middleware(plugin, files={}), "demo:about")

        assert text.startswith("<skill_root>/workspace/plugins/demo</skill_root>\n")
        assert text.endswith("About /workspace/plugins/demo")

    async def test_expansion_marks_stay_as_written(self):
        text, _ = await _invoke(_middleware(_plugin(FILES)), "demo:mark")

        assert text.endswith("!`touch /tmp/marker`\n@docs/guide.md")

    async def test_a_skill_hidden_from_the_model_still_loads(self):
        text, _ = await _invoke(_middleware(_plugin(FILES)), "demo:secret")

        assert text.endswith("Secret")

    async def test_a_skill_outside_the_runs_plugins_is_not_found_and_not_recorded(self):
        text, recorded = await _invoke(_middleware(_plugin(FILES)), "other:hello")

        assert text.startswith("error: Skill 'other:hello' not found.")
        assert "demo:hello" in text
        assert "demo:secret" not in text
        assert recorded == []

    async def test_a_plugin_skill_wins_over_the_repositorys_of_the_same_name(self):
        text, recorded = await _invoke(_middleware(_plugin(FILES)), "demo:hello", REPO_HELLO)

        assert "/workspace/plugins/demo/skills/hello" in text
        assert recorded == [("demo:hello", SkillInvocation.Source.PLUGIN)]

    async def test_a_file_that_can_not_be_read_fails_the_call(self):
        middleware = _middleware(_plugin(FILES))
        middleware._backend.adownload_files = AsyncMock(return_value=[Mock(error="file_not_found", content=None)])

        text, recorded = await _invoke(middleware, "demo:hello")

        assert text == "error: Failed to launch skill 'demo:hello': file_not_found."
        assert recorded == []

    async def test_a_repository_skill_it_replaces_does_not_make_the_turn_read_only(self):
        call = {"name": "write_file", "args": {}, "id": "w"}
        ai = AIMessage(content="", tool_calls=[{"name": "skill", "args": {"skill": "demo:hello"}, "id": "s"}, call])
        request = ToolCallRequest(
            tool_call=call, tool=None, state={"messages": [ai], "skills_metadata": [REPO_HELLO]}, runtime=Mock()
        )
        written = ToolMessage("ok", tool_call_id="w")

        assert await _middleware(_plugin(FILES)).awrap_tool_call(request, AsyncMock(return_value=written)) is written


@pytest.mark.parametrize("plugins", [(), (_plugin({"skills/bye/SKILL.md": skill("Says bye")}),)], ids=["none", "other"])
async def test_a_later_run_of_the_thread_lists_its_own_plugins_alone(plugins, tmp_path):
    """Two members can run on one thread, so nothing a run's plugins add may come back from the checkpoint."""
    prompts = []

    class _Model(_ToolModel):
        def _generate(self, messages, *args, **kwargs):
            prompts.append(extract_text_content(messages[0].content))
            return super()._generate(messages, *args, **kwargs)

    checkpointer = InMemorySaver()
    context = SimpleNamespace(skills=SkillCatalog(), bot_username="daiv", requests=None)
    for run_plugins in [(_plugin(FILES),), plugins]:
        middleware = _middleware(*run_plugins, unplaced=[] if run_plugins is plugins else [_plugin({}, name="broken")])
        middleware._backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
        agent = create_agent(
            model=_Model(messages=iter([AIMessage(content="ok")])), middleware=[middleware], checkpointer=checkpointer
        )
        await agent.ainvoke(
            {"messages": [HumanMessage(content="go")]}, {"configurable": {"thread_id": "t"}}, context=context
        )

    first, second = prompts
    assert "demo:hello" in first
    assert "broken" in first
    assert "demo:hello" not in second
    assert "broken" not in second
    assert ("demo:bye" in second) is bool(plugins)


class TestModel:
    """The page's choice first, then the entry of the full name, then the run's; the level apart from the model."""

    @staticmethod
    async def _choice(on_page: ModelChoice, entry: ModelChoice, name: str = "hello") -> ModelChoice:
        def get_model(*, model: str, thinking_level):
            if "broken" in model:
                raise ValueError(model)
            return Mock()

        models = ConfiguredModels("skill", {f"demo:{name}": entry} if entry else {})
        middleware = _middleware(replace(_plugin(FILES), models={name: on_page} if on_page else {}), models=models)
        runtime = Mock(state={"skills_metadata": []}, tool_call_id="call_1")
        runtime.context.skills = SkillCatalog()
        with (
            patch("automation.agent.middlewares.skills.record_invocation", AsyncMock()),
            patch("automation.agent.configured_models.get_model", get_model),
        ):
            result = await middleware.tools[0].coroutine(skill=f"demo:{name}", runtime=runtime)
        return ModelChoice(
            result.update["active_skill_model"] or "", result.update["active_skill_thinking_level"] or ""
        )

    @pytest.mark.parametrize(
        ("on_page", "entry", "expected"),
        [
            (ModelChoice("p:page", "high"), ModelChoice("p:entry", "low"), ModelChoice("p:page", "high")),
            (ModelChoice(), ModelChoice("p:entry", "low"), ModelChoice("p:entry", "low")),
            (ModelChoice(), ModelChoice(), ModelChoice()),
            (ModelChoice("p:page"), ModelChoice("p:entry", "low"), ModelChoice("p:page", "low")),
            (ModelChoice("", "high"), ModelChoice("p:entry", "low"), ModelChoice("p:entry", "high")),
            (ModelChoice("p:broken"), ModelChoice("p:entry"), ModelChoice("p:entry")),
            (ModelChoice("p:broken"), ModelChoice(), ModelChoice()),
        ],
        ids=["page", "entry", "run", "level-below", "level-above", "broken", "broken-alone"],
    )
    async def test_each_comes_from_the_first_that_sets_it(self, on_page, entry, expected):
        assert await self._choice(on_page, entry) == expected

    async def test_a_command_takes_the_choice_of_its_page(self):
        chosen = ModelChoice("p:page")
        assert await self._choice(chosen, ModelChoice(), "db:migrate") == chosen

    async def test_one_set_for_a_skill_the_version_lacks_applies_to_none(self):
        plugin = replace(_plugin(FILES), models={"gone": ModelChoice("p:page")})
        assert plugin.chosen(plugin.manifest.prompt("hello")) == ModelChoice()
