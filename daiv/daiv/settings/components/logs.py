from decouple import Choices, config

LOGGING_LEVEL = config(
    "DJANGO_LOGGING_LEVEL", default="WARNING", cast=Choices(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
)

LOGGING: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"suppress_cancelled_error": {"()": "core.log_filters.SuppressCancelledError"}},
    "formatters": {
        "verbose": {"format": "[%(asctime)s] %(levelname)s - %(name)s - %(message)s", "datefmt": "%d-%m-%Y:%H:%M:%S %z"}
    },
    "handlers": {"console": {"level": "DEBUG", "class": "logging.StreamHandler", "formatter": "verbose"}},
    "loggers": {
        "": {"level": LOGGING_LEVEL, "handlers": ["console"]},
        "daiv": {"level": "DEBUG", "handlers": ["console"], "propagate": False},
        # At INFO httpx logs every URL with its query, where a signed URL holds its credential.
        "httpx": {"level": "WARNING"},
        "httpx2": {"level": "WARNING"},
        # Its warnings and tracebacks hold whole URLs, where a server may keep a secret; DAIV logs its own error.
        "mcp.client": {"level": "CRITICAL"},
        "asyncio": {"handlers": ["console"], "filters": ["suppress_cancelled_error"], "propagate": False},
        "concurrent.futures": {"handlers": ["console"], "filters": ["suppress_cancelled_error"], "propagate": False},
    },
}
