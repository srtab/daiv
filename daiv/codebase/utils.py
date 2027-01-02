import fnmatch
import logging
import re
from typing import TYPE_CHECKING

from unidiff import PatchSet
from unidiff.constants import LINE_TYPE_CONTEXT
from unidiff.errors import UnidiffParseError
from unidiff.patch import Line

if TYPE_CHECKING:
    from git import Repo

    from codebase.base import MergeRequestDiffStats, User

logger = logging.getLogger("daiv.codebase")


def is_git_auth_error_text(text: str) -> bool:
    """True when git command output indicates the remote rejected the credential (auth/permission).

    Single source of truth shared by the clone-retry self-heal (``codebase.clients.gitlab``) and the
    push-failure classifier (``automation.agent.workspace.git_manager``) so both agree on what a rejected
    credential looks like — git's wording varies by version and by smart- vs dumb-HTTP. ``"access
    denied"`` already subsumes GitLab's ``"HTTP Basic: Access denied"``.
    """
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "authentication failed",
            "access denied",
            "returned error: 403",
            "could not read username",
            "permission denied",
            "not authorized",
        )
    )


def is_git_ref_not_found_text(text: str) -> bool:
    """True when git clone output indicates the requested branch/ref does not exist on the remote.

    Distinct from an auth or network failure: retrying is pointless — a deleted branch will not
    reappear — so callers fall back or skip instead of surfacing an opaque GitCommandError. Git's
    wording for ``git clone --branch <x>`` against a missing ref is ``Remote branch <x> not found
    in upstream origin``.
    """
    return "not found in upstream" in text.lower()


def is_git_object_missing_text(text: str) -> bool:
    """True when git output says the remote no longer has a commit asked for: ``git submodule update``'s "Fetched in
    submodule path …, but it did not contain <sha>", or a server refusing a fetch by sha ("not our ref")."""
    lowered = text.lower()
    return "did not contain" in lowered or "not our ref" in lowered


def get_repo_branch(repo: Repo) -> str | None:
    """
    Get the branch HEAD is attached to, or None when HEAD is detached.

    Args:
        repo: The Git repository object.

    Returns:
        The branch name, or None when HEAD is detached (e.g. a tag or an explicit commit checkout).
    """
    try:
        return repo.active_branch.name
    except TypeError:
        return None


def get_repo_ref(repo: Repo) -> str:
    """
    Get the current reference (branch name or commit SHA) from a repository.

    When HEAD is attached to a branch, returns the branch name.
    When HEAD is detached (e.g., checking out a specific commit), returns the commit SHA.

    Args:
        repo: The Git repository object.

    Returns:
        The branch name if HEAD is attached, or the commit SHA if HEAD is detached.
    """
    return get_repo_branch(repo) or repo.head.commit.hexsha


def note_mentions_daiv(note_body: str, current_user: User) -> bool:
    """
    Check if the note body @-mentions the bot user (case-insensitive, e.g. @daiv or @DAIV).

    Args:
        note_body: The note body text to check
        current_user: The bot user

    Returns:
        bool: True if the note mentions DAIV, False otherwise
    """
    mention_pattern = rf"@{re.escape(current_user.username)}\b"
    return bool(re.search(mention_pattern, note_body, re.IGNORECASE))


def diff_line_stats(diff: str) -> MergeRequestDiffStats:
    """Count added/removed lines and touched files in a unified diff.

    The same arithmetic ``git diff --numstat`` does. Position, not prefix, decides what a
    line is: only inside a hunk (after its ``@@`` header) does a leading ``+``/``-`` mean
    content. Testing the prefix alone would read the ``+++``/``---`` file headers as
    content — and, worse, would then have to skip every real line that happens to start
    with ``++`` or ``--`` to compensate, silently losing ``++i;`` and ``-- comment``.

    Kept as a plain scan rather than a ``unidiff`` parse so it cannot raise on a truncated
    diff: it feeds a status pill, and a parse error must never abort a publish.
    """
    from codebase.base import MergeRequestDiffStats

    added = removed = 0
    files: set[str] = set()
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            files.add(line)
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            continue
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return MergeRequestDiffStats(lines_added=added, lines_removed=removed, files_changed=len(files))


_SUBMODULE_LOG = re.compile(r"(?:^Submodule [^\n]*\n(?:  > [^\n]*\n)*)+\Z", re.MULTILINE)
"""The ``git diff --submodule=log`` lines a diff ends with, which ``unidiff`` drops."""


def _unquoted_path(path: str) -> str:
    """The name on disk of a diff's ``path``, which git quotes and escapes when it holds unusual characters."""
    if len(path) < 2 or not (path.startswith('"') and path.endswith('"')):
        return path
    return path[1:-1].encode().decode("unicode_escape").encode("latin-1").decode(errors="replace")


def redact_diff_content(diff: str, omit_content_patterns: tuple[str, ...]) -> str:
    """
    Redact the diff content of the file that are marked as omit_content_patterns. A diff with nothing to redact is
    returned as it is, and a redacted one keeps the ``Submodule`` log lines it ends with.

    Args:
        diff: The diff to redact.
        omit_content_patterns: The patterns to omit from the diff.

    Returns:
        The redacted diff as a string.

    A diff that ``unidiff`` cannot parse (e.g. truncated upstream — a section cut mid-hunk,
    then folded together with later file sections by ``GitManager``) degrades to best-effort:
    the original diff text is returned unredacted. This helper feeds the non-critical
    diff-to-metadata step, so a parse error must never abort the publish and discard the
    agent's committed work.
    """
    try:
        patch_set = PatchSet.from_string(diff)
    except UnidiffParseError:
        # Name the skipped patterns so an operator triaging this can see what was left unredacted.
        logger.warning(
            "Could not parse diff for content redaction (%d chars); using it unredacted (omit patterns skipped: %r).",
            len(diff),
            omit_content_patterns,
            exc_info=True,
        )
        return diff

    omitted = [
        patch_file
        for patch_file in patch_set
        if any(fnmatch.fnmatch(_unquoted_path(patch_file.path), pattern) for pattern in omit_content_patterns)
    ]
    if not omitted:
        return diff
    for patch_file in omitted:
        for hunk in patch_file:
            hunk.clear()
            hunk.append(
                Line("[Diff content was intentionally excluded by the repository configuration]", LINE_TYPE_CONTEXT)
            )
    submodule_log = _SUBMODULE_LOG.search(diff)
    return str(patch_set) + (submodule_log.group() if submodule_log else "")
