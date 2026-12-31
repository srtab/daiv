from django.urls import path

from dashboard.views import (
    DashboardView,
    InsightsImpactAccountsView,
    InsightsImpactAccountView,
    InsightsImpactView,
    InsightsSpendView,
    InsightsView,
    ScheduleDetailView,
    ScheduleListView,
    ServiceAccountDetailView,
    SidebarListsView,
    SpendExportView,
)

urlpatterns = [
    path("", DashboardView.as_view(), name="dashboard"),
    path("insights/", InsightsView.as_view(), name="insights"),
    path("insights/impact/", InsightsImpactView.as_view(), name="insights_impact"),
    path("insights/impact/accounts/", InsightsImpactAccountsView.as_view(), name="insights_impact_accounts"),
    path("insights/impact/accounts/<int:pk>/", InsightsImpactAccountView.as_view(), name="insights_impact_account"),
    path("insights/spend/", InsightsSpendView.as_view(), name="insights_spend"),
    path("insights/spend/export.csv", SpendExportView.as_view(), name="insights_spend_export"),
    path("sidebar/lists/", SidebarListsView.as_view(), name="sidebar_lists"),
    path("schedules/", ScheduleListView.as_view(), name="schedule_list"),
    path("schedules/<int:pk>/", ScheduleDetailView.as_view(), name="schedule_detail"),
    path("service-accounts/<int:pk>/", ServiceAccountDetailView.as_view(), name="service_account_detail"),
]
