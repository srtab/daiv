from django.urls import path

from schedules.views import (
    MCPServerUsageView,
    ScheduleCreateView,
    ScheduleDeleteView,
    ScheduleDuplicateView,
    ScheduleEditRedirectView,
    ScheduleNextRunsView,
    ScheduleRunNowView,
    ScheduleTemplateCreateView,
    ScheduleTemplateDeleteView,
    ScheduleTemplateListView,
    ScheduleTemplateUpdateView,
    ScheduleToggleView,
    ScheduleUnsubscribeView,
)

urlpatterns = [
    path("create/", ScheduleCreateView.as_view(), name="schedule_create"),
    path("next-runs/", ScheduleNextRunsView.as_view(), name="schedule_next_runs"),
    path("mcp-usage/<int:server_pk>/", MCPServerUsageView.as_view(), name="schedule_mcp_usage"),
    path("templates/", ScheduleTemplateListView.as_view(), name="schedule_template_list"),
    path("templates/create/", ScheduleTemplateCreateView.as_view(), name="schedule_template_create"),
    path("templates/<int:pk>/edit/", ScheduleTemplateUpdateView.as_view(), name="schedule_template_update"),
    path("templates/<int:pk>/delete/", ScheduleTemplateDeleteView.as_view(), name="schedule_template_delete"),
    path("<int:pk>/edit/", ScheduleEditRedirectView.as_view(), name="schedule_update"),
    path("<int:pk>/delete/", ScheduleDeleteView.as_view(), name="schedule_delete"),
    path("<int:pk>/toggle/", ScheduleToggleView.as_view(), name="schedule_toggle"),
    path("<int:pk>/run/", ScheduleRunNowView.as_view(), name="schedule_run_now"),
    path("<int:pk>/unsubscribe/", ScheduleUnsubscribeView.as_view(), name="schedule_unsubscribe"),
    path("<int:pk>/duplicate/", ScheduleDuplicateView.as_view(), name="schedule_duplicate"),
]
