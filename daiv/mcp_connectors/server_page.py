from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from automation.agent.mcp.schemas import ToolFilter
from mcp_connectors import services
from mcp_connectors.forms import build_tool_choices
from mcp_connectors.models import MCPServer

if TYPE_CHECKING:
    from accounts.models import User
    from mcp_connectors.forms import MCPServerForm

PageMode = Literal["create", "edit", "manage", "read"]


class ServerPage:
    """The server page as ``viewer`` sees it. ``mode`` is the one page state: ``create`` before the server exists,
    then ``edit``, ``manage`` or ``read`` by what ``viewer`` may do with it; every card reads it from ``context``."""

    def __init__(
        self, viewer: User, server: MCPServer | None = None, *, scope: str | None = None, owner: User | None = None
    ):
        self.viewer = viewer
        self.server = server
        self.scope = server.scope if server is not None else scope
        if server is not None:
            owner = server.service_account
        self.owner_id = owner.pk if owner is not None else None
        self.mode: PageMode
        if server is None:
            self.mode = "create"
        elif server.editable_by(viewer):
            self.mode = "edit"
        elif server.manageable_by(viewer):
            self.mode = "manage"
        else:
            self.mode = "read"

    @property
    def can_edit(self) -> bool:
        return self.mode in ("create", "edit")

    def context(self, form: MCPServerForm) -> dict:
        """The cards' context and the Alpine state (``page_init``). Disables the fields ``viewer`` may not change."""
        self._lock_fields(form)
        server = self.server
        if server is not None and self.mode == "read":
            discovered, filter_mode, filter_items = services.exposed_tools(server), MCPServer.FilterMode.NONE, []
        else:
            discovered = (server.discovered_tools or []) if server is not None else []
            filter_mode, filter_items = self._filter_state(form)
        tool_choices = self._tool_rows(discovered, mode=filter_mode, items=filter_items)
        tools_from_test = self.can_edit and not tool_choices
        context = {
            "page_mode": self.mode,
            "can_edit": self.can_edit,
            "tool_choices": tool_choices,
            "tools_from_test": tools_from_test,
            "tools_fallback": tools_from_test and server is not None and filter_mode != MCPServer.FilterMode.NONE,
            "tool_filter_mode": filter_mode,
            "tool_filter_items": filter_items,
            "page_init": {
                "mode": self.mode,
                "scope": self.scope,
                "owner": self.owner_id,
                "name": form["name"].value() or "",
                "status": self._status(form),
                "transport": form["transport"].value() or MCPServer.Transport.HTTP,
                "toolNames": [row["name"] for row in tool_choices],
                "offeredNames": [row["name"] for row in tool_choices if row["available"]],
                "toolsFromTest": tools_from_test,
                "filterMode": filter_mode,
                "filterItems": filter_items,
            },
        }
        if server is not None:
            context.update(health=self._health(server), header_counts=server.header_counts(), about=self._about(server))
            if server.service_account is not None:
                context["service_account"] = server.service_account
        return context

    def _status(self, form: MCPServerForm) -> str:
        """The status the page shows: a plugin's server is off while its plugin is disabled, as in the list."""
        if self.server is not None and self.server.is_from_plugin and not self.server.is_loadable:
            return MCPServer.Status.DISABLED
        return form["status"].value() or MCPServer.Status.ACTIVE

    def _lock_fields(self, form: MCPServerForm) -> None:
        if self.can_edit:
            return
        still_editable = {"status"} if self.mode == "manage" else set()
        for name, field in form.fields.items():
            field.disabled = name not in still_editable

    def _filter_state(self, form: MCPServerForm) -> tuple[str, list[str]]:
        """What a bound form posted (an unknown mode as none), else the stored filter, none before the server exists."""
        if form.is_bound:
            posted_mode = form["tool_filter_mode"].value()
            if posted_mode not in MCPServer.FilterMode.values:
                posted_mode = MCPServer.FilterMode.NONE
            items = form.fields["tool_filter_items"].to_python(form["tool_filter_items"].value())
            return str(posted_mode), list(items or [])
        if self.server is None:
            return MCPServer.FilterMode.NONE, []
        return self.server.tool_filter_mode, list(self.server.tool_filter_items or [])

    @staticmethod
    def _tool_rows(discovered: list[dict], *, mode: str, items: list[str]) -> list[dict]:
        """The Tools card's rows, each with whether its switch starts on under the ``mode``/``items`` filter."""
        if mode == MCPServer.FilterMode.NONE:
            rows = build_tool_choices(discovered, [])
            tool_filter = None
        else:
            rows = build_tool_choices(discovered, items)
            tool_filter = ToolFilter.model_validate({"mode": mode, "items": items})
        for row in rows:
            row["on"] = tool_filter is None or tool_filter.allows(row["name"])
        return rows

    def _health(self, server: MCPServer) -> dict:
        """A failure reason can name env vars and header names, so only an editor gets it."""
        discovered = server.discovered_tools or []
        exposed = services.exposed_tools(server)
        health = services.server_health(server)
        return {
            "ok": health["ok"],
            "reason": health["reason"] if self.mode == "edit" else None,
            "tools_total": len(discovered),
            "tools_on": len(exposed),
            "tools_off": len(discovered) - len(exposed),
        }

    def _about(self, server: MCPServer) -> dict:
        about = {"shadowed": server.is_shadowed(), "tool_prefix": server.tool_prefix}
        if server.plugin:
            about["owns_plugin"] = server.plugin.is_owned_by(self.viewer)
        if server.is_user_scoped or not server.is_loadable:
            return about
        same_named = MCPServer.objects.filter(scope=MCPServer.Visibility.USER, name=server.name)
        if server.details_visible_to(self.viewer):
            about["replaced_count"] = same_named.count()
        else:
            about["replaces_own"] = same_named.filter(user=self.viewer).exists()
        return about
