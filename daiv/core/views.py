from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import translation
from django.views import View
from django.views.i18n import JavaScriptCatalog

from daiv import BUILD_DATE, GIT_SHA, GIT_SHA_SHORT, __version__


class HealthCheckView(View):
    """
    Simple health check endpoint that returns 200 OK.
    """

    async def get(self, request, *args, **kwargs):
        return HttpResponse("OK", content_type="text/plain")


class VersionView(View):
    """
    Report the running build: package version plus the git SHA and build date stamped
    into the image at build time (empty when running from source).
    """

    async def get(self, request, *args, **kwargs):
        return JsonResponse({"version": __version__, "sha": GIT_SHA or None, "build_date": BUILD_DATE or None})


class JavaScriptCatalogView(JavaScriptCatalog):
    """
    Serve the script translations of the language the URL names, whatever the reader's own language, so a page
    loads its own language's catalog. The running build's version is cached until the next deploy; any other
    version, or a build from source, is revalidated on each load.
    """

    def get(self, request, *args, lang, version, **kwargs):
        if lang not in dict(settings.LANGUAGES):
            raise Http404
        with translation.override(lang):
            response = super().get(request, *args, **kwargs)
        response["Content-Language"] = lang
        immutable = bool(GIT_SHA_SHORT) and version == GIT_SHA_SHORT
        response["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return response
