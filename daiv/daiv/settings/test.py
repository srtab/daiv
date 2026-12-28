from decouple import config
from split_settings.tools import include

include(
    "components/common.py",
    "components/i18n.py",
    "components/tasks.py",
    "components/allauth.py",
    "components/oauth2.py",
    "components/testing.py",
)

if config("DAIV_LAYOUT_TESTS", cast=bool, default=False):
    import sentry_sdk

    # Sentry patches Django in production, so `make test-layout` opens the pages under its patches and sends nothing.
    include("components/sentry.py")
    sentry_sdk.get_client().transport = None
