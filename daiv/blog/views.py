from urllib.parse import urljoin

from django.conf import settings
from django.http import Http404
from django.urls import reverse

from dashboard import landing
from dashboard.views import LandingPageView

from blog import posts
from daiv import CANONICAL_ORIGIN


def _status(post: posts.Post) -> str | None:
    if post.draft:
        return "Draft"
    if not post.is_published(posts.today()):
        return "Scheduled"
    return None


class _BlogPageView(LandingPageView):
    def get_context_data(self, **kwargs):
        return super().get_context_data(
            home_url=CANONICAL_ORIGIN + reverse("homepage"),
            blog_url=CANONICAL_ORIGIN + reverse("blog:index"),
            logo_url=urljoin(CANONICAL_ORIGIN, "/web-app-manifest-512x512.png"),
            **kwargs,
        )


class BlogIndexView(_BlogPageView):
    template_name = "blog/index.html"
    extra_context = {
        "blog_description": (
            "Experiments, numbers and design notes from building DAIV, an open-source, self-hosted coding agent for "
            "GitLab and GitHub."
        ),
        "definition": landing.DEFINITION,
    }

    def get_context_data(self, **kwargs):
        visible = posts.visible_posts(include_unpublished=settings.DEBUG)
        if not visible:
            raise Http404("No blog posts yet")
        return super().get_context_data(posts=[(post, _status(post)) for post in visible], **kwargs)


class BlogPostView(_BlogPageView):
    template_name = "blog/post.html"

    def get_context_data(self, **kwargs):
        post = posts.get_visible_post(kwargs["slug"], include_unpublished=settings.DEBUG)
        if post is None:
            raise Http404("No blog post with that name")
        return super().get_context_data(post=post, status=_status(post), **kwargs)
