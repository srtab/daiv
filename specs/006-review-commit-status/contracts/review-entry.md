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
| stopped | `success` | `completed`, `neutral` | Review stopped |
| failed | `success` | `completed`, `neutral` | Review failed |
| waiting for input | `success` | `completed`, `neutral` | Review waiting for an answer |
| not started | `success` | `completed`, `neutral` | Review did not start |
| superseded | `success` | `completed`, `neutral` | Superseded by a review of a newer commit |

- GitLab never receives `failed`, `canceled` or `skipped` (research R3). GitHub never receives `failure`,
  `cancelled` or `action_required` (R4). No outcome fails a pipeline or a required check (FR-004).
- Link: GitLab `target_url`, GitHub `details_url`: the run on its session page, omitted when the repository's
  `session_link` is off (R14).
- GitLab: posted with `pipeline_id` and without `ref`, so it never creates a pipeline (R1, R2). GitHub: the check
  run's `external_id` is the Run id.
- Descriptions stay under GitLab's 255-character limit.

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
  `SUCCESS` and `NEUTRAL` to `success`. Request timeout 10 s, no transport retries; one retry on `409`.
- GitHub: with no `platform_id`, `create_check_run(name, head_sha, status, details_url, external_id, output)`;
  with one, edits that check run. A 403 is `ReviewCheckRefused`.
- `ReviewCheckRefused` lives in `daiv/codebase/exceptions.py`.

## Repository setting

`.daiv.yml`:

```yaml
pull_request_assistant:
  review_status: true   # default; false: reviews add no entry
```

Read when DAIV accepts a review. Entries already queued or in progress are still finished after it is turned off.
