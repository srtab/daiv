from django.urls import path, reverse_lazy
from django.utils.text import format_lazy
from django.views.generic import RedirectView

app_name = "runs"

urlpatterns = [
    path(
        "new/",
        RedirectView.as_view(url=format_lazy("{}?mode=handoff", reverse_lazy("session_new_chat")), permanent=True),
        name="agent_run_new",
    )
]
