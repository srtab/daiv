from django.urls import path

from mcp_connectors.views import (
    MCPServerCreateView,
    MCPServerDeleteView,
    MCPServerDetailView,
    MCPServerEditRedirectView,
    MCPServerGlobalRedirectView,
    MCPServerListView,
    MCPServerNameCheckView,
    MCPServerRefreshToolsView,
    MCPServerStatusView,
    MCPServerTestView,
)

app_name = "mcp_connectors"

urlpatterns = [
    path("", MCPServerListView.as_view(), name="list"),
    path("new/", MCPServerCreateView.as_view(), name="create"),
    path("global/", MCPServerGlobalRedirectView.as_view(pattern_name="mcp_connectors:list"), name="global_list"),
    path(
        "global/new/", MCPServerGlobalRedirectView.as_view(pattern_name="mcp_connectors:create"), name="global_create"
    ),
    path("test/", MCPServerTestView.as_view(), name="test"),
    path("name-check/", MCPServerNameCheckView.as_view(), name="name_check"),
    path("<int:pk>/", MCPServerDetailView.as_view(), name="detail"),
    path("<int:pk>/edit/", MCPServerEditRedirectView.as_view(), name="edit"),
    path("<int:pk>/delete/", MCPServerDeleteView.as_view(), name="delete"),
    path("<int:pk>/status/", MCPServerStatusView.as_view(), name="set_status"),
    path("<int:pk>/refresh-tools/", MCPServerRefreshToolsView.as_view(), name="refresh_tools"),
]
