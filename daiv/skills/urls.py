from django.urls import path
from django.views.generic import RedirectView

from skills.views import (
    OldSkillAddressView,
    SkillDeleteView,
    SkillListView,
    SkillRawFileView,
    SkillStatusView,
    SkillUploadCheckView,
    SkillUploadView,
    SkillZipDownloadView,
)

app_name = "skills"

# An uploaded skill and a built-in one may share a name, so each page has a path for either.
SKILL_PATHS = ("uploaded/<int:pk>/", "built-in/<slug:name>/")

# ``daiv/urls.py`` adds the page itself and its tabs to this namespace: their views live in apps above this one.
urlpatterns = [
    path("", SkillListView.as_view(), name="list"),
    path("upload/", SkillUploadView.as_view(), name="upload"),
    path("upload/check/", SkillUploadCheckView.as_view(), name="upload_check"),
    *(path(f"{skill}raw/<path:path>", SkillRawFileView.as_view(), name="raw") for skill in SKILL_PATHS),
    *(path(f"{skill}files/", RedirectView.as_view(pattern_name="skills:detail")) for skill in SKILL_PATHS),
    *(path(f"{skill}status/", SkillStatusView.as_view(), name="status") for skill in SKILL_PATHS),
    path("uploaded/<int:pk>/delete/", SkillDeleteView.as_view(), name="delete"),
    path("uploaded/<int:pk>/download/", SkillZipDownloadView.as_view(), name="download"),
]

# Last: their name takes any word.
old_address_patterns = [
    path("<slug:name>/", OldSkillAddressView.as_view()),
    path("<slug:name>/files/", OldSkillAddressView.as_view()),
    *(path(f"<slug:name>/{tab}/", OldSkillAddressView.as_view(tab=tab)) for tab in ("models", "usage")),
]
