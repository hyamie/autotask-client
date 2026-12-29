"""Ticket lookups by assignment or queue."""

from itertools import batched
from typing import cast

from autotask.config import AutotaskConfig
from autotask.entities import EntityManager
from autotask.models import Ticket
from autotask.query import Q

_COMPLETE = 5
_SECONDARY_BATCH_SIZE = 50


class TicketService:
    def __init__(self, manager: EntityManager, config: AutotaskConfig | None = None) -> None:
        self._manager = manager
        self._resource_id = config.resource_id if config else None

    async def by_queue(self, queue_id: int) -> list[Ticket]:
        """Return tickets in the queue across all statuses."""
        rows = await self._manager.query(Ticket, Q(queueID=queue_id))
        return cast(list[Ticket], rows)

    async def my_open(self, resource_id: int | None = None) -> list[Ticket]:
        """Return open primary and secondary assignments for the given or configured resource."""
        if resource_id is None:
            resource_id = self._resource_id
        if resource_id is None or resource_id <= 0:
            raise ValueError("my_open requires a positive resource_id")

        await self._manager.client.admit_bulk()
        primary = await self._manager.query(
            Ticket, Q(assignedResourceID=resource_id, status__ne=_COMPLETE)
        )
        tickets = {ticket.id: ticket for ticket in cast(list[Ticket], primary)}
        links = await self._manager.query(
            "TicketSecondaryResources", Q(resourceID=resource_id), fields=["ticketID"]
        )
        secondary_ids = dict.fromkeys(
            row["ticketID"]
            for row in cast(list[dict[str, int]], links)
            if row["ticketID"] not in tickets
        )
        for batch in batched(secondary_ids, _SECONDARY_BATCH_SIZE):
            rows = await self._manager.query(Ticket, Q(id__in=list(batch), status__ne=_COMPLETE))
            for ticket in cast(list[Ticket], rows):
                tickets.setdefault(ticket.id, ticket)
        return list(tickets.values())
