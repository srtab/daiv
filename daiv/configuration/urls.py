from django.urls import path

from configuration.views import MOVED_GROUPS, MovedGroupView, SiteConfigurationGroupView, SiteConfigurationIndexView

urlpatterns = [
    path("", SiteConfigurationIndexView.as_view(), name="site_configuration_index"),
    *(path(f"{key}/", MovedGroupView.as_view(pattern_name=url_name)) for key, url_name in MOVED_GROUPS.items()),
    path("<slug:group_key>/", SiteConfigurationGroupView.as_view(), name="site_configuration"),
]
