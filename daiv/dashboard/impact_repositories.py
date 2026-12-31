"""One row per repository under the **Impact** block: who uses DAIV there, and the order the rows are shown in.
``dashboard.impact.ImpactReport`` works out the figures of each row with the code of the block's.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Self

from django.db.models import TextChoices
from django.utils.translation import gettext_lazy as _

from sessions.models import Run, SessionOrigin

from codebase.models import MergeHistorySync
from dashboard.impact_cost import CostState

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable, Mapping
    from datetime import datetime
    from decimal import Decimal

    from dashboard.impact import Delivery, Developers, Outcomes, Periods, Weeks
    from dashboard.impact_cost import Cost


class PeopleUsingDaiv:
    """The people who started a run themselves in ``weeks``. ``repositories`` holds the repository of each path."""

    def __init__(self, weeks: Weeks, repositories: Mapping[str, int], developers: Developers) -> None:
        self._weeks = weeks
        self._repositories = repositories
        self._developers = developers

    def by_repository(self) -> dict[int, int]:
        """How many there are in each repository; one nobody used DAIV in isn't there."""
        # A run that doesn't act as its user is a pipeline's, whose identity token names that user.
        runs = Run.objects.filter(
            self._weeks.date_q("created_at"), trigger_type__in=SessionOrigin.started_by_a_person(), acts_as_user=True
        )
        requesters = runs.values_list(
            "repo_id", "user_id", "user__kind", "external_provider", "external_uid", "external_username"
        )
        people: defaultdict[int, set[Hashable]] = defaultdict(set)
        for path, *requester in requesters.order_by().distinct():
            repository = self._repositories.get(path)
            person = self._developers.who_started(*requester)
            if repository is not None and person is not None:
                people[repository].add(person)
        return {repository: len(found) for repository, found in people.items()}


@dataclass(frozen=True)
class RepositoryFigures:
    """The block's measures for one repository. ``periods`` compares from DAIV's start there."""

    periods: Periods
    delivery: Delivery
    outcomes: Outcomes
    cost: Cost
    people: int


@dataclass(frozen=True)
class RepositoryRow:
    """A repository DAIV worked in.

    Attributes:
        name: Its path, or its last known one.
        has_path: Whether ``name`` is its path now. While another repository has its last one, it has none.
        unreachable_since: When the platform began to refuse it; empty while it answers.
        figures: Empty for one the figures leave out, because it is unreachable or its history is incomplete.
    """

    name: str
    has_path: bool = True
    unreachable_since: datetime | None = None
    figures: RepositoryFigures | None = None

    @classmethod
    def of(
        cls,
        repo_id: str,
        former_repo_ids: list[str],
        unreachable_since: datetime | None,
        figures: RepositoryFigures | None,
    ) -> Self:
        has_path = not repo_id.startswith(MergeHistorySync.PLACEHOLDER_PREFIX)
        name = repo_id if has_path or not former_repo_ids else former_repo_ids[-1]
        return cls(name, has_path, unreachable_since, figures)


class RepositoryOrder(TextChoices):
    """What the rows are sorted by, as ``?sort=`` names it. Each has one direction."""

    NOT_MERGED = "not", _("Most not merged first")
    COST = "cost", _("Highest cost first")
    DELIVERY = "now", _("Lowest delivery now first")
    PEOPLE = "people", _("Most people first")
    NAME = "name", _("By name")

    @classmethod
    def named(cls, value: str) -> RepositoryOrder:
        """The order ``value`` names, else the default."""
        return cls(value) if value in cls.values else cls.NOT_MERGED

    @property
    def direction(self) -> str:
        """As ``aria-sort`` names it."""
        return "ascending" if self in (self.DELIVERY, self.NAME) else "descending"

    def key(self, row: RepositoryRow) -> tuple[int, Decimal | int, str, str]:
        """Rows with the figure, those without it, incomplete ones, then unreachable ones; by name where the figures
        look the same."""
        name = (row.name.lower(), row.name)
        if row.figures is None:
            return (3 if row.unreachable_since else 2, 0, *name)
        figure = self._figure(row.figures)
        return (1, 0, *name) if figure is None else (0, figure, *name)

    def _figure(self, figures: RepositoryFigures) -> Decimal | int | None:
        """What sorts a row, lowest first."""
        match self:
            case self.NOT_MERGED:
                return -figures.outcomes.not_merged
            case self.COST:
                return -figures.cost.per_change.shown if figures.cost.state == CostState.PER_CHANGE else None
            case self.DELIVERY:
                return figures.delivery.now.figure if figures.delivery.now else None
            case self.PEOPLE:
                return -figures.people
            case _:
                return 0


class RepositoryTable:
    """The rows in ``order``, as the page shows them."""

    FIRST_ROWS: ClassVar[int] = 10

    def __init__(self, rows: Iterable[RepositoryRow], order: RepositoryOrder) -> None:
        self.order = order
        self.rows = sorted(rows, key=order.key)

    @property
    def orders(self) -> list[RepositoryOrder]:
        return list(RepositoryOrder)

    @property
    def is_long(self) -> bool:
        return len(self.rows) > self.FIRST_ROWS
