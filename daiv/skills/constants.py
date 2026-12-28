from __future__ import annotations

import re
from pathlib import Path

BUILTIN_SKILLS_PATH = Path(__file__).resolve().parent.parent / "automation" / "agent" / "skills"

CODE_REVIEW_SKILL = "code-review"
PLAN_SKILL = "plan"
# The only skill whose folder ships subagents: the agent loads these charters as the code-review detectors.
CODE_REVIEW_AGENTS_PATH = BUILTIN_SKILLS_PATH / CODE_REVIEW_SKILL / "agents"

SKILLS_PATH = "/workspace/skills"

MAX_ZIP_BYTES = 5 * 1024 * 1024  # 5 MiB, compressed
MAX_UNPACKED_BYTES = 25 * 1024 * 1024  # 25 MiB, sum of ZipInfo.file_size
MAX_FILES = 200
MAX_PATH_DEPTH = 8
MAX_PATH_SEGMENT_BYTES = 255  # the longest file name Linux filesystems take
MAX_PER_FILE_BYTES = 1 * 1024 * 1024  # 1 MiB

MAX_PERSONAL_SKILLS = 50
MAX_PERSONAL_ZIPS_BYTES = 50 * 1024 * 1024

ALLOWED_SUFFIXES: frozenset[str] = frozenset({
    ".md",
    ".py",
    ".json",
    ".yaml",
    ".yml",
    ".txt",
    ".sh",
    ".toml",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".gif",
})

FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({".git", ".gitignore", "__pycache__"})
FORBIDDEN_SUFFIXES: frozenset[str] = frozenset({".pyc"})

SKILL_NAME_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
# Wider than ``SKILL_NAME_RE``, which would refuse a plugin's ``<plugin>:<folder>:<name>``.
INVOKED_SKILL_NAME_RE: re.Pattern[str] = re.compile(r"^[^\s@:/\\]+(:[^\s@:/\\]+)*\Z")
# No ``\s*`` on the first line: it takes line breaks too, and a file of them alone would backtrack for hours.
FRONTMATTER_RE: re.Pattern[str] = re.compile(r"^---[^\S\n]*\n(.*?)\n---\s*\n", re.DOTALL)

# Beside the operator's folders in CUSTOM_SKILLS_PATH, the ZIPs of uploads made before these moved to the media storage.
ZIPS_DIR = ".zips"
