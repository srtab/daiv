from django.contrib.auth import SESSION_KEY
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin

RENEWED_ON = "_renewed_on"


class SessionRenewalMiddleware(MiddlewareMixin):
    """Renew a signed-in session once a day, so it lasts SESSION_COOKIE_AGE from the last visit, not from sign-in."""

    def process_request(self, request):
        today = timezone.now().date().isoformat()
        if SESSION_KEY in request.session and request.session.get(RENEWED_ON) != today:
            request.session[RENEWED_ON] = today
