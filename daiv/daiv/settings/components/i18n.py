from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _

from get_docker_secret import get_docker_secret

from core.constants import DEFAULT_TIME_ZONE
from core.validators import time_zone_names
from daiv.settings.components import PROJECT_DIR

LANGUAGES = (("pt", _("Portuguese")), ("en", _("English")))
LANGUAGE_CODE = "en"

_instance_language = get_docker_secret("DAIV_LANGUAGE", default=None)
if _instance_language is not None and _instance_language not in dict(LANGUAGES):
    raise ImproperlyConfigured(
        f"DAIV_LANGUAGE is {_instance_language!r}, which is not a language DAIV ships: "
        f"{', '.join(code for code, _label in LANGUAGES)}."
    )

TIME_ZONE = get_docker_secret("DAIV_TIME_ZONE", default=DEFAULT_TIME_ZONE)
if TIME_ZONE not in time_zone_names():
    raise ImproperlyConfigured(
        f"DAIV_TIME_ZONE is {TIME_ZONE!r}, which is not an IANA time zone such as Europe/Lisbon."
    )
USE_TZ = True

USE_THOUSAND_SEPARATOR = True

FORMAT_MODULE_PATH = "daiv.formats"

LOCALE_PATHS = (PROJECT_DIR / "daiv" / "locale",)
