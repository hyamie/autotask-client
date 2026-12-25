# autotask-client

Python client library for the Autotask REST API.

## Quick Reference

- **Package:** `src/autotask/`
- **Tests:** `tests/`
- **Install (dev):** `pip install -e ".[dev]"`
- **Run tests:** CI runs `pytest` on the pull request; on RipOrDie run only the one test file you are editing
- **Lint:** `ruff check src/ tests/`
- **Type check:** `mypy src/`

## Architecture

- `client.py` — Core HTTP client (auth, zone discovery, rate limiting, pagination)
- `models/` — Pydantic entity models (hand-crafted daily-drivers + generic)
- `entity_paths.py` + `entity_paths.json` — every write route from Autotask's public REST spec (regenerate with `scripts/gen_entity_paths.py`); all writes take their URL from it
- `entities/` — Entity-specific logic (queries, convenience methods)
- `cli.py` — Click CLI (thin wrapper over library)
- `config.py` — Configuration management (env vars, 1Password)
- `exceptions.py` — Custom exception hierarchy

## API Gotchas (encode in code, not comments)

- Zone URL must be discovered first — GET /v1.0/zoneInformation?user=<email>
- Auth is header-based: UserName, Secret, ApiIntegrationCode
- Invalid creds return HTTP 500, not 401
- PATCH is safe (partial), PUT nulls unspecified fields — ALWAYS use PATCH
- Max 500 records per query, paginate with id > last_id
- 10k req/hour shared across ALL integrations
- Autotask adds latency itself (50% = 0.5s, 75% = 1s); usage comes from GET ThresholdInformation, never response headers
- Silent permission failures return empty results, not errors
- UDFs missing from response when no values set
- Parent-child entities require parent ID in URL path
- 3 concurrent threads per endpoint max

## Test Strategy

- Unit tests mock httpx responses (never hit real API in CI)
- Integration tests (manual) use real creds from 1Password
- **Where tests run:** on the CI tower, never on RipOrDie, which stops them. For the whole suite, push the branch, open a pull request and read its run (`/verify ci`). On RipOrDie run only the one test file you are editing. The test commands in this file are what the tower runs.
- Use pytest-httpx for response mocking

## Credentials

1Password ClaudeAgents vault, or env vars:
AUTOTASK_API_URL, AUTOTASK_USERNAME, AUTOTASK_SECRET, AUTOTASK_INTEGRATION_CODE, AUTOTASK_RESOURCE_ID
