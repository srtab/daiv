from django.urls import path

from plugins.marketplace_views import (
    MarketplaceAddedView,
    MarketplaceAddView,
    MarketplaceChangesDismissView,
    MarketplaceFetchView,
    MarketplaceListView,
    MarketplaceRefreshedView,
    MarketplaceRefreshView,
    MarketplaceRefusedView,
    MarketplaceRemoveView,
    MarketplaceReviewView,
    MarketplaceView,
)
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
    path("marketplaces/", MarketplaceListView.as_view(), name="marketplaces"),
    path("marketplaces/add/", MarketplaceAddView.as_view(), name="marketplace_add"),
    path("marketplaces/fetches/<str:fetch_id>/", MarketplaceFetchView.as_view(), name="marketplace_fetch"),
    path("marketplaces/fetches/<str:fetch_id>/done/", MarketplaceAddedView.as_view(), name="marketplace_added"),
    path("marketplaces/<int:pk>/", MarketplaceView.as_view(), name="marketplace"),
    path("marketplaces/refused/<str:fetch_id>/", MarketplaceRefusedView.as_view(), name="marketplace_refused"),
    path("marketplaces/<int:pk>/review/", MarketplaceReviewView.as_view(), name="marketplace_review"),
    path("marketplaces/<int:pk>/refresh/", MarketplaceRefreshView.as_view(), name="marketplace_refresh"),
    path("marketplaces/<int:pk>/refreshed/", MarketplaceRefreshedView.as_view(), name="marketplace_refreshed"),
    path("marketplaces/<int:pk>/remove/", MarketplaceRemoveView.as_view(), name="marketplace_remove"),
    path("marketplaces/changes/dismiss/", MarketplaceChangesDismissView.as_view(), name="marketplace_changes_dismiss"),
    path("<int:pk>/refresh/", PluginRefreshView.as_view(), name="refresh"),
    path("<int:pk>/refreshed/", PluginRefreshedView.as_view(), name="refreshed"),
    path("<int:pk>/status/", PluginStatusView.as_view(), name="set_status"),
    path("<int:pk>/remove/", PluginRemoveView.as_view(), name="remove"),
    path("<int:pk>/skills/<str:name>/raw/<path:path>", PluginSkillRawFileView.as_view(), name="skill_raw"),
]
