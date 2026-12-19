"""A fake locale for asserting template strings reach the page translated.

A stub rather than a real locale because ``.mo`` files are gitignored and CI runs
``make test`` without ``compilemessages``, so no compiled catalog exists there.

A request activates its reader's language, so a page test installs the stub under a
shipped code, such as ``pt``, that its reader reads in. That hides Django's own catalog
for the code, month names included.
"""

import contextlib
import gettext as gettext_module

from django.utils import translation
from django.utils.translation import trans_real


class _StubCatalog(gettext_module.NullTranslations):
    def __init__(self, entries, code):
        super().__init__()
        self._entries = entries
        self._code = code

    def gettext(self, message):
        return self._entries.get(message, message)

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
