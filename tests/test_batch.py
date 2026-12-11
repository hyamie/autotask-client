"""MCP batches and post-write verification through a stubbed Autotask client."""

import json
from unittest.mock import AsyncMock, call

import pytest
from fastmcp import Client

from autotask import mcp_server
from autotask.batch import check_written_fields
from autotask.client import AutotaskClient
from autotask.entities.manager import EntityManager
from autotask.exceptions import (
    AutotaskError,
    AutotaskJSONEncodingError,
    AutotaskWriteUncertainError,
)

_TICKET = {
    "op": "create",
    "entity": "Tickets",
    "fields": {"title": "Replace switch", "status": 1, "companyID": 20},
    "ref": "t1",
}
_NOTE = {
    "op": "create",
    "entity": "TicketNotes",
    "parent_id": "$t1",
    "fields": {"title": "Ordered", "ticketID": "$t1", "noteType": 5, "publish": 1},
}
_UPDATE = {"op": "update", "entity": "Tickets", "id": 5, "fields": {"status": 5}}


@pytest.fixture
def backend(monkeypatch):
    client = AsyncMock(spec=AutotaskClient)
    fields = {
        "Tickets": ("title", "status", "companyID", "description"),
        "TicketNotes": ("title", "ticketID", "noteType", "publish"),
        "Tasks": ("title", "projectID"),
        "Projects": ("projectName", "companyID", "startDateTime", "endDateTime", "status"),
        "Opportunities": ("title", "status"),
    }

    def metadata(path):
        entity, _, suffix = path.partition("/")
        if suffix == "entityInformation/fields":
            return {"fields": [{"name": name} for name in fields[entity]]}
        return {"info": {"canCreate": True, "canUpdate": True}}

    client.get.side_effect = metadata
    client.post.return_value = {"itemId": 40}
    client.patch.return_value = {"itemId": 5}
    client.query_all.return_value = [{"id": 5, "status": 5}]
    monkeypatch.setattr(mcp_server, "_shared", EntityManager(client))
    return client


async def test_batch_runs_mixed_writes_in_order(backend):
    note_fields = {**_NOTE["fields"], "ticketID": 40}
    backend.post.side_effect = [{"itemId": 40}, {"item": {"id": 41}}]
    backend.query_all.side_effect = [
        [{"id": 40, **_TICKET["fields"]}],
        [{"id": 41, **note_fields}],
        [{"id": 5, "status": 5}],
    ]

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("autotask_batch", {"operations": [_TICKET, _NOTE, _UPDATE]})
    data = json.loads(result.content[0].text)

    assert data["succeeded"] == 3 and data["failed"] == 0
    assert [(item["ok"], item["id"]) for item in data["results"]] == [
        (True, 40), (True, 41), (True, 5),
    ]
    assert data["results"][1]["now"] == note_fields
    assert data["results"][2]["did_not_stick"] == []
    assert [entry for entry in backend.mock_calls if entry[0] != "get"] == [
        call.admit_bulk(),
        call.post("Tickets", json=_TICKET["fields"]),
        call.query_all("Tickets", [{"field": "id", "op": "eq", "value": 40}]),
        call.post("Tickets/40/Notes", json=note_fields),
        call.query_all("TicketNotes", [{"field": "id", "op": "eq", "value": 41}]),
        call.patch("Tickets", json={"id": 5, "status": 5}),
        call.query_all("Tickets", [{"field": "id", "op": "eq", "value": 5}]),
    ]


async def test_batch_sends_literal_dollar_text(backend):
    fields = {**_TICKET["fields"], "description": "$45 travel"}
    backend.query_all.return_value = [{"id": 40, **fields}]

    data = json.loads(await mcp_server.autotask_batch([{**_TICKET, "fields": fields}]))

    assert data["results"][0]["now"] == fields
    backend.post.assert_awaited_once_with("Tickets", json=fields)


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ({**_UPDATE, "fields": {"statuz": 5}}, "statuz"),
        ({"op": "update", "entity": "Tickets", "fields": {"status": 5}}, "update id"),
        ({**_UPDATE, "id": "$t9"}, "$t9"),
        ({**_NOTE, "parent_id": "$t9"}, "$t9"),
        ({**_NOTE, "fields": {"ticketID": "$t9"}}, "$t9"),
        ({**_UPDATE, "op": "delete"}, "op must be create or update"),
        ({**_TICKET}, "already used by item 1"),
        ({**_TICKET, "ref": "45-travel"}, "ref must be an identifier"),
        (
            {**_UPDATE, "fields": {"userDefinedFields": [{"name": "Travel", "value": "$t1"}]}},
            "uses $t1 in a nested field value",
        ),
        ({**_UPDATE, "entity": "Projects", "id": "$t1"}, "Expected Projects"),
        ({**_NOTE, "parent_entity": "Projects"}, "no child route for TicketNotes under Projects"),
        ({**_UPDATE, "fields": {"status": "invalid"}}, "Field validation failed"),
        ({**_UPDATE, "entity": "Opportunities", "fields": {"status": float("nan")}}, "JSON"),
    ],
)
async def test_invalid_later_item_prevents_every_write(backend, item, message):
    data = json.loads(await mcp_server.autotask_batch([_TICKET, item]))
    assert "item 2" in data["error"] and message in data["error"]
    backend.post.assert_not_awaited()
    backend.patch.assert_not_awaited()
    backend.query_all.assert_not_awaited()


async def test_batch_rejects_a_nested_ref_to_a_later_item(backend):
    update = {**_UPDATE, "fields": {"userDefinedFields": [{"name": "Ref", "value": "$t1"}]}}

    data = json.loads(await mcp_server.autotask_batch([update, _TICKET]))

    assert data["error"] == "item 1 uses $t1 in a nested field value"
    backend.post.assert_not_awaited()
    backend.patch.assert_not_awaited()


async def test_batch_rejects_forward_refs_and_more_than_fifty_items(backend):
    forward = json.loads(await mcp_server.autotask_batch([_NOTE, _TICKET]))
    assert "item 1" in forward["error"] and "$t1" in forward["error"]
    oversized = json.loads(await mcp_server.autotask_batch([_UPDATE] * 51))
    assert "at most 50" in oversized["error"].lower()
    backend.get.assert_not_awaited()
    backend.post.assert_not_awaited()
    backend.patch.assert_not_awaited()


async def test_a_failed_create_skips_dependent_items_and_allows_independent_writes(backend):
    backend.post.side_effect = AutotaskError("create refused")
    note = {**_NOTE, "ref": "n1"}
    edit_note = {
        "op": "update", "entity": "TicketNotes", "id": "$n1", "parent_id": 40,
        "fields": {"title": "Edited"},
    }

    data = json.loads(await mcp_server.autotask_batch([_TICKET, note, edit_note, _UPDATE]))

    results = data["results"]
    assert results[0]["error"] == "create refused"
    assert results[1]["error"] == "not run: depends on item 1, which failed"
    assert results[2]["error"] == "not run: depends on item 2, which did not run"
    assert results[3]["ok"] is True
    backend.post.assert_awaited_once()
    backend.patch.assert_awaited_once_with("Tickets", json={"id": 5, "status": 5})


async def test_read_back_failure_leaves_the_created_id_available_for_updates(backend):
    backend.post.return_value = {"itemId": "40"}
    backend.query_all.side_effect = [AutotaskError("read unavailable"), [{"id": 40, "status": 5}]]

    result = await mcp_server.autotask_batch([_TICKET, {**_UPDATE, "id": "$t1"}])
    created, updated = json.loads(result)["results"]

    assert created["ok"] and created["id"] == 40 and "read unavailable" in created["read_back_error"]
    assert "now" not in created
    assert updated["ok"] and updated["id"] == 40
    backend.patch.assert_awaited_once_with("Tickets", json={"id": 40, "status": 5})


async def test_batch_stops_after_three_consecutive_failures(backend):
    locked = AutotaskError("locked")
    backend.patch.side_effect = [locked, {"itemId": 2}, locked, locked, locked]
    backend.query_all.return_value = [{"id": 2, "status": 5}]
    operations = [{**_UPDATE, "id": uid} for uid in range(1, 7)]

    data = json.loads(await mcp_server.autotask_batch(operations))

    assert backend.patch.await_count == 5
    assert data["succeeded"] == 1
    assert data["results"][-1]["error"] == "not run: the batch stopped after 3 failures in a row"


@pytest.mark.parametrize("mixed", [True, False])
async def test_uncertain_write_stops_the_batch_immediately(backend, mixed):
    backend.patch.side_effect = AutotaskWriteUncertainError("write may have landed")
    if mixed:
        response = await mcp_server.autotask_batch([_UPDATE, _TICKET])
    else:
        response = await mcp_server.autotask_update_many(
            "Tickets", [{"id": uid, "fields": {"status": 5}} for uid in (5, 6)]
        )
    failed, skipped = json.loads(response)["results"]

    assert failed["ok"] is False and failed["uncertain"] is True and failed["id"] == 5
    assert skipped["error"] == "not run: the batch stopped after an uncertain write"
    backend.patch.assert_awaited_once()
    backend.post.assert_not_awaited()
    backend.query_all.assert_not_awaited()


@pytest.mark.parametrize("tool", ["create", "batch"])
async def test_create_transport_error_is_uncertain(backend, tool):
    backend.post.side_effect = AutotaskWriteUncertainError("The write may have landed")
    if tool == "batch":
        response = await mcp_server.autotask_batch(
            [_TICKET, {**_UPDATE, "id": "$t1"}, {**_TICKET, "ref": "t2"}]
        )
        result, dependent, skipped = json.loads(response)["results"]
        assert dependent["error"] == (
            "not run: depends on item 1, which may have been written (uncertain)"
        )
        assert skipped["error"] == "not run: the batch stopped after an uncertain write"
    else:
        result = json.loads(await mcp_server.autotask_create("Tickets", _TICKET["fields"]))

    assert result["uncertain"] is True
    assert "write may have landed" in result["error"]
    backend.post.assert_awaited_once()
    backend.patch.assert_not_awaited()
    backend.query_all.assert_not_awaited()


async def test_modeled_child_update_looks_up_its_parent_when_needed(backend):
    backend.query_all.side_effect = [
        [{"id": 5, "projectID": 42}], [{"id": 5, "title": "Renamed"}],
    ]
    operation = {**_UPDATE, "entity": "Tasks", "fields": {"title": "Renamed"}}

    data = json.loads(await mcp_server.autotask_batch([operation]))

    assert data["results"][0]["now"] == {"title": "Renamed"}
    assert backend.query_all.await_args_list == [
        call("Tasks", [{"field": "id", "op": "eq", "value": 5}], include_fields=["projectID"]),
        call("Tasks", [{"field": "id", "op": "eq", "value": 5}]),
    ]
    backend.patch.assert_awaited_once_with("Projects/42/Tasks", json={"title": "Renamed", "id": 5})


@pytest.mark.parametrize("tool", ["batch", "update", "update_many"])
async def test_status_mismatch_is_reported_by_each_update_tool(backend, tool):
    backend.query_all.return_value = [{"id": 5, "status": 4}]

    if tool == "batch":
        data = json.loads(await mcp_server.autotask_batch([_UPDATE]))["results"][0]
    elif tool == "update_many":
        response = await mcp_server.autotask_update_many(
            "Tickets", [{"id": 5, "fields": {"status": 5}}]
        )
        data = json.loads(response)["results"][0]
    else:
        data = json.loads(await mcp_server.autotask_update("Tickets", 5, {"status": 5}))
    assert data.get("now", data)["status"] == 4
    assert data["did_not_stick"] == ["status"]


async def test_create_uses_read_back_even_when_post_returned_an_item(backend):
    backend.post.return_value = {"item": {"id": 11, "title": "Requested"}}
    backend.query_all.return_value = [{"id": 11, "title": "Saved"}]

    data = json.loads(await mcp_server.autotask_create("Opportunities", {"TITLE": "Requested"}))

    assert data == {"id": 11, "title": "Saved", "did_not_stick": ["title"]}
    backend.query_all.assert_awaited_once_with(
        "Opportunities", [{"field": "id", "op": "eq", "value": 11}]
    )


async def test_unencodable_fields_raise_a_pre_send_validation_error(backend):
    with pytest.raises(AutotaskJSONEncodingError, match="Field values cannot be sent as JSON"):
        await EntityManager(backend).prepare_write("Opportunities", {"status": float("nan")})
    backend.post.assert_not_awaited()


@pytest.mark.parametrize("tool", ["create", "update"])
async def test_single_write_reports_unexpected_value_error_as_internal(backend, tool):
    backend.post.side_effect = backend.patch.side_effect = ValueError("Unexpected response")
    fields = {"title": "Travel"}

    if tool == "create":
        response = await mcp_server.autotask_create("Tickets", fields)
    else:
        response = await mcp_server.autotask_update("Tickets", 5, fields)

    assert json.loads(response) == {"error": "Internal error"}


async def test_read_back_compares_normalized_values_and_lists_missing_fields(backend):
    backend.query_all.return_value = [
        {
            "id": 5,
            "projectName": "Launch",
            "CompanyID": "020",
            "startDateTime": "2026-12-11T10:30:00Z",
        }
    ]
    fields = {
        "projectName": "Launch  \n", "companyID": 20,
        "startDateTime": "2026-12-11T12:30:00+02:00", "endDateTime": None,
    }

    data = json.loads(await mcp_server.autotask_update("Projects", 5, fields))

    assert "did_not_stick" not in data
    assert data["not_returned"] == ["endDateTime"]


def test_read_back_matches_udfs_by_name():
    sent = [{"name": "Dev hours", "value": 45}]
    returned = [
        {"name": "Monthly Leakage", "value": "0.0000"},
        {"name": "DEV HOURS", "value": "45.00"},
    ]

    assert check_written_fields({"userDefinedFields": sent}, {"userDefinedFields": returned}) == {
        "now": {"userDefinedFields": returned},
    }


def test_read_back_reports_changed_and_missing_udfs_by_name():
    sent = [{"name": "Dev hours", "value": 45}, {"name": "Unknown", "value": "x"}]
    returned = [{"name": "Dev hours", "value": None}]

    result = check_written_fields({"userDefinedFields": sent}, {"userDefinedFields": returned})

    assert result["did_not_stick"] == ["userDefinedFields.Dev hours", "userDefinedFields.Unknown"]


def test_cleared_and_numeric_text_udfs_count_as_saved():
    sent = [{"name": "Dev hours", "value": None}, {"name": "Rate", "value": "4.5e1"}]
    returned = [{"name": "Rate", "value": "45.00"}]

    assert "did_not_stick" not in check_written_fields(
        {"userDefinedFields": sent}, {"userDefinedFields": returned}
    )
    assert "did_not_stick" not in check_written_fields({"userDefinedFields": sent[:1]}, {"id": 1})


@pytest.mark.parametrize(("sent", "returned"), [("02134", "2134"), ("1.10", "1.1")])
def test_numeric_looking_text_must_match_exactly(sent, returned):
    result = check_written_fields({"postalCode": sent}, {"postalCode": returned})
    assert result["did_not_stick"] == ["postalCode"]


@pytest.mark.parametrize(
    ("sent", "returned"),
    [
        ("2026-12-31", "2026-12-31T00:00:00.000Z"),
        ("45.00", 45.0),
        (45.0, "45.00"),
        ("4.5e1", 45),
    ],
)
def test_read_back_normalizes_dates_and_numbers(sent, returned):
    assert check_written_fields({"field": sent}, {"field": returned}) == {
        "now": {"field": returned},
    }
