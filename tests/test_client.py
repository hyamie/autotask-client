"""Tests for core HTTP client."""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pytest_httpx import HTTPXMock

import autotask.client as client_module
from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities.manager import EntityManager
from autotask.exceptions import (
    AutotaskAPIError,
    AutotaskAuthError,
    AutotaskRateLimitError,
    AutotaskWriteUncertainError,
)


@pytest.fixture(autouse=True)
def _no_zone_cache(tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent zone cache from interfering with tests."""
    monkeypatch.setattr(client_module, "_ZONE_CACHE_PATH", tmp_path / "zone.json")


@pytest.fixture
def config() -> AutotaskConfig:
    return AutotaskConfig(
        username="test@example.com",
        secret="test-secret",
        integration_code="TEST_CODE",
    )


@pytest.fixture
def config_with_url() -> AutotaskConfig:
    return AutotaskConfig(
        username="test@example.com",
        secret="test-secret",
        integration_code="TEST_CODE",
        api_url="https://webservices24.autotask.net",
    )


# --- Zone Discovery ---


async def test_zone_discovery(httpx_mock: HTTPXMock, config: AutotaskConfig) -> None:
    """Client discovers zone URL from Autotask API."""
    httpx_mock.add_response(
        url="https://webservices.autotask.net/atservicesrest/v1.0/zoneInformation?user=test%40example.com",
        json={"url": "https://webservices24.autotask.net/atservicesrest/v1.0/"},
    )

    async with AutotaskClient(config) as client:
        assert client.base_url == "https://webservices24.autotask.net/atservicesrest/v1.0"


async def test_zone_discovery_skipped_when_url_provided(
    config_with_url: AutotaskConfig,
) -> None:
    """Client skips zone discovery when api_url is already set."""
    async with AutotaskClient(config_with_url) as client:
        assert "webservices24" in client.base_url


# --- GET Request ---


async def test_get_request(httpx_mock: HTTPXMock, config_with_url: AutotaskConfig) -> None:
    """Client makes authenticated GET requests."""
    httpx_mock.add_response(
        url="https://webservices24.autotask.net/atservicesrest/v1.0/Tickets/entityInformation",
        json={"item": {"canCreate": True, "canQuery": True}},
    )

    async with AutotaskClient(config_with_url) as client:
        result = await client.get("Tickets/entityInformation")
        assert result["item"]["canCreate"] is True


async def test_get_sends_auth_headers(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """Client sends auth headers on every request."""
    httpx_mock.add_response(json={"item": {}})

    async with AutotaskClient(config_with_url) as client:
        await client.get("Tickets/entityInformation")

    request = httpx_mock.get_request()
    assert request is not None
    assert request.headers["UserName"] == "test@example.com"
    assert request.headers["Secret"] == "test-secret"
    assert request.headers["ApiIntegrationCode"] == "TEST_CODE"


# --- POST Request ---


async def test_post_request(httpx_mock: HTTPXMock, config_with_url: AutotaskConfig) -> None:
    """Client makes authenticated POST requests with JSON body."""
    httpx_mock.add_response(
        url="https://webservices24.autotask.net/atservicesrest/v1.0/Tickets/query",
        json={"items": [{"id": 1, "title": "Test Ticket"}]},
    )

    async with AutotaskClient(config_with_url) as client:
        result = await client.post(
            "Tickets/query",
            json={"filter": [{"field": "status", "op": "eq", "value": 1}]},
        )
        assert result["items"][0]["title"] == "Test Ticket"


# --- Error Handling ---


@pytest.mark.parametrize("method, path", [("post", "Tickets"), ("patch", "Tickets")])
async def test_write_read_timeout_is_uncertain_and_does_not_retry(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig, method: str, path: str
) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("Autotask did not respond"), method=method.upper())

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(AutotaskWriteUncertainError, match="write may have landed") as exc_info:
            await getattr(client, method)(path, json={"title": "T"})

    assert "Read the record before retrying" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, httpx.ReadTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "method, error",
    [
        ("POST", httpx.RemoteProtocolError),
        ("PATCH", httpx.ReadError),
        ("PUT", httpx.WriteError),
        ("DELETE", httpx.WriteTimeout),
    ],
)
async def test_write_transport_error_is_uncertain(
    httpx_mock: HTTPXMock,
    config_with_url: AutotaskConfig,
    method: str,
    error: type[httpx.TransportError],
) -> None:
    httpx_mock.add_exception(error("Connection dropped"), method=method)

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(AutotaskWriteUncertainError, match="write may have landed"):
            await client._request(method, "Tickets")

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("status_code", [502, 504])
@pytest.mark.parametrize(
    "path, error",
    [("Tickets", AutotaskWriteUncertainError), ("Tickets/query", AutotaskAPIError)],
)
async def test_gateway_error_is_uncertain_for_writes_only(
    httpx_mock: HTTPXMock,
    config_with_url: AutotaskConfig,
    status_code: int,
    path: str,
    error: type[Exception],
) -> None:
    httpx_mock.add_response(status_code=status_code, text="Bad gateway")

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(error) as exc_info:
            await client.post(path, json={})

    assert type(exc_info.value) is error
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_pre_send_timeout_is_a_transport_error(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig, error: type[httpx.TransportError]
) -> None:
    httpx_mock.add_exception(error("No connection"), method="POST")

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(error):
            await client.post("Tickets", json={"title": "Travel"})


@pytest.mark.parametrize(
    "path, error",
    [
        ("Tickets", AutotaskWriteUncertainError),
        ("Tickets/query", json.JSONDecodeError),
        ("Tickets/query/count", json.JSONDecodeError),
    ],
)
async def test_success_with_non_json_body_is_uncertain_for_writes(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig, path: str, error: type[Exception]
) -> None:
    httpx_mock.add_response(status_code=200, text="<html>unexpected response</html>", method="POST")

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(error):
            await client.post(path, json={})


@pytest.mark.parametrize(
    "method, path, error",
    [
        ("get", "Tickets/5", httpx.ReadTimeout),
        ("post", "Tickets/query", httpx.ReadTimeout),
        ("post", "Tickets/query/count", httpx.ReadTimeout),
        ("post", "Tickets", httpx.ConnectError),
    ],
)
async def test_request_retries_transient_errors(
    httpx_mock: HTTPXMock,
    config_with_url: AutotaskConfig,
    method: str,
    path: str,
    error: type[httpx.RequestError],
) -> None:
    httpx_mock.add_exception(error("temporary failure"), method=method.upper())
    httpx_mock.add_response(method=method.upper(), json={"id": 5})

    with patch.object(AutotaskClient._request.retry, "sleep", new_callable=AsyncMock) as sleep:
        async with AutotaskClient(config_with_url) as client:
            assert await getattr(client, method)(path) == {"id": 5}

    sleep.assert_awaited_once()
    assert len(httpx_mock.get_requests()) == 2


async def test_auth_error_on_500_with_auth_message(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """HTTP 500 with auth-related message raises AutotaskAuthError.

    Autotask returns 500 for invalid credentials, not 401.
    """
    httpx_mock.add_response(
        status_code=500,
        json={"errors": ["Invalid credentials"]},
    )

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(AutotaskAuthError):
            await client.get("Tickets")


async def test_generic_api_error(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """Non-auth errors raise AutotaskAPIError."""
    httpx_mock.add_response(
        status_code=400,
        json={"errors": ["Invalid filter"]},
    )

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(AutotaskAPIError) as exc_info:
            await client.get("Tickets")
        assert exc_info.value.status_code == 400


@pytest.fixture(autouse=True)
def stub_threshold_information(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read_threshold_information(_client: AutotaskClient) -> dict[str, int]:
        return {
            "externalRequestThreshold": 10000,
            "requestThresholdTimeframe": 60,
            "currentTimeframeRequestCount": 2,
        }

    monkeypatch.setattr(AutotaskClient, "_read_threshold_information", read_threshold_information)


async def test_rate_limit_error_carries_autotasks_own_reason(
    httpx_mock: HTTPXMock,
    config_with_url: AutotaskConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 names both limits and passes on Autotask's text when the count is unavailable."""
    async def unavailable_reading(_client: AutotaskClient) -> object:
        raise httpx.ConnectError("ThresholdInformation is unavailable")

    monkeypatch.setattr(AutotaskClient, "_read_threshold_information", unavailable_reading)
    httpx_mock.add_response(status_code=429, text="Thread threshold of 3 exceeded")

    async with AutotaskClient(config_with_url) as client:
        with pytest.raises(AutotaskRateLimitError) as exc_info:
            await client.get("Tickets")
    message = str(exc_info.value)
    assert "Thread threshold of 3 exceeded" in message
    assert "3 at a time" in message and "10k/hour" in message


# --- Pagination ---


async def test_query_all_single_page(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """query_all returns items when results fit in one page."""
    httpx_mock.add_response(json={"items": [{"id": 1}, {"id": 2}]})

    async with AutotaskClient(config_with_url) as client:
        items = await client.query_all(
            "Tickets", filters=[{"field": "status", "op": "eq", "value": 1}]
        )
        assert len(items) == 2


async def test_query_all_paginates(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """query_all auto-paginates when 500 records returned (max page size)."""
    page1 = [{"id": i} for i in range(1, 501)]
    page2 = [{"id": i} for i in range(501, 551)]

    httpx_mock.add_response(json={"items": page1})
    httpx_mock.add_response(json={"items": page2})

    async with AutotaskClient(config_with_url) as client:
        items = await client.query_all(
            "Tickets", filters=[{"field": "status", "op": "eq", "value": 1}]
        )
        assert len(items) == 550


async def test_query_all_empty(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """query_all returns empty list when no results."""
    httpx_mock.add_response(json={"items": []})

    async with AutotaskClient(config_with_url) as client:
        items = await client.query_all("Tickets", filters=[])
        assert items == []


async def test_include_fields_always_asks_for_id(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    """Pagination reads the last row's id, so a field list without id still gets it."""
    httpx_mock.add_response(json={"items": [{"id": 1, "status": 8}]})

    async with AutotaskClient(config_with_url) as client:
        rows = await client.query_all("Tickets", [], include_fields=["status"])
    assert rows == [{"id": 1, "status": 8}]
    sent = json.loads(httpx_mock.get_requests()[0].content)
    assert sent["IncludeFields"] == ["id", "status"]


async def test_mcp_child_query_posts_parent_filter_to_flat_endpoint(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    from autotask.mcp_server import autotask_query

    async with AutotaskClient(config_with_url) as client:
        httpx_mock.add_response(
            method="GET",
            url=f"{client.base_url}/TicketNotes/entityInformation/fields",
            json={"fields": [{"name": "ticketID", "isQueryable": True}]},
        )
        httpx_mock.add_response(
            method="POST",
            url=f"{client.base_url}/TicketNotes/query",
            match_json={"filter": [{"field": "ticketID", "op": "eq", "value": 56757}]},
            json={"items": []},
        )
        with patch("autotask.mcp_server._get_manager", return_value=EntityManager(client)):
            assert json.loads(await autotask_query("TicketNotes", {}, parent_id=56757)) == []


# --- PATCH Serialization ---


async def test_raw_update_sends_explicit_null(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    async with AutotaskClient(config_with_url) as client:
        httpx_mock.add_response(
            method="GET",
            url=f"{client.base_url}/Tickets/entityInformation/fields",
            json={"fields": [{"name": "contactID"}]},
        )
        httpx_mock.add_response(
            method="GET",
            url=f"{client.base_url}/Tickets/entityInformation",
            json={"info": {"canUpdate": True}},
        )
        httpx_mock.add_response(
            method="PATCH", url=f"{client.base_url}/Tickets", json={"itemId": 5}
        )
        httpx_mock.add_response(
            method="POST",
            url=f"{client.base_url}/Tickets/query",
            json={"items": [{"id": 5, "contactID": None}]},
        )

        result = await EntityManager(client).update_raw("Tickets", 5, {"CONTACTID": None})

    assert result == {"id": 5, "contactID": None}
    request = httpx_mock.get_request(method="PATCH")
    assert request is not None
    assert json.loads(request.content) == {"id": 5, "contactID": None}


async def test_modeled_mcp_update_sends_explicit_null(
    httpx_mock: HTTPXMock, config_with_url: AutotaskConfig
) -> None:
    from autotask.mcp_server import autotask_update

    async with AutotaskClient(config_with_url) as client:
        httpx_mock.add_response(
            method="GET",
            url=f"{client.base_url}/Tickets/entityInformation/fields",
            json={"fields": [{"name": "contactID"}]},
        )
        httpx_mock.add_response(
            method="PATCH", url=f"{client.base_url}/Tickets", json={"itemId": 5}
        )
        httpx_mock.add_response(
            method="POST",
            url=f"{client.base_url}/Tickets/query",
            match_json={"filter": [{"field": "id", "op": "eq", "value": 5}]},
            json={"items": [{"id": 5, "contactID": None}]},
        )
        with patch("autotask.mcp_server._get_manager", return_value=EntityManager(client)):
            result = await autotask_update("Tickets", 5, {"CONTACTID": None})

    assert json.loads(result) == {"id": 5, "contactID": None}
    request = httpx_mock.get_request(method="PATCH")
    assert request is not None
    assert json.loads(request.content) == {"id": 5, "contactID": None}
