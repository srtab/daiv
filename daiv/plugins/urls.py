from django.urls import path

from plugins.views import (
    PluginDetailView,
    PluginFetchCancelView,
    PluginFetchView,
    PluginInstalledView,
    PluginInstallView,
    PluginListView,
    PluginRemoveView,
    PluginReviewView,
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
    path("<int:pk>/", PluginDetailView.as_view(), name="detail"),
    path("<int:pk>/status/", PluginStatusView.as_view(), name="set_status"),
    path("<int:pk>/remove/", PluginRemoveView.as_view(), name="remove"),
]
