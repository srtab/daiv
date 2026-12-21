import functools
import logging
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.db import Error as DatabaseError
from django.utils import timezone, translation
from django.utils.deprecation import MiddlewareMixin

from core.models import SiteConfiguration
from core.site_settings import site_settings

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("daiv.accounts")

RENEWED_ON = "_renewed_on"


class SessionRenewalMiddleware(MiddlewareMixin):
    """Renew a signed-in session once a day, so it lasts SESSION_COOKIE_AGE from the last visit, not from sign-in."""

    def process_request(self, request):
        today = timezone.now().date().isoformat()
        if SESSION_KEY in request.session and request.session.get(RENEWED_ON) != today:
            request.session[RENEWED_ON] = today


class TimeZoneAndLanguageMiddleware(MiddlewareMixin):
    """Render a request in the instance's time zone and its reader's language, both from one configuration read for
    each request, so a saved one applies at the next. The reader's language is the signed-in person's, English for a
    sessionless API call, else the instance default. A view's ``page_language`` overrides it, the response names it in
    ``Content-Language``, and the thread is left in the default zone and language once the response is built."""

    def process_request(self, request):
        get_config = functools.cache(SiteConfiguration.get_cached)
        timezone.activate(site_settings.activation_tzinfo(get_config))
        translation.activate(self._reader_language(request, get_config))

    def process_view(self, request, view_func, view_args, view_kwargs):
        if page_language := getattr(getattr(view_func, "view_class", view_func), "page_language", None):
            translation.activate(page_language)

    def process_response(self, request, response):
        response.headers.setdefault("Content-Language", translation.get_language())
        translation.deactivate()
        timezone.deactivate()
        return response

    @staticmethod
    def _reader_language(request, get_config: Callable[[], SiteConfiguration | None]) -> str:
        try:
            user = request.user
            signed_in = user.is_authenticated
        except DatabaseError:
            logger.warning("Could not read the signed-in user; using the instance default", exc_info=True)
            return site_settings.reader_language(get_config=get_config)
        if signed_in:
            return site_settings.reader_language(user.language, get_config)
        if request.path_info.startswith("/api/"):
            return settings.LANGUAGE_CODE
        return site_settings.reader_language(get_config=get_config)
