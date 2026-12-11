"""Exercise the ThresholdInformation budget through the client and MCP tools."""

import asyncio
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, call

import httpx
import pytest
from pytest_httpx import HTTPXMock

from autotask import mcp_server
from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities.manager import EntityManager
from autotask.exceptions import (
    AutotaskAPIError,
    AutotaskBudgetError,
    AutotaskRateLimitError,
    AutotaskReadBackError,
    AutotaskWriteUncertainError,
)
from autotask.models import Ticket

ZONE_URL = "https://webservices24.autotask.net"
BASE_URL = f"{ZONE_URL}/atservicesrest/v1.0"
THRESHOLD_URL = f"{BASE_URL}/ThresholdInformation"
TICKETS_URL = f"{BASE_URL}/Tickets"


def threshold_payload(count: int) -> dict[str, int]:
    return {
        "externalRequestThreshold": 10000,
        "requestThresholdTimeframe": 60,
        "currentTimeframeRequestCount": count,
    }


@pytest.fixture
async def client() -> AsyncIterator[AutotaskClient]:
    config = AutotaskConfig(
        username="test@example.com",
        secret="test-secret",
        integration_code="TEST_CODE",
        api_url=ZONE_URL,
    )
    async with AutotaskClient(config) as connected:
        yield connected


async def test_busy_client_reads_usage_once(
    client: AutotaskClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=THRESHOLD_URL, method="GET", json=threshold_payload(2))
    httpx_mock.add_response(url=TICKETS_URL, json={"item": {}}, is_reusable=True)

    for _ in range(100):
        await client.get("Tickets")

    assert len(httpx_mock.get_requests(url=TICKETS_URL)) == 100
    assert len(httpx_mock.get_requests(url=THRESHOLD_URL)) == 1


@pytest.mark.parametrize("refresh_fails", [False, True])
async def test_concurrent_requests_share_stale_refresh(
    client: AutotaskClient,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refresh_fails: bool,
) -> None:
    now = 100.0
    monkeypatch.setattr("autotask.rate_limiter.monotonic", lambda: now)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(9200))
    assert (await client.usage())["percentage"] == 92

    now += 61
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def refresh(_request: httpx.Request) -> httpx.Response:
        refresh_started.set()
        await release_refresh.wait()
        if refresh_fails:
            return httpx.Response(503)
        return httpx.Response(200, json=threshold_payload(2))

    httpx_mock.add_callback(refresh, url=THRESHOLD_URL)
    if not refresh_fails:
        httpx_mock.add_response(url=TICKETS_URL, json={"item": {}}, is_reusable=True)

    tasks = [asyncio.create_task(client.get("Tickets")) for _ in range(20)]
    await asyncio.wait_for(refresh_started.wait(), timeout=1)
    release_refresh.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    if refresh_fails:
        assert all(isinstance(result, AutotaskBudgetError) for result in results)
        usage = await client.usage()
        assert usage["currentTimeframeRequestCount"] == 9200
        assert usage["age_seconds"] == 61
        assert caplog.text.count("ThresholdInformation refresh failed") == 1
    else:
        assert results == [{"item": {}}] * 20
        assert (await client.usage())["currentTimeframeRequestCount"] == 2
    assert len(httpx_mock.get_requests(url=THRESHOLD_URL)) == 2


async def test_cancelled_refresh_is_retried_by_the_next_request(
    client: AutotaskClient, httpx_mock: HTTPXMock
) -> None:
    started = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    httpx_mock.add_callback(hang, url=THRESHOLD_URL)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(9500))
    first = asyncio.create_task(client.get("Tickets"))
    await asyncio.wait_for(started.wait(), timeout=1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    with pytest.raises(AutotaskBudgetError, match="9500/10000"):
        await client.admit_bulk()


async def test_create_with_a_refused_read_back_names_the_new_record(
    client: AutotaskClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(8998))
    httpx_mock.add_response(
        url=f"{TICKETS_URL}/entityInformation/fields",
        json={"fields": [{"name": "title", "dataType": "string", "isReadOnly": False}]},
    )
    httpx_mock.add_response(url=TICKETS_URL, method="POST", json={"itemId": 71})

    with pytest.raises(AutotaskReadBackError, match="Tickets 71 was created.*9000/10000") as info:
        await EntityManager(client).create(Ticket(title="New"))
    assert info.value.entity_id == 71


async def test_missing_usage_logs_and_allows_requests(
    client: AutotaskClient, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    httpx_mock.add_response(url=THRESHOLD_URL, status_code=503)
    httpx_mock.add_response(url=TICKETS_URL, json={"item": {}})

    assert await client.get("Tickets") == {"item": {}}
    with pytest.raises(AutotaskAPIError, match="No Autotask ThresholdInformation reading"):
        await client.usage()
    assert caplog.text.count("ThresholdInformation refresh failed") == 1


async def test_old_high_reading_stops_blocking_once_its_hour_has_passed(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr("autotask.rate_limiter.monotonic", lambda: now)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(9200))
    httpx_mock.add_response(url=THRESHOLD_URL, status_code=503, is_reusable=True)
    with pytest.raises(AutotaskBudgetError):
        await client.get("Tickets")

    now += 3599
    with pytest.raises(AutotaskBudgetError):
        await client.get("Tickets")

    now += 1
    httpx_mock.add_response(url=TICKETS_URL, json={"item": {}})
    assert await client.get("Tickets") == {"item": {}}


async def test_started_batch_runs_past_the_bulk_limit(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "_get_manager", AsyncMock(return_value=EntityManager(client)))
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(7999))
    httpx_mock.add_response(
        url=f"{TICKETS_URL}/entityInformation/fields",
        json={"fields": [{"name": "title", "dataType": "string", "isReadOnly": False}]},
    )
    httpx_mock.add_response(url=TICKETS_URL, method="PATCH", json={"itemId": 1}, is_reusable=True)
    httpx_mock.add_response(
        url=f"{TICKETS_URL}/query",
        method="POST",
        json={"items": [{"id": 1, "title": "Updated"}]},
        is_reusable=True,
    )

    update = {"op": "update", "entity": "Tickets", "id": 1, "fields": {"title": "Updated"}}
    result = json.loads(await mcp_server.autotask_batch([update, update]))
    assert result["succeeded"] == 2
    assert all(saved["now"] == {"title": "Updated"} for saved in result["results"])
    refused = json.loads(await mcp_server.autotask_batch([update]))
    assert "Bulk requests are paused" in refused["error"]


async def test_bulk_tools_pause_and_single_query_runs(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "_get_manager", AsyncMock(return_value=EntityManager(client)))
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(8500))

    update = {"id": 1, "fields": {"title": "Updated"}}
    batch = await mcp_server.autotask_batch([{"op": "update", "entity": "Tickets", **update}])
    many = await mcp_server.autotask_update_many("Tickets", [update])
    expanded = await mcp_server.autotask_get("Tickets", 1, expand=["companyID"])
    for result in (batch, many, expanded):
        assert "8500/10000 (85%)" in json.loads(result)["error"]
    assert len(httpx_mock.get_requests()) == 1

    httpx_mock.add_response(
        url=f"{TICKETS_URL}/entityInformation/fields",
        json={"fields": [{"name": "id", "dataType": "integer", "isQueryable": True}]},
    )
    httpx_mock.add_response(url=f"{TICKETS_URL}/query", method="POST", json={"items": [{"id": 1}]})
    result = await mcp_server.autotask_query("Tickets", include_fields=["id"], labels=False)
    assert json.loads(result) == [{"id": 1}]


async def test_usage_tool_and_write_refusal_at_hard_limit(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "_get_manager", AsyncMock(return_value=EntityManager(client)))
    payload = threshold_payload(9200)
    payload["currentTimeFrameRequestCount"] = payload.pop("currentTimeframeRequestCount")
    httpx_mock.add_response(url=THRESHOLD_URL, json=payload)

    result = await mcp_server.autotask_query("Tickets")
    assert "9200/10000 (92%)" in json.loads(result)["error"]
    with pytest.raises(AutotaskBudgetError, match=r"9200/10000 \(92%\)"):
        await client.patch("Tickets", json={"id": 1, "title": "Updated"})
    usage = json.loads(await mcp_server.autotask_usage())
    assert usage.pop("age_seconds") >= 0
    assert usage == {**threshold_payload(9200), "percentage": 92}
    assert len(httpx_mock.get_requests()) == 1


async def test_batch_read_back_budget_refusal_preserves_confirmed_write(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr("autotask.rate_limiter.monotonic", lambda: now)
    monkeypatch.setattr(mcp_server, "_get_manager", AsyncMock(return_value=EntityManager(client)))
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(2))
    httpx_mock.add_response(
        url=f"{TICKETS_URL}/entityInformation/fields",
        json={"fields": [{"name": "title", "dataType": "string", "isReadOnly": False}]},
    )

    def finish_write(_request: httpx.Request) -> httpx.Response:
        nonlocal now
        now += 61
        return httpx.Response(200, json={"itemId": 1})

    httpx_mock.add_callback(finish_write, url=TICKETS_URL, method="PATCH")
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(9200))

    result = json.loads(
        await mcp_server.autotask_batch(
            [{"op": "update", "entity": "Tickets", "id": 1, "fields": {"title": "Updated"}}]
        )
    )
    assert result["succeeded"] == 1
    saved = result["results"][0]
    assert saved["ok"] and saved["id"] == 1
    assert "9200/10000 (92%)" in saved["read_back_error"]


async def test_pagination_checks_bulk_budget_before_second_page(
    client: AutotaskClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(8000))
    query_url = f"{TICKETS_URL}/query"
    first_page = [{"id": record_id} for record_id in range(1, 501)]
    httpx_mock.add_response(url=query_url, json={"items": first_page}, is_reusable=True)

    assert await client.query_all("Tickets", [], max_records=500) == first_page
    with pytest.raises(AutotaskBudgetError, match="Bulk requests"):
        await client.query_all("Tickets", [])
    assert len(httpx_mock.get_requests(url=query_url)) == 2


async def test_client_counts_requests_between_readings(
    client: AutotaskClient, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(8999))
    httpx_mock.add_response(url=TICKETS_URL, json={"item": {}})

    await client.get("Tickets")
    with pytest.raises(AutotaskBudgetError, match="9000/10000"):
        await client.get("Tickets")


@pytest.mark.parametrize("method", ["GET", "PATCH"])
async def test_thread_limit_retries_read_or_write(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("autotask.client.asyncio.sleep", sleep)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(2), is_reusable=True)
    httpx_mock.add_response(url=TICKETS_URL, method=method, status_code=429)
    httpx_mock.add_response(url=TICKETS_URL, method=method, json={"item": {}})

    if method == "GET":
        result = await client.get("Tickets")
    else:
        result = await client.patch("Tickets", json={"id": 1, "title": "Updated"})
    assert result == {"item": {}}
    assert [str(request.url) for request in httpx_mock.get_requests()] == [
        THRESHOLD_URL, TICKETS_URL, THRESHOLD_URL, TICKETS_URL,
    ]
    sleep.assert_awaited_once_with(1)


async def test_hourly_limit_does_not_retry(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("autotask.client.asyncio.sleep", sleep)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(2))
    httpx_mock.add_response(url=TICKETS_URL, status_code=429)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(10000))

    with pytest.raises(AutotaskRateLimitError, match="hourly account limit"):
        await client.get("Tickets")
    assert len(httpx_mock.get_requests(url=TICKETS_URL)) == 1
    sleep.assert_not_awaited()


async def test_thread_limit_retries_stop_after_three_attempts(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("autotask.client.asyncio.sleep", sleep)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(2), is_reusable=True)
    httpx_mock.add_response(url=TICKETS_URL, status_code=429, is_reusable=True)

    with pytest.raises(AutotaskRateLimitError, match="3 at a time"):
        await client.get("Tickets")
    assert len(httpx_mock.get_requests(url=TICKETS_URL)) == 3
    assert sleep.await_args_list == [call(1), call(2)]


async def test_timeout_after_thread_limit_is_still_uncertain(
    client: AutotaskClient, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("autotask.client.asyncio.sleep", sleep)
    httpx_mock.add_response(url=THRESHOLD_URL, json=threshold_payload(2), is_reusable=True)
    httpx_mock.add_response(url=TICKETS_URL, method="PATCH", status_code=429)
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=TICKETS_URL, method="PATCH")

    with pytest.raises(AutotaskWriteUncertainError):
        await client.patch("Tickets", json={"id": 1, "title": "Updated"})
    assert len(httpx_mock.get_requests(url=TICKETS_URL)) == 2
    sleep.assert_awaited_once_with(1)
