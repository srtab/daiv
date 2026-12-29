from django.contrib.sitemaps.views import sitemap
from django.urls import include, path

from blog.sitemaps import BlogIndexSitemap, BlogPostSitemap
from configuration.views import MemorySettingsView, SandboxSettingsView, SignInSettingsView, SkillModelsView
from dashboard.sitemaps import ComparisonSitemap, StaticSitemap
from dashboard.views import (
    ComparisonView,
    HomepageView,
    PluginSkillModelView,
    PluginSkillOverviewView,
    PluginSkillUsageView,
    PrivacyContactView,
    PrivacyView,
    SkillModelView,
    SkillOverviewView,
    SkillUsageView,
)
from mcp_api.oauth import AuthorizationView, oauth_metadata
from mcp_connectors.views import PluginPageView
from memory import urls as memory_urls
from notifications.views import UserChannelsView
from oauth2_provider import views as oauth2_views
from plugins import urls as plugins_urls
from sandbox_envs import urls as sandbox_envs_urls
from skills import urls as skills_urls

from accounts.views import PreferencesView
from core.views import HealthCheckView, JavaScriptCatalogView, VersionView
from daiv.api import api
from daiv.llms import llms_txt

oauth2_patterns = [
    path("authorize/", AuthorizationView.as_view(), name="authorize"),
    path("token/", oauth2_views.TokenView.as_view(), name="token"),
    path("revoke_token/", oauth2_views.RevokeTokenView.as_view(), name="revoke-token"),
]

# The skill page and its tabs join the skills namespace here: their views live in apps above skills.
skills_patterns = [
    *skills_urls.urlpatterns,
    *(path(skill, SkillOverviewView.as_view(), name="detail") for skill in skills_urls.SKILL_PATHS),
    *(path(f"{skill}model/", SkillModelView.as_view(), name="model") for skill in skills_urls.SKILL_PATHS),
    *(path(f"{skill}models/", SkillModelsView.as_view(), name="models") for skill in skills_urls.SKILL_PATHS),
    *(path(f"{skill}usage/", SkillUsageView.as_view(), name="usage") for skill in skills_urls.SKILL_PATHS),
    *skills_urls.old_address_patterns,
]

# These pages of a plugin and of its skills live in apps above plugins.
plugins_patterns = [
    *plugins_urls.urlpatterns,
    path("<int:pk>/", PluginPageView.as_view(), name="detail"),
    path("<int:pk>/skills/<str:name>/", PluginSkillOverviewView.as_view(), name="skill"),
    path("<int:pk>/skills/<str:name>/model/", PluginSkillModelView.as_view(), name="skill_model"),
    path("<int:pk>/skills/<str:name>/usage/", PluginSkillUsageView.as_view(), name="skill_usage"),
]

# Ahead of the memory routes: a repository's page takes any path.
memory_patterns = [path("settings/", MemorySettingsView.as_view(), name="settings"), *memory_urls.urlpatterns]

sandbox_envs_patterns = [
    *sandbox_envs_urls.urlpatterns,
    path("settings/", SandboxSettingsView.as_view(), name="settings"),
]

handler403 = "dashboard.views.permission_denied"
handler404 = "dashboard.views.page_not_found"

urlpatterns = [
    path("", HomepageView.as_view(), name="homepage"),
    path("compare/<slug:slug>/", ComparisonView.as_view(), name="comparison"),
    path("privacy/", PrivacyView.as_view(), name="privacy"),
    path("privacy/contact/", PrivacyContactView.as_view(), name="privacy_contact"),
    path("blog/", include("blog.urls")),
    path("accounts/", include("accounts.urls.allauth")),
    path("accounts/api-keys/", include("accounts.urls.api_keys")),
    path("accounts/channels/", UserChannelsView.as_view(), name="user_channels"),
    path("accounts/preferences/", PreferencesView.as_view(), name="preferences"),
    path("accounts/users/sign-in/", SignInSettingsView.as_view(), name="user_sign_in_settings"),
    path("accounts/users/", include("accounts.urls.users")),
    path("dashboard/", include("dashboard.urls")),
    path("dashboard/configuration/", include("configuration.urls")),
    path("dashboard/sessions/", include("sessions.urls")),
    path("dashboard/artifacts/", include("sessions.urls_artifacts")),
    path("dashboard/runs/", include("sessions.urls_runs", namespace="runs")),
    path("dashboard/notifications/", include("notifications.urls")),
    path(
        "dashboard/sandbox-envs/",
        include((sandbox_envs_patterns, sandbox_envs_urls.app_name), namespace="sandbox_envs"),
    ),
    path("dashboard/schedules/", include("schedules.urls")),
    path("dashboard/memory/", include((memory_patterns, memory_urls.app_name), namespace="memory")),
    path("dashboard/skills/", include((skills_patterns, skills_urls.app_name), namespace="skills")),
    path("dashboard/plugins/", include((plugins_patterns, plugins_urls.app_name), namespace="plugins")),
    path("dashboard/mcp-servers/", include("mcp_connectors.urls", namespace="mcp_connectors")),
    path("codebase/", include("codebase.urls")),
    path("api/", api.urls),
    path("oauth/", include((oauth2_patterns, "oauth2_provider"))),
    path(".well-known/oauth-authorization-server", oauth_metadata, name="oauth_metadata"),
    path("-/alive/", HealthCheckView.as_view(), name="health_check"),
    path("-/version/", VersionView.as_view(), name="version"),
    path("jsi18n/<slug:lang>/<slug:version>.js", JavaScriptCatalogView.as_view(), name="javascript-catalog"),
    path("llms.txt", llms_txt, name="llms_txt"),
    path(
        "sitemap.xml",
        sitemap,
        {
            "sitemaps": {
                "static": StaticSitemap,
                "comparisons": ComparisonSitemap,
                "blog": BlogIndexSitemap,
                "blog-posts": BlogPostSitemap,
            }
        },
        name="sitemap",
    ),
]
