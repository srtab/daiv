from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin

from core.site_settings import site_settings


class TimeZoneMiddleware(MiddlewareMixin):
    """Read and show a request's times in the instance's time zone, read for each request so a saved one applies at
    the next, and leave the thread in the default zone once the response is built."""

    def process_request(self, request):
        timezone.activate(site_settings.activation_tzinfo())

    def process_response(self, request, response):
        timezone.deactivate()
        return response
