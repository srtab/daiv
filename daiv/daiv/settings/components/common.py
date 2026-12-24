from pathlib import Path

from decouple import Csv, config
from get_docker_secret import get_docker_secret

DEBUG = config("DJANGO_DEBUG", default=False, cast=bool)

SECRET_KEY = get_docker_secret("DJANGO_SECRET_KEY", safe=False)
ALLOWED_HOSTS = config("DJANGO_ALLOWED_HOSTS", default="*", cast=Csv())
SITE_ID = 1

# Application definition

LOCAL_APPS = [
    "accounts",
    "automation",
    "blog",
    "chat",
    "codebase",
    "configuration",
    "core",
    "dashboard",
    "mcp_api",
    "mcp_connectors",
    "memory",
    "notifications",
    "plugins",
    "sandbox_envs",
    "schedules",
    "sessions",
    "skills",
    "slash_commands",
    "webhooks",
]

THIRD_PARTY_APPS = [
    "crontask",
    "django_extensions",
    "django_filters",
    "django_tasks_db",
    "oauth2_provider",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.github",
    "allauth.socialaccount.providers.gitlab",
    "allauth.mfa",
]

DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
]

INSTALLED_APPS = LOCAL_APPS + THIRD_PARTY_APPS + DJANGO_APPS


MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.TimeZoneAndLanguageMiddleware",
    "accounts.middleware.SessionRenewalMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]


# TEMPLATE CONFIGURATION - https://docs.djangoproject.com/en/dev/ref/settings/#templates

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "notifications.context_processors.unread_notification_count",
                "dashboard.context_processors.nav",
                "blog.context_processors.blog",
                "codebase.context_processors.git_platform",
                "core.context_processors.build_info",
                "core.context_processors.provider_health",
            ]
        },
    }
]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

ROOT_URLCONF = "daiv.urls"

WSGI_APPLICATION = "daiv.wsgi.application"


# Password validation

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    # https://random-ize.com/how-long-to-hack-pass/
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 9}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# Auth settings

AUTH_USER_MODEL = "accounts.User"


# SESSION

SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "sessions"
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30  # 30 days, renewed daily while signed in (accounts.middleware)
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_NAME = config("DJANGO_SESSION_COOKIE_NAME", default="__Secure-sessionid")
SESSION_COOKIE_SECURE = True

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"


# Upload size limit (default 2.5 MB is too small for GitLab webhook payloads)
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB


# SECURITY - https://docs.djangoproject.com/en/dev/ref/middleware/#module-django.middleware.security

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
SECURE_HSTS_SECONDS = 31536000
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
# Use CSRF in session instead of cookie: https://docs.djangoproject.com/en/dev/ref/csrf/
CSRF_USE_SESSIONS = True
X_FRAME_OPTIONS = "DENY"

# Reverse proxies in front of DAIV. Set 0 when there are none, or clients pick their rate-limit IP via X-Forwarded-For.
ALLAUTH_TRUSTED_PROXY_COUNT = NINJA_NUM_PROXIES = config("DJANGO_TRUSTED_PROXY_COUNT", default=1, cast=int)


# STATIC FILES - https://docs.djangoproject.com/en/dev/ref/settings/#static-files

STATIC_URL = "/static/"
STATIC_ROOT = Path.home() / "data" / "static"
STATICFILES_DIRS = [Path(__file__).resolve().parents[2] / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
WHITENOISE_ROOT = Path(__file__).resolve().parents[2] / "public"

# MEDIA FILES - must be shared between the web and worker containers.

MEDIA_ROOT = Path.home() / "data" / "media"


# EMAIL

EMAIL_BACKEND = config("EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = config("EMAIL_HOST", default="localhost")
EMAIL_PORT = config("EMAIL_PORT", default=25, cast=int)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = get_docker_secret("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=False, cast=bool)
EMAIL_TIMEOUT = config("EMAIL_TIMEOUT", default=10, cast=int)
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="noreply@daiv.dev")
