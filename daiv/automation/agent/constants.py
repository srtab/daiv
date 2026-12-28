from core.constants import ModelName

# Unified sandbox workspace. One backend (sandbox-authoritative) serves all of /workspace.
# The sandbox holds the one true workspace: repo at /workspace/repo, seeded skills at
# /workspace/skills, and the per-run scratchpad at /workspace/tmp.
WORKSPACE_PATH = "/workspace"
REPO_PATH = "/workspace/repo"
EXTRA_REPOS_PATH = "/workspace/repos"
# Per-run ephemeral scratchpad. In sandbox mode it is a real sandbox dir; in disk mode it is the
# composite's default fall-through area (alongside offloaded artifacts).
TMP_PATH = "/workspace/tmp"
# The folder, beside the other long tool results, of those that hold a skill's text.
SKILL_RESULTS_FOLDER = "skills"
SKILL_RESULTS_PATH = f"{WORKSPACE_PATH}/large_tool_results/{SKILL_RESULTS_FOLDER}"

# Path where the skills are stored in repository.
CURSOR_SKILLS_PATH = ".cursor/skills"
CLAUDE_CODE_SKILLS_PATH = ".claude/skills"
AGENTS_SKILLS_PATH = ".agents/skills"

# Paths where the skills are stored in repository.
SKILLS_SOURCES = [CURSOR_SKILLS_PATH, CLAUDE_CODE_SKILLS_PATH, AGENTS_SKILLS_PATH]

SKILLS_TOOL_NAME = "skill"

BROWSER_RUN_NAME = "browser_run"
BROWSER_SNAPSHOT_NAME = "browser_snapshot"
BROWSER_SCREENSHOT_NAME = "browser_screenshot"
BROWSER_TOOL_NAMES = frozenset({BROWSER_RUN_NAME, BROWSER_SNAPSHOT_NAME, BROWSER_SCREENSHOT_NAME})

EXPLORE_NAME = "explore"
EXPLORE_MODEL_NAME = ModelName.CLAUDE_HAIKU_5_5
GENERAL_PURPOSE_NAME = "general-purpose"
CODE_REVIEW_DETECTOR_NAMES = (
    "cr-correctness",
    "cr-security",
    "cr-performance",
    "cr-structure",
    "cr-tests",
    "cr-custom-rules",
)
# Names reserved for built-in subagents. Custom (per-repo) subagents may not use these names.
BUILTIN_SUBAGENT_NAMES: frozenset[str] = frozenset({GENERAL_PURPOSE_NAME, EXPLORE_NAME, *CODE_REVIEW_DETECTOR_NAMES})

# Path where the custom subagents are stored in repository.
AGENTS_SUBAGENTS_PATH = ".agents/subagents"

# Paths where the custom subagents are stored in repository.
SUBAGENTS_SOURCES = [AGENTS_SUBAGENTS_PATH]

# Path where the memory is stored in repository.
AGENTS_MEMORY_PATH = ".agents/AGENTS.md"
