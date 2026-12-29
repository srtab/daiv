"""How the pages set a skill's name in what they say of it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.html import format_html, format_html_join

if TYPE_CHECKING:
    from django.utils.safestring import SafeString


class SkillWording:
    @staticmethod
    def with_name(name: str, *texts: str, **names: str) -> SafeString:
        """``texts`` as one, with ``name`` set as code in place of ``{name}``, and ``names`` in place of theirs."""
        code = format_html("<code>{}</code>", name)
        return format_html_join(" ", "{}", ((format_html(text, name=code, **names),) for text in texts))
