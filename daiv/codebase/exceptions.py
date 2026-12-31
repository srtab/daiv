class MergeRequestBranchNotVisibleError(RuntimeError):
    """Raised when a just-pushed branch exists on the remote but GitLab still won't open an MR for it.

    Signals that the post-push branch-visibility race outlived the retry budget: the branch is
    confirmed present on the remote (the push landed in Gitaly), so the failure is a transient
    GitLab-side lag, not an agent-actionable error. Callers degrade to a partial "branch pushed, MR
    pending" outcome instead of failing the whole job and orphaning the run's work.
    """

    def __init__(self, source_branch: str) -> None:
        super().__init__(f"Branch '{source_branch}' was pushed but GitLab has not made it visible for MR creation yet.")
        self.source_branch = source_branch


class PipelineRefusedError(RuntimeError):
    """Raised when the platform creates no pipeline because the project's CI rules leave nothing to run for it.

    Not a failure of the request: the rules decided, so retrying the same pipeline source cannot change the answer.
    """


class CloneRefNotFoundError(RuntimeError):
    """Raised when a clone fails because the requested branch/ref no longer exists on the remote.

    The common trigger is a chat session (or an MR-comment run) pinned to a merge-request branch
    that was merged and had its source branch deleted. Callers fall back to the default branch or
    skip gracefully instead of letting an opaque ``GitCommandError`` reach Sentry.
    """

    def __init__(self, ref: str, repo_slug: str) -> None:
        super().__init__(f"Ref '{ref}' does not exist on the remote for repository '{repo_slug}'.")
        self.ref = ref
        self.repo_slug = repo_slug


class CloneCredentialUnavailableError(RuntimeError):
    """Raised when no ephemeral clone token could be provisioned and the PAT can't stand in for it."""


class ReviewCheckRefused(Exception):  # noqa: N818
    """The platform refused DAIV's review check: no permission."""


class RepositoryNotCataloguedError(ValueError):
    """Raised when a service account's list is asked to add a repository no fresh catalog row on the connected
    platform holds."""

    def __init__(self, repo_id: str) -> None:
        super().__init__(f"Repository '{repo_id}' is not in DAIV's catalog.")
        self.repo_id = repo_id


class SubscriptionRefusedError(ValueError):
    """Raised when a person can't subscribe to a repository on a service account's list; ``reason`` is
    ``SERVICE_ACCOUNT``, ``INACTIVE`` or ``UNREADABLE``."""

    SERVICE_ACCOUNT = "service_account"
    INACTIVE = "inactive"
    UNREADABLE = "unreadable"

    def __init__(self, reason: str) -> None:
        super().__init__(f"Subscription refused: {reason}.")
        self.reason = reason


class RepositoryCodeHiddenError(Exception):
    """The platform shows the repository but hides its code from the bot user."""


class TurnOver(Exception):  # noqa: N818
    """A turn of the merge history sync has no time left to start another platform call."""


class PlatformRateLimitedError(RuntimeError):
    """The git platform's rate limit is reached, or so little of it is left that runs need the rest."""
