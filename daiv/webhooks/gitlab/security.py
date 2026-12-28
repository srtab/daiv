import logging
from typing import TYPE_CHECKING

from django.utils.crypto import constant_time_compare

from webhooks.conf import settings

if TYPE_CHECKING:
    from django.http import HttpRequest

logger = logging.getLogger("daiv.webhooks")


def validate_gitlab_webhook(request: HttpRequest) -> bool:
    """
    Validate GitLab webhook by checking the X-Gitlab-Token header against the configured secret.

    Args:
        request: The HTTP request containing the webhook payload

    Returns:
        True if the webhook is valid, False otherwise, including when no secret is configured
    """
    if not settings.GITLAB_WEBHOOK_SECRET:
        logger.warning("GitLab webhook validation failed: CODEBASE_GITLAB_WEBHOOK_SECRET is not configured")
        return False

    token = request.headers.get("X-Gitlab-Token")
    if not token:
        logger.warning("GitLab webhook validation failed: Missing X-Gitlab-Token header")
        return False

    is_valid = constant_time_compare(token, settings.GITLAB_WEBHOOK_SECRET.get_secret_value())

    if is_valid:
        logger.debug("GitLab webhook validation successful")
    else:
        logger.warning("GitLab webhook validation failed: Invalid token")

    return is_valid
