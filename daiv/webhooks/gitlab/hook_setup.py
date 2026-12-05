"""Setting DAIV's webhook on GitLab repositories: the ``setup_webhooks`` command and its scheduled run."""

import logging
from hashlib import sha256

from django.core.cache import cache
from django.urls import reverse

from codebase.clients import RepoClient
from codebase.clients.base import WebhookSetupResult
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog
from core.conf import settings as core_settings
from core.utils import build_uri
from webhooks.conf import settings

logger = logging.getLogger("daiv.webhooks")

RECHECK_INTERVAL = 60 * 60


def callback_url(base_url: str | None = None) -> str:
    """The GitLab callback URL under ``base_url``, DAIV's external URL by default."""
    return build_uri(base_url or core_settings.EXTERNAL_URL.encoded_string(), reverse("api:gitlab_callback"))


def default_secret_token() -> str | None:
    return settings.GITLAB_WEBHOOK_SECRET.get_secret_value() if settings.GITLAB_WEBHOOK_SECRET else None


def set_webhook(
    client: RepoClient,
    slug: str,
    url: str,
    *,
    enable_ssl_verification: bool,
    secret_token: str | None,
    update: bool = False,
) -> None:
    """Create ``slug``'s webhook if it has none, or update it with ``update``, and log what happened."""
    result = client.set_repository_webhooks(
        slug, url, enable_ssl_verification=enable_ssl_verification, secret_token=secret_token, update=update
    )
    if result == WebhookSetupResult.CREATED:
        logger.info("Created webhook for %s.", slug)
    elif result == WebhookSetupResult.UPDATED:
        logger.info("Updated webhook for %s.", slug)
    else:
        logger.debug("Webhook already exists for %s, skipping.", slug)


def set_unchecked_webhooks(*, enable_ssl_verification: bool) -> None:
    """Set the webhook of every repository whose webhook this has not found or set within ``RECHECK_INTERVAL``.

    The repositories come from the fresh catalog the access sync keeps, and from GitLab only while it has none, so a
    new repository gets its webhook once the access sync has catalogued it. A repository that fails is not remembered.
    """
    client = RepoClient.create_instance()
    url = callback_url()
    catalogued = RepositoryCatalog.objects.fresh().filter(provider=codebase_settings.CLIENT.value)  # ty: ignore[missing-attribute]
    slugs = list(catalogued.order_by("slug").values_list("slug", flat=True)) or [
        repository.slug for repository in client.list_repositories()
    ]
    url_digest = sha256(url.encode()).hexdigest()[:16]
    markers = {slug: f"webhooks:checked:{slug}:{url_digest}" for slug in slugs}
    checked = cache.get_many(markers.values())
    secret_token = default_secret_token()
    for slug, marker in markers.items():
        if marker in checked:
            continue
        set_webhook(client, slug, url, enable_ssl_verification=enable_ssl_verification, secret_token=secret_token)
        cache.set(marker, True, timeout=RECHECK_INTERVAL)
