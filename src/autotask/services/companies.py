"""Company lookups."""

from typing import cast

from autotask.entities import EntityManager
from autotask.models import Company
from autotask.query import Q


class CompanyService:
    def __init__(self, manager: EntityManager) -> None:
        self._manager = manager

    async def by_name(self, name: str) -> list[Company]:
        """Find companies whose name contains the supplied text."""
        rows = await self._manager.query(Company, Q(companyName__contains=name))
        return cast(list[Company], rows)
