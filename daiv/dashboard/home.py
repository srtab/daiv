"""What the Home page shows the signed-in user: Needs you, recent sessions, Your week and Ways to use DAIV."""

from functools import reduce
from operator import or_
from typing import TYPE_CHECKING

from django.db.models import Count, Q, QuerySet
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from notifications.choices import EnvelopeStatus
from notifications.outcomes import CANT_RUN
from sessions.filters import ARCHIVED_INCLUDED, SCOPE_MINE
from sessions.models import MergeRequestOwnership, Run, RunStatus, SessionOrigin
from skills.catalog import SkillCatalog

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from core.conf import settings as core_settings
from core.constants import BOT_AUTO_LABEL, BOT_LABEL, BOT_MAX_LABEL
from dashboard import insights
from dashboard.tasks import bot_username
from slash_commands.registry import slash_command_registry

if TYPE_CHECKING:
    from notifications.needs_you import NeedsYouItem

    from accounts.models import User


NEEDS_YOU_LIMIT = 8
MR_LIST_LIMIT = 3

SLASH_COMMANDS = [
    ("/help", _("List the commands and skills available here")),
    ("/plan", _("Explore the code and post an implementation plan")),
    ("/code-review", _("Review the changes")),
    ("/clear", _("Start the conversation over")),
]

_FLAGGED = Q(envelope__status__in=[EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.NEEDS_ATTENTION])
# Worst last: the chart stacks the last kind on top.
WEEK_OUTCOMES = [
    ("changed", _("Changed code"), "bg-status-clear", Q(status=RunStatus.SUCCESSFUL, code_changes=True) & ~_FLAGGED),
    ("done", _("Done, no changes"), "bg-text-muted", Q(status=RunStatus.SUCCESSFUL, code_changes=False) & ~_FLAGGED),
    (
        "needed",
        _("Needed you"),
        "bg-status-found",
        Q(status=RunStatus.WAITING_INPUT) | (Q(status=RunStatus.SUCCESSFUL) & _FLAGGED),
    ),
    ("failed", _("Failed"), "bg-status-fail", Run.objects.failed_q()),
]


def my_sessions_url(**params: str) -> str:
    return insights.session_list_url(params, scope=SCOPE_MINE)


def needs_you_panel(items: list[NeedsYouItem]) -> dict:
    """Needs you on Home: the first of ``items``, how many there are, and links to the full lists behind them."""
    outcomes = {item.outcome.key for item in items}
    see_all_links = [
        {"label": label, "url": my_sessions_url(status=status)}
        for label, status, key in (
            (_("All your failed sessions"), RunStatus.FAILED, EnvelopeStatus.FAILED),
            (_("All needing your input"), RunStatus.WAITING_INPUT, EnvelopeStatus.NEEDS_INPUT),
        )
        if key in outcomes
    ]
    if CANT_RUN.key in outcomes:
        see_all_links.append({"label": _("Your schedules"), "url": reverse("schedule_list")})
    return {"items": items[:NEEDS_YOU_LIMIT], "total": len(items), "see_all": see_all_links}


def has_started_runs(user: User) -> bool:
    """Whether ``user`` started anything: the runs Your week counts, archived sessions' included."""
    return Run.objects.started_by(user).exists()


def _platform_name() -> str:
    return "GitHub" if codebase_settings.CLIENT == GitPlatform.GITHUB else "GitLab"


def _started_from() -> list[tuple[str, frozenset[str]]]:
    """Every trigger in exactly one group, so the counts add up to the week's runs."""
    groups = [
        (_platform_name(), SessionOrigin.webhooks() | {SessionOrigin.PIPELINE_WEBHOOK, SessionOrigin.SUBMODULE_MERGE}),
        (str(_("Your editor")), frozenset({SessionOrigin.MCP_JOB})),
        (str(_("Here")), frozenset({SessionOrigin.CHAT, SessionOrigin.UI_JOB})),
        (str(_("Schedules")), frozenset({SessionOrigin.SCHEDULE})),
        (str(_("API")), frozenset({SessionOrigin.API_JOB})),
    ]
    grouped = frozenset().union(*(origins for _label, origins in groups))
    return [*groups, (str(_("Delegated by the agent")), frozenset(SessionOrigin.values) - grouped)]


def _merge_requests(runs: QuerySet[Run]) -> list[dict]:
    """One entry per merge request ``runs`` worked on, newest first, titled by its newest run's session."""
    merge_requests: dict[tuple[str, int], dict] = {}
    for repo_id, iid, url, title in (
        runs
        .filter(merge_request_iid__isnull=False)
        .order_by("-created_at")
        .values_list("repo_id", "merge_request_iid", "merge_request_web_url", "session__title")
    ):
        merge_request = merge_requests.setdefault((repo_id, iid), {"repo_id": repo_id, "iid": iid, "title": title})
        merge_request["url"] = merge_request.get("url") or url
    return list(merge_requests.values())


def your_week(user: User) -> dict:
    """What the runs ``user`` started came to over the last 7 days, a column a day.

    Counts runs, archived sessions' included, so one session can add to several days; each day opens the sessions
    that ran that day.
    """
    window = insights.window_for("7d")
    runs = Run.objects.started_by(user)
    in_window = runs.filter(window.date_q("created_at"))
    counted = in_window.filter(reduce(or_, (q for *_rest, q in WEEK_OUTCOMES)))
    chart = insights.stacked_chart(
        runs,
        "created_at",
        window,
        WEEK_OUTCOMES,
        lambda day: my_sessions_url(ran_on=day.end.isoformat(), archived=ARCHIVED_INCLUDED),
    )
    sessions = counted.aggregate(n=Count("session", distinct=True))["n"]
    merge_requests = _merge_requests(in_window)
    shown_merge_requests = merge_requests[:MR_LIST_LIMIT]
    states = MergeRequestOwnership.states_of((mr["repo_id"], mr["iid"]) for mr in shown_merge_requests)
    for mr in shown_merge_requests:
        mr["state"] = states[mr["repo_id"], mr["iid"]]
    triggers = counted.order_by().values("trigger_type").annotate(n=Count("pk"))
    by_trigger = dict(triggers.values_list("trigger_type", "n"))
    started_from = [
        {"label": label, "count": n}
        for label, origins in _started_from()
        if (n := sum(by_trigger.get(origin, 0) for origin in origins))
    ]
    return {
        "window": window,
        "chart": chart,
        "runs": sum(by_trigger.values()),
        "sessions": sessions,
        "merge_requests": shown_merge_requests,
        "merge_requests_total": len(merge_requests),
        "merge_requests_more": max(len(merge_requests) - MR_LIST_LIMIT, 0),
        "merge_requests_more_url": my_sessions_url(**window.list_params(), archived=ARCHIVED_INCLUDED),
        "started_from": started_from,
    }


def ways_to_use(user: User) -> dict:
    """The three ways into DAIV, specific to this instance's git platform, bot account and URL, and to the skills
    ``user``'s runs load."""
    commands = {command.command for command in slash_command_registry.get_commands()}
    names = commands | SkillCatalog.for_user(user.pk).loading.keys()
    mcp_url = f"{str(core_settings.EXTERNAL_URL).rstrip('/')}/mcp/"
    return {
        "platform_name": _platform_name(),
        "platform_icon": str(codebase_settings.CLIENT),
        "bot_mention": f"@{bot_username()}",
        "labels": [
            {"name": BOT_LABEL, "help": _("Plans, then waits for your go-ahead")},
            {"name": BOT_AUTO_LABEL, "help": _("Plans and implements without waiting")},
            {"name": BOT_MAX_LABEL, "help": _("Uses a more capable model; combine with either")},
        ],
        "slash_commands": [
            {"name": name, "help": help_text} for name, help_text in SLASH_COMMANDS if name.removeprefix("/") in names
        ],
        "mcp_url": mcp_url,
        "mcp_command": f"claude mcp add daiv --transport http {mcp_url}",
    }
