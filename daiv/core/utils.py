import asyncio
import hashlib
import logging
from functools import wraps
from inspect import Signature, signature
from urllib.parse import urlparse, urlunparse

from django.contrib.sites.models import Site
from django.core.cache import cache
from django.utils.http import url_has_allowed_host_and_scheme

from redis.exceptions import LockError, LockNotOwnedError

logger = logging.getLogger("daiv.core")


def short_model_name(spec: str) -> str:
    """``spec``'s model name without its ``provider:`` prefix or ``org/`` path, as compact labels show it."""
    if not spec:
        return ""
    name = spec.split(":", 1)[1] if ":" in spec else spec
    return name.rsplit("/", 1)[-1] or name


def build_absolute_url(path: str) -> str:
    """Build an absolute https:// URL from a relative path using the current Site domain."""
    site = Site.objects.get_current()
    return f"https://{site.domain}{path}"


def prefixed_email_subject(subject: str) -> str:
    """Prepend the current Site name as a bracketed prefix, e.g. ``[DAIV] Welcome``.

    Idempotent: safe to call on already-prefixed subjects. Returns the subject unchanged
    when the Site has no name or the Sites framework is misconfigured, so a missing Site
    row never breaks email delivery.
    """
    try:
        site = Site.objects.get_current()
    except Site.DoesNotExist:
        logger.warning("Site.objects.get_current() failed; sending email with unprefixed subject")
        return subject
    if not site.name:
        return subject
    prefix = f"[{site.name}] "
    if subject.startswith(prefix):
        return subject
    return f"{prefix}{subject}"


def safe_next(request, fallback: str) -> str:
    """The POSTed ``next`` when it is a path on this site, else ``fallback``, so a redirect never leaves the site."""
    next_url = request.POST.get("next", "")
    if next_url.startswith("/") and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return fallback


def is_htmx(request) -> bool:
    """True when the request was issued by HTMX (carries the ``HX-Request`` header).

    Shared by views that serve a results-only fragment to HTMX and the full page
    otherwise (e.g. ``SessionListView``, the ``sandbox_envs`` env views).
    """
    return request.headers.get("HX-Request") == "true"


def build_uri(uri: str, path: str):
    """
    Build a URI by appending a path to the given URI.
    Ensures there is exactly one slash between the URI and path.
    """
    uri_parts = list(urlparse(uri))
    # Strip trailing slashes from the path component
    uri_parts[2] = uri_parts[2].rstrip("/")
    # Strip leading slashes from the new path
    clean_path = path.lstrip("/")
    # Add a single slash between URI and path
    uri_parts[2] = f"{uri_parts[2]}/{clean_path}"
    return urlunparse(uri_parts)


# Locks must expire: a holder killed mid-run strands the key in Redis forever, and every later
# run is then skipped as "already processing" while still reporting success.
DEFAULT_LOCK_TIMEOUT = 3600


def _format_lock_key(func, sig: Signature | None, key: str, args: tuple, kwargs: dict) -> str:
    """Render ``key`` against the call, so ``{repo_id}`` resolves however the caller passed it.

    Binding to the signature is what makes a named field work for a positional call — tasks are
    enqueued both ways. ``sig`` is ``None`` for an empty key, which formats to no suffix.
    """
    if sig is None:
        return f"{func.__name__}:"
    bound = sig.bind_partial(*args, **kwargs)
    bound.apply_defaults()
    return f"{func.__name__}:{key.format(*args, **bound.arguments)}"


def locked_task(key: str = "", blocking: bool = False, timeout: float = DEFAULT_LOCK_TIMEOUT):
    """
    A decorator that ensures a task is executed with a distributed lock to prevent concurrent execution.

    Args:
        key (str): A format string that will be used to generate the lock key. The format string can reference
                  positional and keyword arguments passed to the decorated function. Default is empty string.
        blocking (bool): If True, wait for the lock to be released. If False, raise LockError if lock is held.
                        Default is False.
        timeout (float): Seconds after which the lock expires on its own; must be positive. Size it above
                        the task's worst-case runtime, since expiring mid-run allows a concurrent run.

    Example:
        @task
        @locked_task(key="{repo_id}:{issue_iid}")  # Lock key will be: "task_name:repo123:issue456"
        def process_issue(repo_id: str, issue_iid: int):
            pass

    The lock is implemented using Django's cache backend, making it work in a distributed environment.
    If blocking=False and the lock is held, the task will be skipped with a warning message.
    """
    if timeout is None or timeout <= 0:
        raise ValueError(f"locked_task timeout must be a positive number of seconds, got {timeout!r}")

    def decorator(func):
        sig = signature(func) if key else None

        if asyncio.iscoroutinefunction(func):  # ty: ignore[deprecated]

            @wraps(func)
            async def async_wrapper(*args, **kwargs):
                lock_key = _format_lock_key(func, sig, key, args, kwargs)
                try:
                    with cache.lock(lock_key, timeout=timeout, blocking=blocking):  # ty: ignore[missing-attribute]
                        return await func(*args, **kwargs)
                # Raised on release, and must precede its LockError superclass to not read as a skip.
                except LockNotOwnedError:
                    logger.error("Task outran its %ss lock, concurrent runs were possible: %s", timeout, lock_key)
                    return
                except LockError:
                    logger.warning("Ignored task, already processing: %s", lock_key)
                    return

            return async_wrapper
        else:

            @wraps(func)
            def wrapper(*args, **kwargs):
                lock_key = _format_lock_key(func, sig, key, args, kwargs)
                try:
                    with cache.lock(lock_key, timeout=timeout, blocking=blocking):  # ty: ignore[missing-attribute]
                        return func(*args, **kwargs)
                # Raised on release, and must precede its LockError superclass to not read as a skip.
                except LockNotOwnedError:
                    logger.error("Task outran its %ss lock, concurrent runs were possible: %s", timeout, lock_key)
                    return
                except LockError:
                    logger.warning("Ignored task, already processing: %s", lock_key)
                    return

            return wrapper

    return decorator


def generate_uuid(input_string: str) -> str:
    """
    Generate a deterministic UUID from a string.
    """
    input_bytes = str(input_string).encode("utf-8")
    return hashlib.md5(input_bytes).hexdigest()  # noqa: S324
