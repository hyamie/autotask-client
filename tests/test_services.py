"""Exercise service queries through the entity manager with an offline client."""

from unittest.mock import AsyncMock, call

import pytest

from autotask import AutotaskClient, AutotaskConfig, EntityManager
from autotask.models import Company, Project, Ticket
from autotask.services import CompanyService, ProjectService, TicketService


@pytest.fixture
def client():
    fields = {
        "Tickets": ("assignedResourceID", "status", "queueID"),
        "TicketSecondaryResources": ("resourceID", "ticketID"),
        "Companies": ("companyName",),
        "OrganizationalLevelAssociations": ("organizationalLevel2ID",),
        "Projects": ("organizationalLevelAssociationID",),
    }

    def metadata(path):
        entity, _, suffix = path.partition("/")
        assert suffix == "entityInformation/fields"
        return {"fields": [{"name": name} for name in fields[entity]]}

    mock = AsyncMock(spec=AutotaskClient)
    mock.username = "test@example.invalid"
    mock.base_url = "https://example.invalid"
    mock.get.side_effect = metadata
    return mock


@pytest.fixture
def manager(client):
    return EntityManager(client)


def query(entity, *filters, fields=None):
    return call(entity, list(filters), max_records=None, include_fields=fields)


async def test_open_secondary_only(manager, client, autotask_creds):
    config = AutotaskConfig(**autotask_creds, resource_id=42)
    client.query_all.side_effect = [[], [{"ticketID": 7}], [{"id": 7, "title": "Secondary"}]]

    result = await TicketService(manager, config).my_open()

    assert result == [Ticket(id=7, title="Secondary")]
    client.admit_bulk.assert_awaited_once_with()
    assert client.query_all.await_args_list == [
        query(
            "Tickets",
            {"field": "assignedResourceID", "op": "eq", "value": 42},
            {"field": "status", "op": "noteq", "value": 5},
        ),
        query(
            "TicketSecondaryResources",
            {"field": "resourceID", "op": "eq", "value": 42},
            fields=["ticketID"],
        ),
        query(
            "Tickets",
            {"field": "id", "op": "in", "value": [7]},
            {"field": "status", "op": "noteq", "value": 5},
        ),
    ]


async def test_open_deduplicates_before_batching_and_keeps_primary_first(manager, client):
    batch = list(range(2, 52))
    client.query_all.side_effect = [
        [{"id": 1, "title": "Primary"}],
        [{"ticketID": n} for n in [1, *batch, 2, 52, 52]],
        [{"id": n} for n in batch],
        [{"id": 52}],
    ]

    result = await TicketService(manager).my_open(42)

    assert [ticket.id for ticket in result] == list(range(1, 53))
    assert result[0].title == "Primary"
    assert client.query_all.await_args_list[2:] == [
        query(
            "Tickets",
            {"field": "id", "op": "in", "value": ids},
            {"field": "status", "op": "noteq", "value": 5},
        )
        for ids in [batch, [52]]
    ]


async def test_open_skips_secondary_fetch_when_primary_covers_all_links(manager, client):
    client.query_all.side_effect = [[{"id": 1}], [{"ticketID": 1}]]
    assert await TicketService(manager).my_open(42) == [Ticket(id=1)]
    assert client.query_all.await_count == 2


async def test_open_does_not_return_partial_results_on_failed_batch(manager, client):
    client.query_all.side_effect = [[{"id": 1}], [{"ticketID": 2}], RuntimeError("failed batch")]
    with pytest.raises(RuntimeError, match="failed batch"):
        await TicketService(manager).my_open(42)


async def test_open_requires_resource_before_querying(manager, client):
    with pytest.raises(ValueError, match="resource_id"):
        await TicketService(manager).my_open()
    assert not client.mock_calls


async def test_queue_includes_all_statuses(manager, client):
    client.query_all.return_value = [{"id": 1, "queueID": 20, "status": 5}]
    assert await TicketService(manager).by_queue(20) == [Ticket(id=1, queueID=20, status=5)]
    assert client.query_all.await_args_list == [
        query("Tickets", {"field": "queueID", "op": "eq", "value": 20})
    ]


async def test_company_name_contains(manager, client):
    client.query_all.return_value = [{"id": 3, "companyName": "Blue Sky"}]
    assert await CompanyService(manager).by_name("Sky") == [Company(id=3, companyName="Blue Sky")]
    assert client.query_all.await_args_list == [
        query("Companies", {"field": "companyName", "op": "contains", "value": "Sky"})
    ]


async def test_projects_use_all_distinct_associations_for_configured_lob(
    manager, client, autotask_creds
):
    config = AutotaskConfig(**autotask_creds, lob_mappings={"Ops": 8})
    client.query_all.side_effect = [
        [{"id": 17}, {"id": 18}, {"id": 17}],
        [{"id": 6, "organizationalLevelAssociationID": 18}],
    ]

    result = await ProjectService(manager, config).by_lob("Ops")

    assert result == [Project(id=6, organizationalLevelAssociationID=18)]
    client.admit_bulk.assert_awaited_once_with()
    assert client.query_all.await_args_list == [
        query(
            "OrganizationalLevelAssociations",
            {"field": "organizationalLevel2ID", "op": "eq", "value": 8},
            fields=["id"],
        ),
        query(
            "Projects",
            {"field": "organizationalLevelAssociationID", "op": "in", "value": [17, 18]},
        ),
    ]


async def test_no_associations_skips_project_query(manager, client):
    client.query_all.return_value = []
    assert await ProjectService(manager).by_lob(8) == []
    assert client.query_all.await_args_list == [
        query(
            "OrganizationalLevelAssociations",
            {"field": "organizationalLevel2ID", "op": "eq", "value": 8},
            fields=["id"],
        )
    ]


async def test_unknown_lob_fails_before_querying(manager, client):
    with pytest.raises(ValueError, match="Unknown line of business"):
        await ProjectService(manager).by_lob("unknown")
    assert not client.mock_calls
