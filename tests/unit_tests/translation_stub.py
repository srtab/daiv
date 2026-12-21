"""A fake locale for asserting template strings reach the page translated.

A stub rather than a real locale because ``.mo`` files are gitignored and CI runs
``make test`` without ``compilemessages``, so no compiled catalog exists there.

A request activates its reader's language, so a page test installs the stub under a
shipped code, such as ``pt``, that its reader reads in. That hides Django's own catalog
for the code, month names included.
"""

import ast
import contextlib
import gettext as gettext_module
import re
from pathlib import Path

from django.apps import apps
from django.utils import translation
from django.utils.translation import trans_real

ON_MEANINGS = {"On": "Em", "switch\x04On": "Ligado", "tool filter\x04On": "Ativas", "schedule days\x04On": "Nos dias"}


class _StubCatalog(gettext_module.NullTranslations):
    def __init__(self, entries, code):
        super().__init__()
        self._entries = entries
        self._code = code

    def gettext(self, message):
        return self._entries.get(message, message)

    def ngettext(self, singular, plural, n):
        return self.gettext(singular if n == 1 else plural)

    def to_language(self):
        return self._code


@contextlib.contextmanager
def catalog(entries, code="xx"):
    """Activate a fake locale ``code`` carrying ``entries``."""
    trans_real._translations[code] = _StubCatalog(entries, code)
    try:
        with translation.override(code):
            yield
    finally:
        trans_real._translations.pop(code, None)


def shipped(*app_labels, code="pt"):
    """The single-line entries of the ``code`` catalogs ``app_labels`` ship, for :func:`catalog`; a plural entry
    gives its singular and plural ``msgid`` their own forms."""
    entries = {}
    for label in app_labels:
        po = Path(apps.get_app_config(label).path, f"locale/{code}/LC_MESSAGES/django.po").read_text(encoding="utf-8")
        pairs = re.findall(r'^msgid (".+")\nmsgstr (".+")$', po, re.MULTILINE)
        pairs += re.findall(r'^msgid (".+")\nmsgid_plural (?:".+")\nmsgstr\[0\] (".+")$', po, re.MULTILINE)
        pairs += re.findall(r'^msgid_plural (".+")\nmsgstr\[0\] (?:".+")\nmsgstr\[1\] (".+")$', po, re.MULTILINE)
        entries |= {ast.literal_eval(msgid): ast.literal_eval(msgstr) for msgid, msgstr in pairs}
    return entries
