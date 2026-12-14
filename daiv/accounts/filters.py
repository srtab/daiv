from __future__ import annotations

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

import django_filters

from accounts.models import Role, User

SERVICE_ACCOUNT_FILTER = "service"


class UserFilter(django_filters.FilterSet):
    q = django_filters.CharFilter(method="filter_search")
    role = django_filters.ChoiceFilter(
        choices=[*Role.choices, (SERVICE_ACCOUNT_FILTER, _("Service account"))], method="filter_role"
    )

    class Meta:
        model = User
        # All filters are declared above; disable auto-generation from model fields.
        fields: list[str] = []

    def filter_search(self, queryset, name, value):
        value = (value or "").strip()
        if not value:
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(email__icontains=value))

    def filter_role(self, queryset, name, value):
        """Service accounts have the member role, so Member lists people only."""
        if value == SERVICE_ACCOUNT_FILTER:
            return queryset.service_accounts()
        return queryset.people().filter(role=value)
