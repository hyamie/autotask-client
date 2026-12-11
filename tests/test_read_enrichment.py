import json
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client

from autotask import mcp_server
from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities import manager
from autotask.entities.manager import EntityManager


@pytest.fixture
def reads(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOTASK_CACHE_DIR", str(tmp_path))
    client = AsyncMock(spec=AutotaskClient)
    client.base_url = None
    fields = [
        {"name": "title"},
        {
            "name": "status",
            "isPicklist": True,
            "picklistValues": [{"value": "1", "label": "New"}],
        },
        {"name": "userDefinedFields", "isPicklist": True},
        {"name": "assignedResourceID", "isReference": True, "referenceEntityType": "Resource"},
        {"name": "creatorResourceID", "isReference": True, "referenceEntityType": "Resource"},
        {"name": "departmentID", "isReference": True, "referenceEntityType": "Department"},
        {"name": "assetID", "isReference": True, "referenceEntityType": "Asset"},
        {"name": "countryID", "isReference": True, "referenceEntityType": "Country"},
    ]
    tickets = [
        {"id": 1, "status": 1, "assignedResourceID": 7, "userDefinedFields": []},
        {"id": 2, "status": 100, "assignedResourceID": 7},
        {"id": 3, "status": None, "assignedResourceID": 9},
    ]

    async def get(path):
        if path.casefold() == "tickets/entityinformation/fields":
            return {"fields": fields}
        if path == "Departments/entityInformation/fields":
            return {"fields": [{"name": "name"}]}
        if path == "Countries/entityInformation/fields":
            return {"fields": [{"name": "name"}]}
        if path == "Assets/entityInformation/fields":
            return {"fields": [{"name": "assetTag"}]}
        assert path.casefold() == "tickets/1"
        return {"item": tickets[0]}

    async def query_all(entity, filters, *, include_fields=None, max_records=None):
        if entity.casefold() == "tickets":
            return tickets
        if entity == "Departments":
            assert include_fields == ["id", "name"]
            assert filters == [{"field": "id", "op": "in", "value": [10]}]
            return [{"id": 10, "name": "Support"}]
        if entity == "Countries":
            return [{"id": 237, "name": "United States"}]
        assert entity == "Resources"
        assert include_fields == ["id", "firstName", "lastName"]
        assert len(filters) == 1
        assert filters[0]["field"] == "id" and filters[0]["op"] == "in"
        return [
            {"id": uid, "firstName": "First", "lastName": "Last"}
            for uid in filters[0]["value"]
        ]

    client.get.side_effect = get
    client.query_all.side_effect = query_all
    em = EntityManager(client)
    monkeypatch.setattr(mcp_server, "_get_manager", AsyncMock(return_value=em))
    return em, client, tickets


async def call_tool(name, **arguments):
    async with Client(mcp_server.mcp) as mcp_client:
        result = await mcp_client.call_tool(name, {"entity": "Tickets", **arguments})
    return json.loads(result.content[0].text)


def resource_batches(client):
    return [
        call.args[1][0]["value"]
        for call in client.query_all.await_args_list
        if call.args[0] == "Resources"
    ]


async def test_picklist_labels_use_only_source_requests(reads):
    _, client, tickets = reads
    fields = ["id", "status", "assignedResourceID", "userDefinedFields"]
    result = await call_tool("autotask_query", include_fields=fields)
    assert result == [
        {**tickets[0], "status_label": "New"},
        {**tickets[1], "status_label": None},
        tickets[2],
    ]
    client.get.assert_awaited_once()
    client.query_all.assert_awaited_once()

    result = await call_tool("autotask_query", include_fields=fields, labels=False)
    assert result == tickets
    client.get.assert_awaited_once()
    assert client.query_all.await_count == 2


async def test_expansion_batches_and_caches_across_mcp_reads(reads, monkeypatch):
    _, client, _ = reads
    now = 0
    monkeypatch.setattr(manager, "monotonic", lambda: now)
    args = {"include_fields": ["assignedResourceID"], "expand": ["assignedresourceid"]}
    first = await call_tool("autotask_query", **args)
    assert [row["assignedResourceID_name"] for row in first] == ["First Last"] * 3
    assert resource_batches(client) == [[7, 9]]
    assert await call_tool("autotask_query", **args) == first

    row = await call_tool("autotask_get", id=1, expand=["assignedResourceID"])
    assert row["assignedResourceID_name"] == "First Last"
    assert row["status_label"] == "New"
    assert resource_batches(client) == [[7, 9]]

    now = 3600
    assert await call_tool("autotask_query", **args) == first
    assert resource_batches(client) == [[7, 9], [7, 9]]


async def test_reference_fields_share_batches_of_at_most_500(reads):
    em, client, tickets = reads
    resource_client = AutotaskClient(
        AutotaskConfig(username="user@example.com", secret="secret", integration_code="code")
    )

    async def post(path, *, json):
        assert path == "Resources/query"
        batch = json["filter"][0]["value"]
        if len(json["filter"]) > 1:
            return {"items": []}
        return {
            "items": [
                {"id": uid, "firstName": "First", "lastName": "Last"} for uid in sorted(batch)
            ]
        }

    resource_client.post = AsyncMock(side_effect=post)
    source_query = client.query_all.side_effect

    async def query_all(entity, filters, **kwargs):
        if entity == "Resources":
            return await resource_client.query_all(entity, filters, **kwargs)
        return await source_query(entity, filters, **kwargs)

    client.query_all.side_effect = query_all
    tickets[:] = [
        {"assignedResourceID": uid, "creatorResourceID": uid + 600}
        for uid in range(1, 601)
    ]
    fields = ["assignedResourceID", "creatorResourceID"]
    result = await em.query("Tickets", fields=fields, expand=fields)
    batches = [
        call.kwargs["json"]["filter"][0]["value"]
        for call in resource_client.post.await_args_list
    ]
    assert [len(batch) for batch in batches] == [500, 500, 200]
    assert sorted(uid for batch in batches for uid in batch) == list(range(1, 1201))
    assert len(result) == 600
    for row in result:
        assert row["assignedResourceID_name"] == row["creatorResourceID_name"] == "First Last"


@pytest.mark.parametrize("field", ["title", "nope"])
@pytest.mark.parametrize("tool", ["autotask_query", "autotask_get"])
async def test_invalid_expansion_stops_after_source_metadata(reads, field, tool):
    _, client, _ = reads
    args = {"id": 1} if tool == "autotask_get" else {}
    result = await call_tool(tool, expand=["assignedResourceID", field], **args)
    assert field in result["error"]
    client.get.assert_awaited_once()
    client.query_all.assert_not_awaited()


async def test_expansion_names_a_collection_ending_in_ies(reads):
    _, _, tickets = reads
    tickets[:] = [{"countryID": 237}]
    result = await call_tool("autotask_query", include_fields=["countryID"], expand=["countryID"])
    assert result[0]["countryID_name"] == "United States"


async def test_unmapped_references_require_a_name_field(reads):
    _, client, tickets = reads
    tickets[:] = [{"departmentID": 10, "assetID": 20}]
    result = await call_tool("autotask_query", include_fields=["departmentID"], expand=["departmentID"])
    assert result[0]["departmentID_name"] == "Support"
    assert client.query_all.await_count == 2

    result = await call_tool("autotask_query", expand=["assetID"])
    assert "assetID" in result["error"]
    assert "Assets has no name field" in result["error"]
    assert client.query_all.await_count == 2
