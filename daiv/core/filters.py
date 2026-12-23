from __future__ import annotations

import django_filters


class ParamFilterSet(django_filters.FilterSet):
    """A ``FilterSet`` whose cleaned parameters can be read one by one, as a ``FilterView(strict=False)`` page does."""

    def cleaned(self, name: str) -> str:
        """``name``'s cleaned value, kept when another parameter is invalid; "" when absent or invalid."""
        if not self.is_bound:
            return ""
        self.form.is_valid()
        return self.form.cleaned_data.get(name) or ""
