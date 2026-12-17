from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _

from get_docker_secret import get_docker_secret

from core.constants import DEFAULT_TIME_ZONE
from core.validators import TimeZoneValidator
from daiv.settings.components import PROJECT_DIR

LANGUAGES = (("pt", _("Portuguese")), ("en", _("English")))
LANGUAGE_CODE = "en"

TIME_ZONE = get_docker_secret("DAIV_TIME_ZONE", default=None)
if TIME_ZONE is None:
    TIME_ZONE = DEFAULT_TIME_ZONE
if TIME_ZONE not in TimeZoneValidator.names():
    raise ImproperlyConfigured(
        f"DAIV_TIME_ZONE is {TIME_ZONE!r}, which is not an IANA time zone such as Europe/Lisbon."
    )
USE_TZ = True

USE_THOUSAND_SEPARATOR = True

LOCALE_PATHS = (
    PROJECT_DIR / "accounts" / "locale",
    PROJECT_DIR / "codebase" / "locale",
    PROJECT_DIR / "schedules" / "locale",
)
