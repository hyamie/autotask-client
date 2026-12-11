"""Field validation, child lookups and the shared metadata cache."""

import asyncio
import json
import os
import stat
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client

import autotask.entities.manager as manager_module
from autotask import mcp_server
from autotask.client import AutotaskClient
from autotask.entities.manager import EntityManager
from autotask.exceptions import AutotaskAPIError, AutotaskFieldError
from autotask.metadata import EntityFields
from autotask.query import Q


@pytest.fixture
def backend(monkeypatch):
    client = AsyncMock(spec=AutotaskClient)
    client.query_all.return_value = []
    client.get.return_value = {"fields": []}
    monkeypatch.setattr(mcp_server, "_shared", EntityManager(client))
    return client


async def call_tool(name, **arguments):
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(name, arguments)
    return json.loads(result.content[0].text)


@pytest.mark.parametrize(
    ("entity", "parent_field", "reference"),
    [
        ("TicketNotes", "ticketID", "Ticket"),
        ("ProjectNotes", "projectID", "Project"),
        ("TaskNotes", "taskID", "Task"),
        ("Tasks", "projectID", "Project"),
        ("TicketAttachments", "parentID", None),
    ],
)
async def test_child_query_uses_flat_path(backend, entity, parent_field, reference):
    backend.get.return_value = {
        "fields": [{
            "name": parent_field,
            "isQueryable": True,
            "isReference": reference is not None,
            "referenceEntityType": reference,
        }]
    }

    assert await call_tool("autotask_query", entity=entity, parent_id=56757) == []
    backend.get.assert_awaited_once_with(f"{entity}/entityInformation/fields")
    backend.query_all.assert_awaited_once_with(
        entity, [{"field": parent_field, "op": "eq", "value": 56757}],
        max_records=50, include_fields=None,
    )


async def test_child_get_filters_on_record_and_parent(backend):
    backend.get.return_value = {"fields": [{"name": "ticketID", "isQueryable": True}]}
    backend.query_all.return_value = [{"id": 9, "ticketID": 56757}]

    assert (await call_tool("autotask_get", entity="TicketNotes", id=9, parent_id=56757))["id"] == 9
    backend.get.assert_awaited_once_with("TicketNotes/entityInformation/fields")
    backend.query_all.assert_awaited_once_with(
        "TicketNotes",
        [{"field": "id", "op": "eq", "value": 9}, {"field": "ticketID", "op": "eq", "value": 56757}],
        include_fields=None,
    )


async def test_parent_reference_must_be_unambiguous(backend):
    backend.get.return_value = {
        "fields": [
            {"name": "ticketID", "isReference": True, "referenceEntityType": "Ticket"},
            {"name": "otherTicketID", "isReference": True, "referenceEntityType": "Ticket"},
            {"name": "parentID"},
        ]
    }
    with pytest.raises(AutotaskFieldError, match="ticketID.*otherTicketID"):
        await EntityManager(backend).query("TicketAttachments", parent_id=1)
    backend.query_all.assert_not_awaited()


async def test_unmodeled_child_requires_parent_selection(backend, monkeypatch):
    routes = [SimpleNamespace(parent="Companies"), SimpleNamespace(parent="ConfigurationItems")]
    monkeypatch.setattr(manager_module, "child_routes", lambda _entity: routes)
    backend.get.return_value = {
        "fields": [
            {"name": "companyID", "isReference": True, "referenceEntityType": "Company"},
            {"name": "itemID", "isReference": True, "referenceEntityType": "ConfigurationItem"},
        ]
    }
    arguments = {"entity": "ExampleChildren", "parent_id": 12}

    result = await call_tool("autotask_query", **arguments)
    assert "Companies, ConfigurationItems" in result["error"]
    backend.query_all.assert_not_awaited()

    assert await call_tool("autotask_query", parent_entity="companies", **arguments) == []
    backend.query_all.assert_awaited_once_with(
        "ExampleChildren",
        [{"field": "companyID", "op": "eq", "value": 12}],
        max_records=50,
        include_fields=None,
    )


@pytest.mark.parametrize(
    "arguments", [{"filters": {"sortOrder": 2}}, {"include_fields": ["sortOrder"]}]
)
async def test_tasks_reject_unknown_field_names(backend, arguments):
    backend.get.return_value = {"fields": [{"name": "sortOrderWeight"}]}

    result = await call_tool("autotask_query", entity="Tasks", **arguments)
    assert "sortOrder" in result["error"]
    assert "sortOrderWeight" in result["error"]
    backend.query_all.assert_not_awaited()


async def test_non_queryable_fields_are_allowed_in_projections(backend):
    backend.get.return_value = {"fields": [
        {"name": "ticketID", "isQueryable": True},
        {"name": "lastActivityPersonType", "isQueryable": False},
    ]}
    result = await call_tool(
        "autotask_query", entity="Tasks", filters={"LASTACTIVITYPERSONTYPE": 1}
    )
    assert "lastActivityPersonType" in result["error"]
    assert "not queryable" in result["error"]
    backend.query_all.assert_not_awaited()

    assert await call_tool(
        "autotask_query", entity="Tasks", filters={"TicketID": 2},
        include_fields=["LASTACTIVITYPERSONTYPE", "ID"],
    ) == []
    backend.query_all.assert_awaited_once_with(
        "Tasks", [{"field": "ticketID", "op": "eq", "value": 2}], max_records=50,
        include_fields=["lastActivityPersonType", "id"],
    )


async def test_filter_copy_keeps_udfs_and_leaves_q_reusable(backend):
    backend.get.return_value = {"fields": [{"name": "status"}]}
    status = Q(STATUS=8)
    udf = Q.udf(**{"Custom Status": "open"})

    await EntityManager(backend).query("Tickets", status, udf)

    backend.query_all.assert_awaited_once_with(
        "Tickets",
        [{"field": "status", "op": "eq", "value": 8}, *udf.to_filter()],
        max_records=None, include_fields=None,
    )
    assert status.to_filter() == [{"field": "STATUS", "op": "eq", "value": 8}]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("autotask_create", {"fields": {"titel": "new", "statuz": 8}}),
        ("autotask_update", {"id": 1, "fields": {"titel": "new", "statuz": 8}}),
        ("autotask_update_many", {"updates": [
            {"id": 1, "fields": {"title": "valid"}},
            {"id": 2, "fields": {"titel": "new", "statuz": 8}},
        ]}),
    ],
)
@pytest.mark.parametrize("entity", ["Tickets", "Opportunities"])
async def test_unknown_write_fields_fail_before_any_write(backend, entity, tool, arguments):
    def metadata(path):
        if path.endswith("/fields"):
            return {"fields": [{"name": "title"}, {"name": "status"}]}
        return {"info": {"canUpdate": True}}

    backend.get.side_effect = metadata

    result = await call_tool(tool, entity=entity, **arguments)

    for name in ("titel", "title", "statuz", "status"):
        assert name in result["error"]
    backend.post.assert_not_awaited()
    backend.patch.assert_not_awaited()


async def test_modeled_write_preserves_udfs(backend):
    backend.get.return_value = {"fields": [{"name": "id"}]}
    backend.patch.return_value = {"itemId": 1}
    udf_values = [{"name": "Custom Status", "value": "Open"}]

    result = await call_tool(
        "autotask_update", entity="Tickets", id=1, fields={"USERDEFINEDFIELDS": udf_values}
    )

    assert "error" not in result
    backend.patch.assert_awaited_once_with(
        "Tickets", json={"id": 1, "userDefinedFields": udf_values}
    )


async def test_batch_update_canonicalizes_fields(backend):
    backend.get.return_value = {"fields": [{"name": "title"}]}
    backend.patch.return_value = {"itemId": 1}
    backend.query_all.return_value = [{"id": 1, "title": "new"}]

    result = await call_tool(
        "autotask_update_many", entity="Tickets", updates=[{"id": 1, "fields": {"TITLE": "new"}}]
    )

    backend.patch.assert_awaited_once_with("Tickets", json={"id": 1, "title": "new"})
    assert result["results"] == [{"id": 1, "ok": True, "now": {"title": "new"}}]


@pytest.fixture
def identity_cache(backend, field_cache):
    backend.base_url = "https://example.invalid/atservicesrest/v1.0"
    backend.username = "tester@example.invalid"
    key = sha256(f"{backend.base_url}\0{backend.username}".encode()).hexdigest()[:16]
    return field_cache / key


async def test_queries_and_field_tools_share_cache(backend, identity_cache):
    metadata = {"fields": [{
        "name": "status", "isQueryable": True, "isReadOnly": False,
        "isPickList": True, "picklistValues": [{"value": 8, "label": "Complete"}],
        "isReference": False, "referenceEntityType": None,
    }]}
    backend.get.return_value = metadata

    for _ in range(2):
        await call_tool("autotask_query", entity="Tickets", filters={"status": 8})
    assert await call_tool("autotask_field_info", entity="Tickets") == metadata
    assert await call_tool("autotask_resolve_picklist", entity="Tickets", field="STATUS") == {
        "8": "Complete"
    }
    backend.get.assert_awaited_once_with("Tickets/entityInformation/fields")

    backend.get.reset_mock()
    await EntityManager(backend).query("Tickets", Q(status=8))
    backend.get.assert_not_awaited()
    if os.name == "posix":
        assert stat.S_IMODE(identity_cache.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(identity_cache.stat().st_mode) == 0o700
        assert stat.S_IMODE((identity_cache / "Tickets.json").stat().st_mode) == 0o600


@pytest.mark.usefixtures("identity_cache")
async def test_concurrent_catalogs_share_refresh(backend):
    async def fetch(_path):
        await asyncio.sleep(0)
        return {"fields": [{"name": "status"}]}

    backend.get.side_effect = fetch
    await asyncio.gather(
        EntityManager(backend).query("Tickets", Q(status=1)),
        EntityManager(backend).query("Tickets", Q(status=8)),
    )
    backend.get.assert_awaited_once_with("Tickets/entityInformation/fields")


@pytest.mark.parametrize("cached", ["{BROKEN", '{"fetched_at": 1, "response": {"fields": []}}'])
async def test_corrupt_or_old_cache_is_refetched(backend, identity_cache, cached):
    identity_cache.mkdir(parents=True)
    (identity_cache / "Tickets.json").write_text(cached, encoding="utf-8")
    backend.get.return_value = {"fields": [{"name": "status"}]}

    await EntityManager(backend).query("Tickets", Q(status=8))

    backend.get.assert_awaited_once_with("Tickets/entityInformation/fields")
    assert json.loads((identity_cache / "Tickets.json").read_text())["response"] == backend.get.return_value


async def test_catalog_fetch_error_surfaces_and_is_retried(backend):
    backend.get.side_effect = [
        AutotaskAPIError("Fields endpoint unavailable"), {"error": "missing fields"},
        {"fields": [{"name": "status"}]},
    ]
    arguments = {"entity": "Tickets", "filters": {"status": 8}}

    error = await call_tool("autotask_query", **arguments)
    assert error == {"error": "Fields endpoint unavailable"}
    error = await call_tool("autotask_query", **arguments)
    assert "returned no field list" in error["error"]
    backend.query_all.assert_not_awaited()
    assert await call_tool("autotask_query", **arguments) == []


def test_labels_read_the_field_shape_autotask_returns():
    """The Tickets status field exactly as read live on 2026-12-11, two values kept."""
    status = {
        "name": "status", "dataType": "integer", "length": 0, "isRequired": True,
        "isReadOnly": False, "isQueryable": True, "isReference": False, "referenceEntityType": "",
        "isPickList": True,
        "picklistValues": [
            {"value": "1", "label": "New", "isDefaultValue": True, "sortOrder": 1,
             "parentValue": "", "isActive": True, "isSystem": True},
            {"value": "5", "label": "Complete", "isDefaultValue": False, "sortOrder": 10,
             "parentValue": "", "isActive": True, "isSystem": True},
        ],
        "picklistParentValueField": "", "isSupportedWebhookField": True,
    }
    fields = EntityFields("Tickets", {"fields": [status]})

    assert fields.inline_labels({"id": 56757, "status": 1}) == {"status_label": "New"}
