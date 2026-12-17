from codebase.base import MAX_REPOS_PER_BATCH, normalize_repo_id
from core.site_settings import site_settings

TOO_MANY_REPOS = "At most {limit} repositories allowed per submission."


def max_handoff_repositories() -> int:
    """How many repositories a person may submit or save in one hand-off or schedule today: the site setting, kept
    within 1 and the batch ceiling, since an environment variable skips the form's bounds."""
    return max(1, min(site_settings.jobs_max_handoff_repositories, MAX_REPOS_PER_BATCH))


def validate_repo_list(raw) -> list[dict]:
    """Validate and normalize a list of ``{repo_id, ref}`` entries.

    Raises ``ValueError`` on any violation. Returns a fresh list of normalized dicts
    (guaranteed string keys/values, no duplicates, 1 to :func:`max_handoff_repositories` entries).
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError("At least one repository is required.")
    if len(raw) > (limit := max_handoff_repositories()):
        raise ValueError(TOO_MANY_REPOS.format(limit=limit))

    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry.keys()) != {"repo_id", "ref"}:
            raise ValueError("Each entry must be an object with keys 'repo_id' and 'ref'.")
        repo_id = entry["repo_id"]
        ref = entry["ref"] or ""
        if not isinstance(repo_id, str) or not (repo_id := normalize_repo_id(repo_id)):
            raise ValueError("repo_id must be a non-empty string.")
        if not isinstance(ref, str):
            raise ValueError("ref must be a string (empty for default branch).")
        key = (repo_id, ref)
        if key in seen:
            label = f"{repo_id} on {ref}" if ref else repo_id
            raise ValueError(f"Repository already in the list: {label}.")
        seen.add(key)
        out.append({"repo_id": repo_id, "ref": ref})
    return out
