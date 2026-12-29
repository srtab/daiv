from django.urls import path

from skills.views import (
    OldSkillAddressView,
    SkillDeleteView,
    SkillDetailView,
    SkillFilesView,
    SkillListView,
    SkillStatusView,
    SkillUploadCheckView,
    SkillUploadView,
    SkillZipDownloadView,
)

app_name = "skills"

# An uploaded skill and a built-in one may share a name, so each page has a path for either.
SKILL_PATHS = ("uploaded/<int:pk>/", "built-in/<slug:name>/")

# ``daiv/urls.py`` adds the Models and Usage tabs to this namespace: their views live in apps above this one.
urlpatterns = [
    path("", SkillListView.as_view(), name="list"),
    path("upload/", SkillUploadView.as_view(), name="upload"),
    path("upload/check/", SkillUploadCheckView.as_view(), name="upload_check"),
    *(path(skill, SkillDetailView.as_view(), name="detail") for skill in SKILL_PATHS),
    *(path(f"{skill}files/", SkillFilesView.as_view(), name="files") for skill in SKILL_PATHS),
    *(path(f"{skill}status/", SkillStatusView.as_view(), name="status") for skill in SKILL_PATHS),
    path("uploaded/<int:pk>/delete/", SkillDeleteView.as_view(), name="delete"),
    path("uploaded/<int:pk>/download/", SkillZipDownloadView.as_view(), name="download"),
]

# Last: their name takes any word.
old_address_patterns = [
    path("<slug:name>/", OldSkillAddressView.as_view()),
    *(path(f"<slug:name>/{tab}/", OldSkillAddressView.as_view(tab=tab)) for tab in ("files", "models", "usage")),
]
