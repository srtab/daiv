from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.db.models import Count, Q
from django.utils.text import capfirst
from django.utils.translation import gettext as _

from accounts.models import User
from mcp_connectors.models import MCPServer
from mcp_connectors.services import server_health

if TYPE_CHECKING:
    from collections.abc import Iterable

Bucket = Literal["active", "on-demand", "attention", "disabled"]


@dataclass(frozen=True)
class RowState:
    bucket: Bucket
    tone: str
    label: str


@dataclass(frozen=True)
class ListSummary:
    total: int
    active: int
    on_demand: int
    attention: int
    disabled: int


def shadowing_names() -> frozenset[str]:
    """Names of loadable global servers; only these shadow a personal server at runtime."""
    return frozenset(MCPServer.shadowing_servers().values_list("name", flat=True))


def row_state(server: MCPServer, *, shadowing_names: frozenset[str], show_reason: bool) -> RowState:
    if not server.is_loadable:
        return RowState("disabled", MCPServer.Status.DISABLED.tone, _("Disabled"))
    if server.is_shadowed_by(shadowing_names):
        return RowState("attention", "waiting", _("Shadowed by global %(name)s") % {"name": server.name})
    health = server_health(server)
    if not health["ok"]:
        label = capfirst(health["reason"]) if show_reason else _("Degraded")
        return RowState("attention", "failed", label)
    if server.is_default:
        return RowState("active", MCPServer.Status.ACTIVE.tone, _("Active"))
    return RowState("on-demand", MCPServer.Status.ON_DEMAND.tone, _("On-demand"))


def summarize(servers: Iterable[MCPServer], *, shadowing_names: frozenset[str]) -> ListSummary:
    counts: Counter[str] = Counter()
    total = 0
    for server in servers:
        total += 1
        counts[row_state(server, shadowing_names=shadowing_names, show_reason=False).bucket] += 1
    return ListSummary(
        total=total,
        active=counts["active"],
        on_demand=counts["on-demand"],
        attention=counts["attention"],
        disabled=counts["disabled"],
    )


def scope_counts(qs) -> dict[str, int]:
    counts = qs.aggregate(
        global_count=Count("pk", filter=Q(scope=MCPServer.Visibility.GLOBAL)),
        personal_count=Count("pk", filter=Q(scope=MCPServer.Visibility.USER)),
    )
    global_count, personal_count = counts["global_count"], counts["personal_count"]
    return {"all": global_count + personal_count, "global": global_count, "personal": personal_count}


def top_owners(*, exclude: User, limit: int = 5) -> list[User]:
    """Active members with personal servers, busiest first, each annotated with ``personal_count``."""
    personal = Q(owned_mcp_servers__scope=MCPServer.Visibility.USER)
    owners = (
        User.objects
        .filter(personal, is_active=True)
        .exclude(pk=exclude.pk)
        .annotate(personal_count=Count("owned_mcp_servers", filter=personal))
        .order_by("-personal_count", "name")
    )
    return list(owners[:limit])
