"""How the pages word what they say of a skill."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.formats import number_format
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext, ngettext

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from accounts.models import User


class SkillWording:
    @staticmethod
    def other_owner(owner: User | None, viewer: User) -> str:
        """The name of ``owner``; empty when that is ``viewer``, or nobody."""
        return "" if owner is None or owner == viewer else owner.name or owner.email

    @staticmethod
    def with_name(name: str, *texts: str, **names: str) -> SafeString:
        """``texts`` as one, with ``name`` set as code in place of ``{name}``, and ``names`` in place of theirs."""
        code = format_html("<code>{}</code>", name)
        return format_html_join(" ", "{}", ((format_html(text, name=code, **names),) for text in texts))

    @staticmethod
    def uses_in_30_days(count: int) -> str:
        """In a list."""
        if not count:
            return gettext("Not used in 30 days")
        text = ngettext("%(count)s use in 30 days", "%(count)s uses in 30 days", count)
        return text % {"count": number_format(count)}

    @staticmethod
    def times_used(count: int, *, has_older: bool) -> str:
        """On the skill's page. ``has_older`` is whether it was used before the 30 days ``count`` is of."""
        if count:
            text = ngettext("%(count)s time in 30 days", "%(count)s times in 30 days", count)
            return text % {"count": number_format(count)}
        return gettext("Not in 30 days") if has_older else gettext("Never")
