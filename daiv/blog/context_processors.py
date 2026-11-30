import logging
from typing import Any

from django.conf import settings
from django.utils.functional import SimpleLazyObject

from blog import posts

logger = logging.getLogger("daiv.blog")


def _visible_posts() -> tuple[posts.Post, ...]:
    try:
        return posts.visible_posts(include_unpublished=settings.DEBUG)
    except Exception:
        logger.exception("The blog posts failed to load, so the blog links are hidden")
        return ()


def blog(request) -> dict[str, Any]:
    """The blog's links, resolved only when a template asks (the landing nav, footer and homepage)."""
    visible = SimpleLazyObject(_visible_posts)
    return {
        "blog_has_posts": SimpleLazyObject(lambda: bool(visible)),
        "blog_latest_post": SimpleLazyObject(lambda: visible[0] if visible else None),
    }
