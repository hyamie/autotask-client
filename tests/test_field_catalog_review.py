from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest

from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities.manager import EntityManager
from autotask.exceptions import AutotaskError
from autotask.metadata import FieldCatalog

_BASE_URL = "https://example.invalid/atservicesrest"


def _identity():
    return _BASE_URL, "tenant@example.invalid"


async def test_field_cache_is_shared_only_with_the_same_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOTASK_CACHE_DIR", str(tmp_path))
    for username, label, expected_fetches in (
        ("first@example.invalid", "First", 1),
        ("second@example.invalid", "Second", 1),
        ("first@example.invalid", "First", 0),
    ):
        config = AutotaskConfig(
            username=username, secret="secret", integration_code="code", api_url=_BASE_URL
        )
        response = {
            "fields": [{"name": "status", "picklistValues": [{"value": 1, "label": label}]}]
        }
        client = AutotaskClient(config)
        fetch = AsyncMock(return_value=response if expected_fetches else None)
        monkeypatch.setattr(client, "get", fetch)
        manager = EntityManager(client)
        async with client:
            key = sha256(f"{client.base_url}\0{username}".encode()).hexdigest()[:16]
            assert await manager.resolve_picklist("Tickets", "status") == {1: label}
        assert fetch.await_count == expected_fetches
        assert (tmp_path / key / "Tickets.json").is_file()

    assert len(list(tmp_path.iterdir())) == 2


async def test_empty_fields_are_not_cached(tmp_path):
    response = {"fields": [{"name": "status"}]}
    fetch = AsyncMock(side_effect=[{"fields": []}, response])
    catalog = FieldCatalog(fetch, tmp_path, identity=_identity)

    with pytest.raises(AutotaskError, match="returned an empty field list"):
        await catalog.get("Tickets")
    assert not list(tmp_path.rglob("*.json"))

    assert (await catalog.get("Tickets")).response == response
    assert fetch.await_count == 2


async def test_failed_field_cache_write_keeps_the_in_process_entry(tmp_path, monkeypatch, caplog):
    response = {"fields": [{"name": "status"}]}
    fetch = AsyncMock(return_value=response)
    catalog = FieldCatalog(fetch, tmp_path, identity=_identity)
    monkeypatch.setattr(catalog, "_write", Mock(side_effect=OSError("disk full")))

    fields = await catalog.get("Tickets")

    assert fields.response == response
    assert await catalog.get("Tickets") is fields
    fetch.assert_awaited_once_with("Tickets")
    assert "Could not write the field cache for Tickets: disk full" in caplog.text


async def test_unusable_cache_directory_does_not_hide_fetch_failure(tmp_path, caplog):
    cache_path = tmp_path / "not-a-directory"
    cache_path.touch()
    response = {"fields": [{"name": "status"}]}
    fetch = AsyncMock(side_effect=[OSError("fetch failed"), response])
    catalog = FieldCatalog(fetch, cache_path, identity=_identity)

    with pytest.raises(OSError, match="fetch failed"):
        await catalog.get("Tickets")
    assert fetch.await_count == 1

    assert (await catalog.get("Tickets")).response == response
    assert "Could not read the field cache for Tickets" in caplog.text


@pytest.mark.parametrize(
    ("entity", "parent_entity", "reference", "field"),
    [
        ("ExpenseItems", "Expenses", "ExpenseReport", "expenseReportID"),
        ("ExpenseItems", "ExpenseReports", "ExpenseReport", "expenseReportID"),
        (
            "UserDefinedFieldListItems",
            "UserDefinedFields",
            "UserDefinedFieldDefinition",
            "userDefinedFieldDefinitionID",
        ),
        ("ReadOnlyChild", "Companies", "Company", "companyID"),
    ],
)
async def test_child_reads_match_parent_references(entity, parent_entity, reference, field):
    client = AsyncMock(spec=AutotaskClient)
    client.get.return_value = {
        "fields": [{"name": field, "isReference": True, "referenceEntityType": reference}]
    }
    client.query_all.return_value = []
    manager = EntityManager(client)

    await manager.query(entity, parent_id=5, parent_entity=parent_entity)

    client.query_all.assert_awaited_once_with(
        entity,
        [{"field": field, "op": "eq", "value": 5}],
        max_records=None,
        include_fields=None,
    )
