"""Project lookups by line of business."""

from typing import cast

from autotask.config import AutotaskConfig
from autotask.entities import EntityManager
from autotask.models import Project
from autotask.query import Q


class ProjectService:
    def __init__(self, manager: EntityManager, config: AutotaskConfig | None = None) -> None:
        self._manager = manager
        self._lob_mappings = config.lob_mappings if config else {}

    async def by_lob(self, lob: str | int) -> list[Project]:
        """Find projects for a configured line of business code or a level 2 ID."""
        lob_id = self._lob_mappings.get(lob) if isinstance(lob, str) else lob
        if lob_id is None:
            raise ValueError(f"Unknown line of business {lob!r}")

        await self._manager.client.admit_bulk()
        associations = await self._manager.query(
            "OrganizationalLevelAssociations", Q(organizationalLevel2ID=lob_id), fields=["id"]
        )
        ids = list(dict.fromkeys(row["id"] for row in cast(list[dict[str, int]], associations)))
        if not ids:
            return []
        rows = await self._manager.query(Project, Q(organizationalLevelAssociationID__in=ids))
        return cast(list[Project], rows)
