from django.urls import path

from plugins.views import (
    PluginFetchCancelView,
    PluginFetchView,
    PluginInstalledView,
    PluginInstallView,
    PluginListView,
    PluginRefreshedView,
    PluginRefreshView,
    PluginRemoveView,
    PluginReviewView,
    PluginSkillRawFileView,
    PluginStatusView,
)

app_name = "plugins"

urlpatterns = [
    path("", PluginListView.as_view(), name="list"),
    path("install/", PluginInstallView.as_view(), name="install"),
    path("install/<str:fetch_id>/", PluginReviewView.as_view(), name="review"),
    path("install/<str:fetch_id>/done/", PluginInstalledView.as_view(), name="installed"),
    path("fetches/<str:fetch_id>/", PluginFetchView.as_view(), name="fetch"),
    path("fetches/<str:fetch_id>/cancel/", PluginFetchCancelView.as_view(), name="fetch_cancel"),
    path("<int:pk>/refresh/", PluginRefreshView.as_view(), name="refresh"),
    path("<int:pk>/refreshed/", PluginRefreshedView.as_view(), name="refreshed"),
    path("<int:pk>/status/", PluginStatusView.as_view(), name="set_status"),
    path("<int:pk>/remove/", PluginRemoveView.as_view(), name="remove"),
    path("<int:pk>/skills/<str:name>/raw/<path:path>", PluginSkillRawFileView.as_view(), name="skill_raw"),
]
