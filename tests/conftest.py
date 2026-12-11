"""Shared test fixtures for autotask client tests."""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def field_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "fields"
    monkeypatch.setenv("AUTOTASK_CACHE_DIR", str(directory))
    return directory


@pytest.fixture
def autotask_creds() -> dict[str, str]:
    """Fake credentials for testing. Never hits real API."""
    return {
        "username": "test@example.com",
        "secret": "fake-secret-for-testing",
        "integration_code": "FAKE_CODE",
        "api_url": "https://webservices24.autotask.net",
    }
