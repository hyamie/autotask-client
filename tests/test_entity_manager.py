"""Tests for the EntityManager."""

from unittest.mock import AsyncMock, call

import pytest

from autotask.entities.manager import EntityManager
from autotask.exceptions import AutotaskAPIError
from autotask.models import Company, ProjectNote, Resource, Ticket, TicketNote
from autotask.query import Q


@pytest.fixture
def field_metadata():
    names = {
    "Companies": ("companyName",),
        "Contracts": ("endDate",),
        "Opportunities": ("status", "title"),
        "ProjectNotes": ("noteType", "projectID", "publish", "title"),
        "Resources": ("email",),
        "SomeEntity": ("isActive",),
        "Tasks": ("projectID", "title"),
        "TicketChecklistItems": ("itemName",),
        "TicketNotes": ("noteType", "publish", "ticketID", "title"),
        "Tickets": ("companyID", "priority", "status", "title"),
    }
    return {
        entity: {"fields": [{"name": name} for name in fields]}
        for entity, fields in names.items()
    }


@pytest.fixture
def mock_client(field_metadata):
    client = AsyncMock()

    def get(path):
        entity, _, suffix = path.partition("/")
        if suffix == "entityInformation/fields":
            return field_metadata[entity]
        return client.get.return_value

    client.get.side_effect = get
    return client


@pytest.fixture
def manager(mock_client):
    return EntityManager(mock_client)


class TestGet:
    @pytest.mark.asyncio
    async def test_typed(self, manager, mock_client):
        mock_client.get.return_value = {
            "item": {"id": 123, "title": "Test", "status": 1, "companyID": 456}
        }
        result = await manager.get(Ticket, 123)
        assert isinstance(result, Ticket)
        assert result.id == 123
        assert result.title == "Test"
        mock_client.get.assert_called_once_with("Tickets/123")

    @pytest.mark.asyncio
    async def test_generic_string(self, manager, mock_client):
        mock_client.get.return_value = {"item": {"id": 1, "name": "Test"}}
        result = await manager.get("SomeEntity", 1)
        assert isinstance(result, dict)
        assert result["id"] == 1
        mock_client.get.assert_called_once_with("SomeEntity/1")

    @pytest.mark.asyncio
    async def test_child_entity(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 1, "ticketID": 100, "title": "Note 1"}]
        result = await manager.get(TicketNote, 1, parent_id=100)
        assert isinstance(result, TicketNote)
        mock_client.get.assert_awaited_once_with("TicketNotes/entityInformation/fields")
        mock_client.query_all.assert_awaited_once_with(
            "TicketNotes",
            [
                {"field": "id", "op": "eq", "value": 1},
                {"field": "ticketID", "op": "eq", "value": 100},
            ],
            include_fields=None,
        )

    @pytest.mark.asyncio
    async def test_child_without_parent_uses_flat_path(self, manager, mock_client):
        mock_client.get.return_value = {
            "item": {"id": 1, "ticketID": 100, "title": "Note 1"}
        }
        result = await manager.get(TicketNote, 1)
        assert isinstance(result, TicketNote)
        mock_client.get.assert_called_once_with("TicketNotes/1")

    @pytest.mark.asyncio
    async def test_response_without_item_key(self, manager, mock_client):
        mock_client.get.return_value = {"id": 1, "companyName": "Acme"}
        result = await manager.get(Company, 1)
        assert isinstance(result, Company)
        assert result.companyName == "Acme"

    @pytest.mark.asyncio
    async def test_string_entity_resolves_to_model(self, manager, mock_client):
        mock_client.get.return_value = {"item": {"id": 1, "title": "Test"}}
        result = await manager.get("Tickets", 1)
        assert isinstance(result, Ticket)


class TestQuery:
    @pytest.mark.asyncio
    async def test_typed(self, manager, mock_client):
        mock_client.query_all.return_value = [
            {"id": 1, "title": "T1", "status": 8},
            {"id": 2, "title": "T2", "status": 8},
        ]
        results = await manager.query(Ticket, Q(status=8))
        assert len(results) == 2
        assert all(isinstance(r, Ticket) for r in results)
        mock_client.query_all.assert_called_once_with(
            "Tickets",
            [{"field": "status", "op": "eq", "value": 8}],
            max_records=None,
            include_fields=None,
        )

    @pytest.mark.asyncio
    async def test_generic(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 1}]
        results = await manager.query("SomeEntity", Q(isActive=True))
        assert isinstance(results[0], dict)

    @pytest.mark.asyncio
    async def test_multiple_filters(self, manager, mock_client):
        mock_client.query_all.return_value = []
        await manager.query(Ticket, Q(status=8), Q(priority=4))
        filters = mock_client.query_all.call_args[0][1]
        assert len(filters) == 2

    @pytest.mark.asyncio
    async def test_child_entity(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 1, "projectID": 100}]
        await manager.query(ProjectNote, Q(noteType=5), parent_id=100)
        mock_client.query_all.assert_called_once_with(
            "ProjectNotes",
            [
                {"field": "noteType", "op": "eq", "value": 5},
                {"field": "projectID", "op": "eq", "value": 100},
            ],
            max_records=None,
            include_fields=None,
        )

    @pytest.mark.asyncio
    async def test_max_records(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 1}]
        await manager.query(Ticket, Q(status=1), max_records=10)
        mock_client.query_all.assert_called_once_with(
            "Tickets",
            [{"field": "status", "op": "eq", "value": 1}],
            max_records=10,
            include_fields=None,
        )

    @pytest.mark.asyncio
    async def test_no_filters(self, manager, mock_client):
        mock_client.query_all.return_value = []
        await manager.query("SomeEntity")
        mock_client.query_all.assert_called_once_with(
            "SomeEntity", [], max_records=None, include_fields=None
        )


class TestCreate:
    @pytest.mark.asyncio
    async def test_returns_item(self, manager, mock_client):
        mock_client.post.return_value = {
            "item": {"id": 999, "title": "New", "status": 1, "companyID": 100}
        }
        ticket = Ticket(title="New", status=1, companyID=100)
        result = await manager.create(ticket)
        assert isinstance(result, Ticket)
        assert result.id == 999
        mock_client.post.assert_called_once_with(
            "Tickets", json={"title": "New", "status": 1, "companyID": 100}
        )

    @pytest.mark.asyncio
    async def test_item_id_triggers_fetch(self, manager, mock_client):
        mock_client.post.return_value = {"itemId": 999}
        mock_client.get.return_value = {
            "item": {"id": 999, "title": "New", "status": 1}
        }
        ticket = Ticket(title="New", status=1, companyID=100)
        result = await manager.create(ticket)
        assert result.id == 999
        assert mock_client.get.await_args_list == [
            call("Tickets/entityInformation/fields"),
            call("Tickets/999"),
        ]

    @pytest.mark.asyncio
    async def test_child_entity_uses_parent_from_field(self, manager, mock_client):
        mock_client.post.return_value = {
            "item": {"id": 1, "ticketID": 100, "title": "Note"}
        }
        note = TicketNote(ticketID=100, title="Note", noteType=5, publish=1)
        result = await manager.create(note)
        assert isinstance(result, TicketNote)
        mock_client.post.assert_called_once()
        call_path = mock_client.post.call_args[0][0]
        assert call_path == "Tickets/100/Notes"

    @pytest.mark.asyncio
    async def test_child_entity_explicit_parent_id(self, manager, mock_client):
        mock_client.post.return_value = {
            "item": {"id": 1, "projectID": 100, "title": "Note"}
        }
        note = ProjectNote(title="Note", noteType=5, publish=1)
        await manager.create(note, parent_id=100)
        call_path = mock_client.post.call_args[0][0]
        assert call_path == "Projects/100/Notes"

    @pytest.mark.asyncio
    async def test_child_entity_missing_parent_id_raises(self, manager, mock_client):
        from autotask.entity_paths import WriteRouteError

        note = ProjectNote(title="Note", noteType=5, publish=1)
        with pytest.raises(WriteRouteError, match=r"under its parent \(Projects\): pass parent_id"):
            await manager.create(note)
        mock_client.post.assert_not_called()



class TestUpdate:
    @pytest.mark.asyncio
    async def test_update(self, manager, mock_client):
        mock_client.patch.return_value = {
            "item": {"id": 1, "title": "Updated", "status": 5}
        }
        ticket = Ticket(id=1, title="Updated", status=5)
        result = await manager.update(ticket)
        assert isinstance(result, Ticket)
        assert result.status == 5
        mock_client.patch.assert_called_once_with(
            "Tickets", json={"id": 1, "title": "Updated", "status": 5}
        )

    @pytest.mark.asyncio
    async def test_update_child_entity(self, manager, mock_client):
        mock_client.patch.return_value = {
            "item": {"id": 1, "ticketID": 100, "title": "Updated"}
        }
        note = TicketNote(id=1, ticketID=100, title="Updated", noteType=5, publish=1)
        await manager.update(note)
        call_path = mock_client.patch.call_args[0][0]
        assert call_path == "Tickets/100/Notes"


class TestDelete:
    @pytest.mark.asyncio
    async def test_delete(self, manager, mock_client):
        mock_client.delete.return_value = {"itemId": 1}
        await manager.delete(Ticket, 1)
        mock_client.delete.assert_called_once_with("Tickets/1")

    @pytest.mark.asyncio
    async def test_delete_child_entity(self, manager, mock_client):
        mock_client.delete.return_value = {"itemId": 1}
        await manager.delete(TicketNote, 1, parent_id=100)
        mock_client.delete.assert_called_once_with("Tickets/100/Notes/1")


class TestMetadata:
    @pytest.mark.asyncio
    async def test_entity_info(self, manager, mock_client):
        mock_client.get.return_value = {"canQuery": True, "canCreate": True}
        await manager.entity_info(Ticket)
        mock_client.get.assert_called_once_with("Tickets/entityInformation")

    @pytest.mark.asyncio
    async def test_field_info(self, manager, mock_client):
        expected = {"fields": [{"name": "companyName"}]}
        response = await manager.field_info("Companies")
        assert response == expected
        response["fields"].append({"name": "test"})
        assert await manager.field_info("Companies") == expected
        mock_client.get.assert_called_once_with(
            "Companies/entityInformation/fields"
        )

    @pytest.mark.asyncio
    async def test_entity_info_generic(self, manager, mock_client):
        mock_client.get.return_value = {}
        await manager.entity_info("SomeEntity")
        mock_client.get.assert_called_once_with("SomeEntity/entityInformation")

    @pytest.mark.asyncio
    async def test_user_defined_field_info(self, manager, mock_client, field_metadata):
        expected = {
            "fields": [
                {
                    "name": "Service Tier",
                    "isPickList": True,
                    "picklistValues": [{"value": "1", "label": "Gold"}],
                }
            ]
        }
        mock_client.get.return_value = expected
        assert await manager.user_defined_field_info(Ticket) == expected
        mock_client.get.assert_awaited_once_with("Tickets/entityInformation/userDefinedFields")
        assert await manager.field_info(Ticket) == field_metadata["Tickets"]

    @pytest.mark.asyncio
    async def test_user_defined_field_info_empty(self, manager, mock_client):
        mock_client.get.return_value = {"fields": []}
        assert await manager.user_defined_field_info("Companies") == {"fields": []}
        mock_client.get.assert_awaited_once_with("Companies/entityInformation/userDefinedFields")

    @pytest.mark.asyncio
    async def test_user_defined_field_info_propagates_errors(self, manager, mock_client):
        mock_client.get.side_effect = AutotaskAPIError("Access denied", status_code=403)
        with pytest.raises(AutotaskAPIError, match="Access denied"):
            await manager.user_defined_field_info(Ticket)


class TestResolvePicklist:
    @pytest.mark.asyncio
    async def test_returns_id_label_mapping(self, manager, field_metadata):
        field_metadata["Tickets"] = {
            "fields": [
                {
                    "name": "status",
                    "picklistValues": [
                        {"value": "1", "label": "New"},
                        {"value": "5", "label": "Complete"},
                        {"value": "8", "label": "In Progress"},
                    ],
                },
                {"name": "title"},
            ]
        }
        result = await manager.resolve_picklist(Ticket, "status")
        assert result == {1: "New", 5: "Complete", 8: "In Progress"}

    @pytest.mark.asyncio
    async def test_field_not_found_returns_empty(self, manager):
        result = await manager.resolve_picklist(Ticket, "nonexistent")
        assert result == {}

    @pytest.mark.asyncio
    async def test_field_with_no_picklist_values(self, manager):
        result = await manager.resolve_picklist(Ticket, "status")
        assert result == {}

    @pytest.mark.asyncio
    async def test_skips_entries_with_null_value(self, manager, field_metadata):
        field_metadata["Tickets"] = {
            "fields": [
                {
                    "name": "priority",
                    "picklistValues": [
                        {"value": "1", "label": "Critical"},
                        {"value": None, "label": "Unknown"},
                        {"value": "3", "label": "Low"},
                    ],
                }
            ]
        }
        result = await manager.resolve_picklist(Ticket, "priority")
        assert result == {1: "Critical", 3: "Low"}


class TestWhoami:
    @pytest.mark.asyncio
    async def test_returns_resource_for_authenticated_user(self, manager, mock_client):
        mock_client.username = "test@example.com"
        mock_client.query_all.return_value = [
            {"id": 123, "firstName": "Test", "lastName": "User", "email": "test@example.com"}
        ]
        result = await manager.whoami()
        assert isinstance(result, Resource)
        assert result.id == 123
        assert result.firstName == "Test"

    @pytest.mark.asyncio
    async def test_raises_when_no_resource_found(self, manager, mock_client):
        mock_client.username = "unknown@example.com"
        mock_client.query_all.return_value = []
        from autotask.exceptions import AutotaskNotFoundError

        with pytest.raises(AutotaskNotFoundError, match="No resource found"):
            await manager.whoami()


class TestIncludeFields:
    """Asking Autotask for only some fields keeps a result small enough for an agent to read."""

    @pytest.mark.asyncio
    async def test_query_with_fields_returns_plain_rows(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 1, "status": 8}]
        results = await manager.query(Ticket, Q(status=8), fields=["status"])
        assert results == [{"id": 1, "status": 8}]  # not a Ticket full of defaults
        assert mock_client.query_all.call_args.kwargs["include_fields"] == ["status"]

    @pytest.mark.asyncio
    async def test_get_with_fields_is_an_id_query(self, manager, mock_client):
        mock_client.query_all.return_value = [{"id": 7, "endDate": "2033-11-16"}]
        result = await manager.get("Contracts", 7, fields=["endDate"])
        assert result == {"id": 7, "endDate": "2033-11-16"}
        mock_client.get.assert_awaited_once_with("Contracts/entityInformation/fields")
        mock_client.query_all.assert_called_once_with(
            "Contracts", [{"field": "id", "op": "eq", "value": 7}], include_fields=["endDate"]
        )

    @pytest.mark.asyncio
    async def test_get_with_fields_not_found(self, manager, mock_client):
        from autotask.exceptions import AutotaskNotFoundError

        mock_client.query_all.return_value = []
        with pytest.raises(AutotaskNotFoundError):
            await manager.get("Contracts", 7, fields=["endDate"])

class TestRawWrites:
    """Writes for entities without a model: Autotask's capability flag, then the spec's route."""

    @pytest.mark.asyncio
    async def test_create_raw_top_level(self, manager, mock_client):
        mock_client.get.return_value = {"info": {"canCreate": True}}
        mock_client.post.return_value = {"itemId": 7}
        mock_client.query_all.return_value = [{"id": 7, "title": "New opp"}]
        result = await manager.create_raw("Opportunities", {"id": 1, "title": "New opp"})
        assert result == {"id": 7, "title": "New opp"}
        assert mock_client.get.await_args_list == [
            call("Opportunities/entityInformation/fields"),
            call("Opportunities/entityInformation"),
        ]
        mock_client.post.assert_called_once_with("Opportunities", json={"title": "New opp"})

    @pytest.mark.asyncio
    async def test_create_raw_child(self, manager, mock_client):
        mock_client.get.return_value = {"info": {"canCreate": True}}
        mock_client.post.return_value = {"item": {"id": 3, "itemName": "Order equipment"}}
        result = await manager.create_raw(
            "TicketChecklistItems", {"itemName": "Order equipment"}, parent_id=55
        )
        assert result["id"] == 3
        mock_client.post.assert_called_once_with(
            "Tickets/55/ChecklistItems", json={"itemName": "Order equipment"}
        )

    @pytest.mark.asyncio
    async def test_create_raw_refused_when_autotask_disallows(self, manager, mock_client):
        from autotask.entity_paths import WriteRouteError

        mock_client.get.return_value = {"info": {"canCreate": False}}
        with pytest.raises(WriteRouteError, match="does not allow canCreate"):
            await manager.create_raw("Opportunities", {"title": "x"})
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_raw_patches_named_fields(self, manager, mock_client):
        mock_client.get.return_value = {"info": {"canUpdate": True}}
        mock_client.patch.return_value = {"itemId": 42}
        mock_client.query_all.return_value = [{"id": 42, "status": 2}]
        result = await manager.update_raw("Opportunities", 42, {"status": 2})
        assert result == {"id": 42, "status": 2}
        mock_client.patch.assert_called_once_with("Opportunities", json={"status": 2, "id": 42})

    @pytest.mark.asyncio
    async def test_failed_read_back_is_not_a_failed_write(self, manager, mock_client):
        from autotask.exceptions import AutotaskError

        mock_client.get.return_value = {"info": {"canUpdate": True}}
        mock_client.patch.return_value = {"itemId": 42}
        mock_client.query_all.side_effect = AutotaskError("query refused")
        result = await manager.update_raw("Opportunities", 42, {"status": 2})
        assert result == {"id": 42, "read_back_error": "AutotaskError: query refused"}

    @pytest.mark.asyncio
    async def test_typed_task_writes_under_its_project(self, manager, mock_client):
        from autotask.models import Task

        mock_client.post.return_value = {"item": {"id": 9, "projectID": 3, "title": "T"}}
        await manager.create(Task(projectID=3, title="T"))
        mock_client.post.assert_called_once_with(
            "Projects/3/Tasks", json={"projectID": 3, "title": "T"}
        )

    @pytest.mark.asyncio
    async def test_typed_model_without_parent_ignores_parent_id(self, manager, mock_client):
        mock_client.post.return_value = {"item": {"id": 1, "title": "T"}}
        await manager.create(Ticket(title="T", status=1, companyID=2), parent_id=77)
        mock_client.post.assert_called_once_with(
            "Tickets", json={"title": "T", "status": 1, "companyID": 2}
        )

    @pytest.mark.asyncio
    async def test_read_back_timeout_still_reports_the_written_id(self, manager, mock_client):
        mock_client.get.return_value = {"info": {"canCreate": True}}
        mock_client.post.return_value = {"itemId": 71}
        mock_client.query_all.side_effect = RuntimeError("read timeout after retries")
        result = await manager.create_raw("Opportunities", {"title": "x"})
        assert result == {"id": 71, "read_back_error": "RuntimeError: read timeout after retries"}

    @pytest.mark.asyncio
    async def test_task_reads_and_deletes_keep_the_flat_path(self, manager, mock_client):
        from autotask.models import Task

        mock_client.query_all.return_value = [{"id": 9, "projectID": 3}]
        await manager.get(Task, 9, parent_id=3)
        mock_client.query_all.assert_awaited_once_with(
            "Tasks",
            [
                {"field": "id", "op": "eq", "value": 9},
                {"field": "projectID", "op": "eq", "value": 3},
            ],
            include_fields=None,
        )
        await manager.delete(Task, 9, parent_id=3)
        mock_client.delete.assert_called_once_with("Tasks/9")

    @pytest.mark.asyncio
    async def test_missing_parent_is_still_a_value_error(self, manager):
        note = ProjectNote(title="Note", noteType=5, publish=1)
        with pytest.raises(ValueError):
            await manager.create(note)

    @pytest.mark.asyncio
    async def test_task_update_reads_its_project_when_none_is_given(
        self, manager, mock_client, field_metadata
    ):
        from autotask.models import Task

        field_metadata["Tasks"] = {"fields": [{"name": "ProjectID"}, {"name": "title"}]}
        mock_client.query_all.return_value = [{"id": 9, "ProjectID": 3}]
        mock_client.patch.return_value = {"item": {"id": 9, "projectID": 3, "title": "Renamed"}}
        await manager.update(Task(id=9, title="Renamed"))
        mock_client.query_all.assert_called_once_with(
            "Tasks", [{"field": "id", "op": "eq", "value": 9}], include_fields=["ProjectID"]
        )
        mock_client.patch.assert_called_once_with(
            "Projects/3/Tasks", json={"id": 9, "title": "Renamed"}
        )

    @pytest.mark.asyncio
    async def test_update_fields_reads_a_modeled_record_back(self, manager, mock_client):
        mock_client.patch.return_value = {"itemId": 5}
        mock_client.query_all.return_value = [{"id": 5, "status": 5, "title": "T"}]
        row = await manager.update_fields("Tickets", 5, {"status": 5})
        assert row == {"id": 5, "status": 5, "title": "T"}
        mock_client.patch.assert_called_once_with("Tickets", json={"status": 5, "id": 5})

    @pytest.mark.asyncio
    async def test_update_fields_writes_an_unmodeled_record_raw(self, manager, mock_client):
        mock_client.get.return_value = {"info": {"canUpdate": True}}
        mock_client.patch.return_value = {"itemId": 9}
        mock_client.query_all.return_value = [{"id": 9, "status": 2}]
        assert await manager.update_fields("Opportunities", 9, {"status": 2}) == {"id": 9, "status": 2}
        mock_client.patch.assert_called_once_with("Opportunities", json={"status": 2, "id": 9})
