"""Tests for MCP server tools."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from autotask.entities.manager import EntityManager
from autotask.mcp_server import _get_manager as _REAL_GET_MANAGER
from autotask.models import Resource, Ticket


@pytest.fixture
def mock_manager():
    manager = AsyncMock(spec=EntityManager)
    client = AsyncMock()
    fields = {
        "Opportunities": ["title", "status", "lossReason"],
        "Tasks": ["title", "estimatedHours", "projectID"],
        "TicketChecklistItems": ["isCompleted", "itemName"],
        "Tickets": ["title", "status", "companyID", "contractID"],
    }

    def metadata(path):
        entity, _, suffix = path.partition("/")
        if suffix == "entityInformation/fields":
            return {"fields": [{"name": name} for name in fields[entity]]}
        return {"info": {"canCreate": True, "canUpdate": True}}

    client.get.side_effect = metadata
    manager.prepare_write.side_effect = EntityManager(client).prepare_write
    return manager


@pytest.fixture(autouse=True)
def patch_get_manager(mock_manager):
    with patch("autotask.mcp_server._get_manager", return_value=mock_manager):
        yield


class TestAutotaskQuery:
    @pytest.mark.asyncio
    async def test_query_returns_results(self, mock_manager):
        from autotask.mcp_server import autotask_query

        mock_manager.query.return_value = [
            Ticket(id=1, title="Test", status=8),
            Ticket(id=2, title="Other", status=1),
        ]
        result = await autotask_query("Tickets", {"status": 8}, limit=50)
        data = json.loads(result)
        assert len(data) == 2
        assert data[0]["id"] == 1

    @pytest.mark.asyncio
    async def test_query_invalid_entity_name(self):
        from autotask.mcp_server import autotask_query

        result = await autotask_query("'; DROP TABLE--", {})
        data = json.loads(result)
        assert "error" in data

    @pytest.mark.asyncio
    async def test_query_caps_limit(self, mock_manager):
        from autotask.mcp_server import autotask_query

        mock_manager.query.return_value = []
        await autotask_query("Tickets", {}, limit=9999)
        call_kwargs = mock_manager.query.call_args[1]
        assert call_kwargs["max_records"] == 500


class TestAutotaskGet:
    @pytest.mark.asyncio
    async def test_get_returns_entity(self, mock_manager):
        from autotask.mcp_server import autotask_get

        mock_manager.get.return_value = Ticket(id=42, title="Got it", status=8)
        result = await autotask_get("Tickets", 42)
        data = json.loads(result)
        assert data["id"] == 42
        assert data["title"] == "Got it"

    @pytest.mark.asyncio
    async def test_get_invalid_entity_name(self):
        from autotask.mcp_server import autotask_get

        result = await autotask_get("123bad", 1)
        data = json.loads(result)
        assert "error" in data


class TestAutotaskCreate:
    @pytest.mark.asyncio
    async def test_create_returns_entity(self, mock_manager):
        from autotask.mcp_server import autotask_create

        mock_manager.write_and_read.return_value = {
            "id": 99, "title": "New", "status": 1, "companyID": 100,
        }
        result = await autotask_create(
            "Tickets", {"title": "New", "status": 1, "companyID": 100}
        )
        data = json.loads(result)
        assert data["id"] == 99

    @pytest.mark.asyncio
    async def test_create_unmodeled_entity_uses_the_generic_path(self, mock_manager):
        from autotask.mcp_server import autotask_create

        mock_manager.write_and_read.return_value = {"id": 5, "title": "Opp"}
        result = await autotask_create("Opportunities", {"title": "Opp"})
        assert json.loads(result) == {"id": 5, "title": "Opp"}
        write = mock_manager.write_and_read.await_args.args[0]
        assert write.path == "Opportunities" and write.body == {"title": "Opp"}

    @pytest.mark.asyncio
    async def test_create_route_error_is_reported(self, mock_manager):
        from autotask.mcp_server import autotask_create

        data = json.loads(await autotask_create("TicketChecklistItems", {"itemName": "x"}))
        assert "pass parent_id" in data["error"]
        mock_manager.write_and_read.assert_not_awaited()



class TestAutotaskUpdate:
    @pytest.mark.asyncio
    async def test_update_returns_entity(self, mock_manager):
        from autotask.mcp_server import autotask_update

        mock_manager.write_and_read.return_value = {"id": 42, "title": "Updated", "status": 5}
        result = await autotask_update("Tickets", 42, {"status": 5})
        data = json.loads(result)
        assert data["status"] == 5

    @pytest.mark.asyncio
    async def test_update_unmodeled_entity_uses_the_generic_path(self, mock_manager):
        from autotask.mcp_server import autotask_update

        mock_manager.write_and_read.return_value = {"id": 42, "status": 2}
        result = await autotask_update("Opportunities", 42, {"status": 2})
        assert json.loads(result) == {"id": 42, "status": 2}
        write = mock_manager.write_and_read.await_args.args[0]
        assert write.path == "Opportunities" and write.body == {"id": 42, "status": 2}



class TestAutotaskUpdateMany:
    @pytest.fixture(autouse=True)
    def stub_bulk_budget(self, mock_manager):
        mock_manager._client = AsyncMock()

    @pytest.mark.asyncio
    async def test_updates_each_record_and_reports_the_fields_now_held(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        mock_manager.write_and_read.side_effect = [
            {"id": 1, "status": 2, "lossReason": 2, "title": "a"},
            {"id": 2, "status": 2, "lossReason": 2, "title": "b"},
        ]
        fields = {"status": 2, "lossReason": 2}
        data = json.loads(
            await autotask_update_many(
                "Opportunities", [{"id": 1, "fields": fields}, {"id": 2, "fields": fields}]
            )
        )
        assert data["requested"] == 2 and data["updated"] == 2 and data["failed"] == 0
        assert data["results"][0] == {"id": 1, "ok": True, "now": {"status": 2, "lossReason": 2}}
        assert mock_manager.write_and_read.await_count == 2

    @pytest.mark.asyncio
    async def test_one_failure_is_reported_and_the_rest_still_run(self, mock_manager):
        from autotask.exceptions import AutotaskError
        from autotask.mcp_server import autotask_update_many

        mock_manager.write_and_read.side_effect = [AutotaskError("locked"), {"id": 2, "status": 2}]
        data = json.loads(
            await autotask_update_many(
                "Opportunities",
                [{"id": 1, "fields": {"status": 2}}, {"id": 2, "fields": {"status": 2}}],
            )
        )
        assert data["updated"] == 1 and data["failed"] == 1
        assert data["results"][0] == {"id": 1, "ok": False, "error": "locked"}

    @pytest.mark.asyncio
    async def test_three_failures_in_a_row_stop_the_batch(self, mock_manager):
        from autotask.exceptions import AutotaskError
        from autotask.mcp_server import autotask_update_many

        mock_manager.write_and_read.side_effect = AutotaskError("auth expired")
        updates = [{"id": n, "fields": {"status": 2}} for n in range(1, 6)]
        data = json.loads(await autotask_update_many("Opportunities", updates))
        assert mock_manager.write_and_read.await_count == 3
        assert data["failed"] == 5
        assert data["results"][3]["error"].startswith("not run")

    @pytest.mark.asyncio
    async def test_a_failed_read_back_reports_no_field_values(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        mock_manager.write_and_read.return_value = {"id": 1, "read_back_error": "AutotaskError: x"}
        data = json.loads(await autotask_update_many("Opportunities", [{"id": 1, "fields": {"status": 2}}]))
        assert data["results"] == [{"id": 1, "ok": True, "read_back_error": "AutotaskError: x"}]

    @pytest.mark.asyncio
    async def test_a_value_json_cannot_carry_writes_nothing(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        updates = [
            {"id": 1, "fields": {"estimatedHours": 1}, "parent_id": 55},
            {"id": 2, "fields": {"estimatedHours": "NaN"}, "parent_id": 55},
        ]
        data = json.loads(await autotask_update_many("Tasks", updates))
        assert "id 2" in data["error"] and "nothing was written" in data["error"]
        mock_manager.write_and_read.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_lone_surrogate_writes_nothing(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        updates = [
            {"id": 1, "fields": {"title": "ok"}, "parent_id": 55},
            {"id": 2, "fields": {"title": "bad \ud800"}, "parent_id": 55},
        ]
        data = json.loads(await autotask_update_many("Tasks", updates))
        assert "id 2" in data["error"] and "nothing was written" in data["error"]
        mock_manager.write_and_read.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unmodeled_child_without_its_parent_writes_nothing(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        updates = [
            {"id": 1, "fields": {"isCompleted": True}, "parent_id": 55},
            {"id": 2, "fields": {"isCompleted": True}},
        ]
        data = json.loads(await autotask_update_many("TicketChecklistItems", updates))
        assert "id 2" in data["error"] and "pass parent_id" in data["error"]
        mock_manager.write_and_read.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_field_missing_from_the_read_back_is_not_reported_as_null(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        mock_manager.write_and_read.return_value = {"id": 5, "status": 5}
        data = json.loads(
            await autotask_update_many("Tickets", [{"id": 5, "fields": {"status": 5, "contractID": None}}])
        )
        assert data["results"] == [
            {"id": 5, "ok": True, "now": {"status": 5}, "not_returned": ["contractID"]}
        ]

    @pytest.mark.asyncio
    async def test_a_bad_field_value_on_a_modeled_entity_writes_nothing(self, mock_manager):
        from autotask.mcp_server import autotask_update_many

        data = json.loads(
            await autotask_update_many(
                "Tickets",
                [{"id": 5, "fields": {"status": 5}}, {"id": 6, "fields": {"status": "not a number"}}],
            )
        )
        assert "id 6" in data["error"] and "nothing was written" in data["error"]
        mock_manager.write_and_read.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "updates",
        [
            [],
            [{"id": 1, "fields": {}}],
            [{"id": 1, "fields": {"status": 2}}, {"id": 1, "fields": {"status": 2}}],
            [{"id": 0, "fields": {"status": 2}}],
            [{"id": True, "fields": {"status": 2}}],
            [{"id": 1, "fields": {"id": 9}}],
            [{"id": 1, "fields": {"status": 2}, "extra": 1}],
            [{"id": n, "fields": {"status": 2}} for n in range(1, 52)],
        ],
    )
    async def test_a_bad_batch_writes_nothing(self, mock_manager, updates):
        from autotask.mcp_server import autotask_update_many

        data = json.loads(await autotask_update_many("Opportunities", updates))
        assert "error" in data
        mock_manager.write_and_read.assert_not_called()


class TestAutotaskDelete:
    @pytest.mark.asyncio
    async def test_delete_returns_confirmation(self, mock_manager):
        from autotask.mcp_server import autotask_delete

        mock_manager.delete.return_value = None
        result = await autotask_delete("Tickets", 42)
        data = json.loads(result)
        assert data["status"] == "deleted"
        assert data["id"] == 42


class TestAutotaskResolvePicklist:
    @pytest.mark.asyncio
    async def test_resolve_picklist(self, mock_manager):
        from autotask.mcp_server import autotask_resolve_picklist

        mock_manager.resolve_picklist.return_value = {1: "New", 5: "Complete"}
        result = await autotask_resolve_picklist("Tickets", "status")
        data = json.loads(result)
        assert data["1"] == "New"
        assert data["5"] == "Complete"


class TestAutotaskWhoami:
    @pytest.mark.asyncio
    async def test_whoami(self, mock_manager):
        from autotask.mcp_server import autotask_whoami

        mock_manager.whoami.return_value = Resource(
            id=123, firstName="Test", lastName="User"
        )
        result = await autotask_whoami()
        data = json.loads(result)
        assert data["id"] == 123
        assert data["firstName"] == "Test"


class TestAutotaskEntityInfo:
    @pytest.mark.asyncio
    async def test_entity_info(self, mock_manager):
        from autotask.mcp_server import autotask_entity_info

        mock_manager.entity_info.return_value = {"canCreate": True, "canQuery": True}
        result = await autotask_entity_info("Tickets")
        data = json.loads(result)
        assert data["canCreate"] is True


class TestAutotaskFieldInfo:
    @pytest.mark.asyncio
    async def test_field_info(self, mock_manager):
        from autotask.mcp_server import autotask_field_info

        mock_manager.field_info.return_value = {
            "fields": [{"name": "title", "type": "string"}]
        }
        result = await autotask_field_info("Tickets")
        data = json.loads(result)
        assert data["fields"][0]["name"] == "title"


class TestMCPServerRegistration:
    @pytest.mark.asyncio
    async def test_server_has_expected_tools(self):
        from autotask.mcp_server import mcp

        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        expected = {
            "autotask_query",
            "autotask_get",
            "autotask_create",
            "autotask_update",
            "autotask_update_many",
            "autotask_batch",
            "autotask_delete",
            "autotask_entity_info",
            "autotask_field_info",
            "autotask_resolve_picklist",
            "autotask_whoami",
        }
        assert expected.issubset(tool_names), f"Missing tools: {expected - tool_names}"

    def test_server_name_and_version(self):
        from autotask.mcp_server import mcp

        assert mcp.name == "autotask"


class TestSharedClient:
    """One client per process, so its 3-in-flight cap covers parallel tool calls."""

    @pytest.mark.asyncio
    async def test_parallel_calls_share_one_connected_client(self, monkeypatch):
        import asyncio

        from autotask import mcp_server

        connects = []

        class FakeClient:
            def __init__(self, config):
                pass

            async def connect(self):
                connects.append(1)
                await asyncio.sleep(0)

        monkeypatch.setattr(mcp_server, "_shared", None)
        monkeypatch.setattr(mcp_server, "AutotaskClient", FakeClient)
        monkeypatch.setattr(mcp_server.AutotaskConfig, "from_env", classmethod(lambda cls: object()))
        managers = await asyncio.gather(*(_REAL_GET_MANAGER() for _ in range(6)))
        assert len({id(m) for m in managers}) == 1
        assert connects == [1]
