from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.utils.text import capfirst
from django.utils.translation import gettext as _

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
    loadable = MCPServer.objects.filter(scope=MCPServer.Visibility.GLOBAL).exclude(status=MCPServer.Status.DISABLED)
    return frozenset(loadable.values_list("name", flat=True))


def row_state(server: MCPServer, *, shadowing_names: frozenset[str], details_visible: bool) -> RowState:
    if not server.is_loadable:
        return RowState("disabled", "pending", _("Disabled"))
    if server.is_shadowed_by(shadowing_names):
        return RowState("attention", "waiting", _("Shadowed by global %(name)s") % {"name": server.name})
    health = server_health(server)
    if not health["ok"]:
        label = capfirst(health["reason"]) if details_visible else _("Degraded")
        return RowState("attention", "failed", label)
    if server.is_default:
        return RowState("active", "success", _("Active"))
    return RowState("on-demand", "running", _("On-demand"))


def summarize(servers: Iterable[MCPServer], *, shadowing_names: frozenset[str], viewer) -> ListSummary:
    counts: Counter[str] = Counter()
    total = 0
    for server in servers:
        total += 1
        state = row_state(server, shadowing_names=shadowing_names, details_visible=server.details_visible_to(viewer))
        counts[state.bucket] += 1
    return ListSummary(
        total=total,
        active=counts["active"],
        on_demand=counts["on-demand"],
        attention=counts["attention"],
        disabled=counts["disabled"],
    )


def scope_counts(qs) -> dict[str, int]:
    global_count = qs.filter(scope=MCPServer.Visibility.GLOBAL).count()
    personal_count = qs.filter(scope=MCPServer.Visibility.USER).count()
    return {"all": global_count + personal_count, "global": global_count, "personal": personal_count}
