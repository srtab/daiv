import logging
from hashlib import sha256

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.urls import reverse

from codebase.base import GitPlatform
from codebase.clients import RepoClient
from codebase.clients.base import WebhookSetupResult
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog
from core.conf import settings as core_settings
from core.utils import build_uri
from webhooks.conf import settings

logger = logging.getLogger("daiv.webhooks")

RECHECK_INTERVAL = 60 * 60


class Command(BaseCommand):
    help = "Set webhooks for all repositories with optional secret token for validation."

    def add_arguments(self, parser):
        parser.add_argument(
            "--base-url",
            type=str,
            help=f"Base URL of DAIV webapp, i.e. {core_settings.EXTERNAL_URL.encoded_string()}",
            default=core_settings.EXTERNAL_URL.encoded_string(),
        )
        parser.add_argument(
            "--disable-ssl-verification", action="store_true", help="Disable SSL verification for webhook"
        )
        parser.add_argument(
            "--secret-token", type=str, help="Secret token for webhook validation (overrides settings)", default=None
        )
        parser.add_argument(
            "--update", action="store_true", help="Update existing webhooks in addition to creating new ones"
        )
        parser.add_argument("--repo-id", type=str, help="Restrict setup to a specific repository ID", default=None)
        parser.add_argument(
            "--skip-recently-checked",
            action="store_true",
            help="Take the repositories from the catalog the access sync keeps, listing them live only when it is "
            "empty, and skip those whose webhook this option saw within the last hour (ignored with --update or "
            "--repo-id)",
        )

    def handle(self, *args, **options):
        if codebase_settings.CLIENT == GitPlatform.GITHUB:
            logger.warning(
                "GitHub webhooks must be set on the GitHub App configuration: "
                "https://docs.daivagent.com/latest/getting-started/platform-setup/#github-app-permissions-and-events"
            )
            return

        repo_client = RepoClient.create_instance()
        # Use secret token from command line or from settings
        secret_token = options["secret_token"]
        if not secret_token and settings.GITLAB_WEBHOOK_SECRET:
            secret_token = settings.GITLAB_WEBHOOK_SECRET.get_secret_value()

        update = options["update"]
        callback_url = build_uri(options["base_url"], reverse("api:gitlab_callback"))

        remember = options["skip_recently_checked"] and not update and not options["repo_id"]
        if options["repo_id"]:
            slugs = [repo_client.get_repository(options["repo_id"]).slug]
        elif remember and (catalogued := self._catalogued_slugs()):
            slugs = catalogued
        else:
            slugs = [project.slug for project in repo_client.list_repositories()]

        markers: dict[str, str] = {}
        if remember:
            url_digest = sha256(callback_url.encode()).hexdigest()[:16]
            markers = {slug: f"webhooks:checked:{slug}:{url_digest}" for slug in slugs}
            checked = cache.get_many(markers.values())
            slugs = [slug for slug in slugs if markers[slug] not in checked]

        for slug in slugs:
            result = repo_client.set_repository_webhooks(
                slug,
                callback_url,
                enable_ssl_verification=not options["disable_ssl_verification"],
                secret_token=secret_token,
                update=update,
            )
            if result == WebhookSetupResult.CREATED:
                logger.info("Created webhook for %s.", slug)
            elif result == WebhookSetupResult.UPDATED:
                logger.info("Updated webhook for %s.", slug)
            else:
                logger.debug("Webhook already exists for %s, skipping.", slug)
            if remember:
                cache.set(markers[slug], True, timeout=RECHECK_INTERVAL)
        logger.info("All webhooks set successfully.")

    def _catalogued_slugs(self) -> list[str]:
        """The slugs of the repositories the access sync last catalogued for the configured platform."""
        return list(
            RepositoryCatalog.objects
            .filter(provider=codebase_settings.CLIENT.value)
            .order_by("slug")
            .values_list("slug", flat=True)
        )
