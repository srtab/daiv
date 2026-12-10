from django.urls import path
from django.views.generic import RedirectView

from sessions.views import (
    RunArtifactDetailView,
    RunArtifactRawView,
    RunDownloadMarkdownView,
    SessionDetailView,
    SessionListView,
    SessionMergeRequestRedirectView,
    SessionRepoChoicesView,
    SessionSpendChoicesView,
    SessionStreamView,
    ToolResultMediaRawView,
)

urlpatterns = [
    path("", SessionListView.as_view(), name="session_list"),
    # Specific "new/*" and "stream/" routes precede the slug catch-all so they match first.
    path("new/", RedirectView.as_view(pattern_name="session_new_chat", permanent=True), name="session_new"),
    path("new/chat/", SessionDetailView.as_view(), name="session_new_chat"),
    path("stream/", SessionStreamView.as_view(), name="session_stream"),
    path("spend-choices/<str:key>/", SessionSpendChoicesView.as_view(), name="session_spend_choices"),
    path("repo-choices/", SessionRepoChoicesView.as_view(), name="session_repo_choices"),
    path("<slug:thread_id>/", SessionDetailView.as_view(), name="session_detail"),
    path("<slug:thread_id>/merge-request/", SessionMergeRequestRedirectView.as_view(), name="session_merge_request"),
    path(
        "<slug:thread_id>/runs/<uuid:pk>/download/md/",
        RunDownloadMarkdownView.as_view(),
        name="session_run_download_md",
    ),
    path("<slug:thread_id>/artifacts/<uuid:pk>/", RunArtifactDetailView.as_view(), name="session_artifact_detail"),
    path("<slug:thread_id>/artifacts/<uuid:pk>/raw/", RunArtifactRawView.as_view(), name="session_artifact_raw"),
    path("<slug:thread_id>/tool-media/<uuid:pk>/", ToolResultMediaRawView.as_view(), name="session_tool_media"),
]
