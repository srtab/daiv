from django.urls import path
from django.views.generic import RedirectView

app_name = "runs"

urlpatterns = [
    path("new/", RedirectView.as_view(pattern_name="session_new_chat", permanent=True), name="agent_run_new")
]
