# Contract: the review entry

What DAIV puts on the platform, the client method that puts it there, and the repository setting.

## On the platform

Name on both platforms: `daiv/code-review` (`REVIEW_CHECK_NAME`).

| Entry | GitLab commit status `state` | GitHub check run | Description (GitLab) / title (GitHub) |
|---|---|---|---|
| queued | `pending` | `status=queued` | Review queued |
| in progress | `running` | `status=in_progress` | Review in progress |
| completed | `success` | `completed`, `success` | Review completed |
| already reviewed | `success` | `completed`, `success` | Already reviewed: no new commits |
| stopped | `skipped` | `completed`, `neutral` | Review stopped |
| failed | `skipped` | `completed`, `neutral` | Review failed |
| waiting for input | `skipped` | `completed`, `neutral` | Review waiting for an answer |
| not started | `skipped` | `completed`, `neutral` | Review did not start: `<reason>` |
| superseded | `skipped` | `completed`, `neutral` | Superseded by a review of a newer commit |

- GitLab never receives `failed` or `canceled`; `skipped` falls back to `success` on a `400` (research R3). GitHub
  never receives `failure`, `cancelled` or `action_required` (R4). No outcome fails a pipeline or a required check
  (FR-004).
- `<reason>` is the first line of the run's response, the note its guard posted (R14); without a run, the
  description ends at "Review did not start". Every description is cut to 255 characters.
- Link: GitLab `target_url`, GitHub `details_url`: the run on its session page, omitted when the repository's
  `session_link` is off (R14).
- GitLab: posted with `pipeline_id` and without `ref`, so it never creates a pipeline (R1, R2). GitHub: updated by
  the check run id DAIV stores.

## RepoClient

In `daiv/codebase/base.py`:

```python
class ReviewCheckState(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    NEUTRAL = "neutral"


class ReviewCheck(BaseModel):
    sha: str
    state: ReviewCheckState
    description: str
    details_url: str | None = None
```

In `daiv/codebase/clients/base.py`, implemented by both clients:

```python
def set_review_check(
    self, repo_id: str, merge_request_id: int, check: ReviewCheck, *, platform_id: int | None
) -> int | None:
    """Create DAIV's review check on ``check.sha``, or update the one ``platform_id`` names.

    Returns the ``platform_id`` to pass next time, or ``None`` when there is nowhere to put it:
    on GitLab, the merge request has no pipeline for ``check.sha``.
    Raises ``ReviewCheckRefused`` when the platform refuses DAIV (no permission), and lets other
    platform errors (``PLATFORM_ERRORS``) propagate for a retry.
    """
```

- GitLab: with no `platform_id`, picks the pipeline (R2) and posts; with one, posts to that pipeline. Maps
  `SUCCESS` to `success` and `NEUTRAL` to `skipped`, re-posting `success` once on a `400` to `skipped`. Request timeout 10 s, no transport retries; one retry on `409`.
- GitHub: with no `platform_id`, `create_check_run(name, head_sha, status, details_url, output)`;
  with one, edits that check run. A 403 is `ReviewCheckRefused`.
- `ReviewCheckRefused` lives in `daiv/codebase/exceptions.py`.

For the merge request reaction (FR-015), called only where `reacts_while_reviewing` is true (GitLab):

```python
reacts_while_reviewing: ClassVar[bool] = False


def set_review_reaction(self, repo_id: str, merge_request_id: int, *, reviewing: bool) -> None:
    """Put DAIV's eyes on the merge request while ``reviewing``, else take them off; idempotent either way.
    Raises ``ReviewCheckRefused`` when the platform refuses DAIV, and lets other platform errors propagate."""
```

- GitLab: awards `eyes` on the merge request, an award already made being a success; or deletes DAIV's own `eyes`,
  leaving other people's. A 403 is `ReviewCheckRefused`. Same request settings as the status.

## Repository setting

`.daiv.yml`:

```yaml
pull_request_assistant:
  review_status: true   # default; false: reviews add no entry
```

Read when DAIV first sends an entry for the review, in the sync task, never inside the request that accepts it. A
review whose setting is off then becomes `absent`. Entries already queued or in progress are still finished after it
is turned off.
