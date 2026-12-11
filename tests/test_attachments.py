"""Tests for downloading attachment content through the MCP tool."""

from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from autotask.client import AutotaskClient
from autotask.entities.manager import EntityManager
from autotask.mcp_server import autotask_attachment_download

_PDF = b"%PDF-1.4 test"


def _response(**item):
    """The envelope Autotask answers with, as read live on 2026-12-11."""
    return {"items": [{"id": 30877, **item}], "pageDetails": {"count": 1}}


@pytest.fixture
def attachment_client(tmp_path, monkeypatch):
    client = AsyncMock(spec=AutotaskClient)
    client.get.return_value = _response(
        data=base64.b64encode(_PDF).decode(),
        title="Signed form.pdf",
        contentType="application/pdf",
    )
    monkeypatch.setenv("AUTOTASK_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "autotask.mcp_server._get_manager", AsyncMock(return_value=EntityManager(client))
    )
    return client


@pytest.mark.parametrize(
    "parent_entity",
    [
        "Tickets",
        "Projects",
        "Tasks",
        "Companies",
        "Opportunities",
        "TimeEntries",
        "ConfigurationItems",
        "TicketNotes",
        "ExpenseItems",
    ],
)
async def test_downloads_attachment_from_parent_route(parent_entity, attachment_client, tmp_path):
    result = json.loads(await autotask_attachment_download(parent_entity, 56757, 30877))
    attachment_client.get.assert_awaited_once_with(f"{parent_entity}/56757/Attachments/30877")

    directory = tmp_path / "attachments" / f"{parent_entity}-56757"
    destination = directory / "30877-Signed form.pdf"
    assert result == {
        "path": str(destination),
        "bytes": len(_PDF),
        "contentType": "application/pdf",
        "title": "Signed form.pdf",
    }
    assert destination.read_bytes() == _PDF
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert list(directory.iterdir()) == [destination]


@pytest.mark.parametrize(
    ("title", "full_path", "filename"),
    [
        ("../../etc/passwd", None, "30877-passwd"),
        ("a/b/c.pdf", None, "30877-c.pdf"),
        ("Form", r"C:\folder\form@.pdf", "30877-form.pdf"),
        ("..", "/", "attachment-30877"),
        ("\u5951\u7d04\u66f8.pdf", None, "30877-.pdf"),
        ("x" * 300 + ".pdf", None, "30877-" + "x" * 196 + ".pdf"),
    ],
)
async def test_sanitizes_attachment_filename(
    title, full_path, filename, attachment_client, tmp_path
):
    attachment_client.get.return_value["items"][0].update(title=title, fullPath=full_path)
    result = json.loads(await autotask_attachment_download("Tickets", 56757, 30877))

    destination = Path(result["path"])
    assert destination == tmp_path / "attachments" / "Tickets-56757" / filename
    assert destination.read_bytes() == _PDF


async def test_same_title_on_one_ticket_keeps_both_files(attachment_client):
    first = json.loads(await autotask_attachment_download("Tickets", 56757, 30877))
    attachment_client.get.return_value["items"][0].update(
        id=30878, data=base64.b64encode(b"other").decode()
    )
    second = json.loads(await autotask_attachment_download("Tickets", 56757, 30878))

    assert Path(first["path"]).read_bytes() == _PDF
    assert Path(second["path"]).read_bytes() == b"other"


@pytest.mark.parametrize("item", [{}, {"data": None}, {"data": ""}, {"data": "!invalid!"}])
async def test_rejects_missing_or_invalid_attachment_data(item, attachment_client, tmp_path):
    attachment_client.get.return_value = _response(**item)
    result = json.loads(await autotask_attachment_download("Tickets", 56757, 30877))

    expected_error = "invalid base64 data" if item.get("data") else "missing or empty data"
    assert expected_error in result["error"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("items", [None, [], [{"id": 1, "data": "QQ=="}]])
async def test_reports_an_attachment_autotask_did_not_return(items, attachment_client, tmp_path):
    attachment_client.get.return_value = {"items": items}
    result = json.loads(await autotask_attachment_download("Tickets", 56757, 30877))

    assert result == {"error": "Not found: Tickets/56757/Attachments/30877"}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("parent_entity", "parent_id", "attachment_id"),
    [("Contacts", 1, 2), ("../Tickets", 1, 2), ("Tickets", 0, 2), ("Tickets", 1, -2)],
)
async def test_rejects_invalid_attachment_request(
    parent_entity, parent_id, attachment_id, attachment_client, tmp_path
):
    result = json.loads(await autotask_attachment_download(parent_entity, parent_id, attachment_id))

    assert "error" in result
    attachment_client.get.assert_not_awaited()
    assert not list(tmp_path.iterdir())
