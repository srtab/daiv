TESTING = True

# I18N

LANGUAGES = (("pt", "Portuguese"), ("en", "English"))
LANGUAGE_CODE = "en"

# WAGTAIL

WAGTAIL_CONTENT_LANGUAGES = LANGUAGES
WAGTAILADMIN_PERMITTED_LANGUAGES = LANGUAGES

# Use memory database to run tests faster

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}


# Use memory cache to run tests faster

CACHES = {
    "default": {"BACKEND": "core.cache.LocMemCache"},
    "sessions": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}


# In-memory media, and simple static file storage to avoid the manifest requirement in tests

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


# Use simpler hashes to run tests faster

PASSWORD_HASHERS = ("django.contrib.auth.hashers.MD5PasswordHasher",)


# ignore emails

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


# TASKS

# Bound by ``components/tasks.py``: split-settings execs every component into one namespace.
_production_tasks = TASKS["default"]  # ty: ignore[unresolved-reference]  # noqa: F821

TASKS = {"default": {**_production_tasks, "BACKEND": "core.backends.immediate.ImmediateBackend"}}


# LOGGING

LOGGING = {
    "version": 1,
    "disable_existing_loggers": True,
    "handlers": {"null": {"class": "logging.NullHandler"}},
    "loggers": {"": {"level": "NOTSET", "handlers": ["null"]}},
}
