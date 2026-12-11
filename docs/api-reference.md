# Autotask REST API Reference

Quick reference for Claude Code when working with the Autotask API.

## Authentication

- Header-based: `UserName`, `Secret`, `ApiIntegrationCode`, `Content-Type: application/json`
- Optional: `ImpersonationResourceId`
- Invalid creds return HTTP **500** (not 401) — the client detects auth-related 500s
- Zone discovery required before first call: `GET https://webservices.autotask.net/atservicesrest/v1.0/zoneInformation?user=<email>`
- Zone URL varies by tenant (e.g., `webservicesN.autotask.net`)

## Rate Limits

- Autotask allows **10,000 external requests per hour per database** across all integrations.
  Autotask adds 0.5 seconds of server-side latency from 50% usage and 1 second from 75%.
- The client reads `GET /v1.0/ThresholdInformation` on the zone URL at most once per minute of
  regular activity by default, under 1% of the hourly pool. Concurrent requests share the reading.
  If a refresh fails, the client logs the error and keeps the last good reading until that
  reading's hour has passed. Requests proceed when there is no reading to go by.
- At **80%** usage the client refuses to start batches and expansion requests, and stops query
  pagination after the first page. A batch that has started runs on past 80%. At **90%** it blocks all API requests except ThresholdInformation. Refusals raise
  `AutotaskBudgetError` before sending the request. The client also counts its own requests since
  the last reading when checking the budget.
- `autotask_usage()` returns `externalRequestThreshold`, `requestThresholdTimeframe` in minutes,
  `currentTimeframeRequestCount`, `percentage`, and `age_seconds` for the latest reading.
- Autotask allows **3 concurrent requests per endpoint per integration**. The client queues
  requests and refreshes ThresholdInformation on HTTP 429 to distinguish the concurrency limit
  from the hourly limit. A concurrency refusal can be retried after 1 second and then 2 seconds,
  subject to the local budget. An hourly-limit refusal is raised immediately.
- A query page contains at most **500 records**. Attachments have a 6–7 MB file limit and a
  10 MB limit per 5-minute window.

| Environment variable | Default | Controls |
|----------------------|---------|----------|
| `AUTOTASK_BUDGET_REFRESH_SECONDS` | 60 | Interval between regular ThresholdInformation requests |
| `AUTOTASK_BUDGET_BULK_PERCENT` | 80 | Usage percentage that blocks bulk operations |
| `AUTOTASK_BUDGET_STOP_PERCENT` | 90 | Usage percentage that blocks all budgeted requests |

## Query Syntax

POST to `/{Entity}/query` with JSON body:

```json
{
  "filter": [
    {"field": "status", "op": "eq", "value": 8},
    {"field": "id", "op": "gt", "value": 0}
  ]
}
```

### Operators

| Operator | Description |
|----------|-------------|
| eq | Equals |
| noteq | Not equals |
| gt | Greater than |
| gte | Greater than or equal |
| lt | Less than |
| lte | Less than or equal |
| beginsWith | String starts with |
| endsWith | String ends with |
| contains | String contains |
| exist | Field is not null |
| notExist | Field is null |
| in | Value in list |
| notIn | Value not in list |

### UDF Filters

Add `"udf": true` to filter on user-defined fields. **Only ONE UDF filter per query.**

### Pagination

API returns max 500 records. Paginate with `id > last_id`:

```json
{"field": "id", "op": "gt", "value": 12345}
```

The client's `query_all()` handles this automatically.

## CRUD Operations

| Method | Use | Safety |
|--------|-----|--------|
| GET `/{Entity}/{id}` | Read single | Safe |
| POST `/{Entity}` | Create | — |
| POST `/{Entity}/query` | Query/search | Safe |
| PATCH `/{Entity}` | Partial update | **Safe — only changes specified fields** |
| PUT `/{Entity}` | Full update | **DANGEROUS — nulls unspecified fields** |
| DELETE `/{Entity}/{id}` | Delete | — |

**ALWAYS use PATCH, never PUT.** PUT will null every field you don't include.

## Entity Metadata (Self-Describing API)

- `GET /{Entity}/entityInformation` — capabilities (canCreate, canDelete, canQuery, canUpdate)
- `GET /{Entity}/entityInformation/fields` — field types, required, read-only, picklists
- `GET /{Entity}/entityInformation/userDefinedFields` — UDF definitions

## Child Entities

Some entities require parent ID in the URL path:

| Child Entity | Parent | URL Pattern |
|-------------|--------|-------------|
| Tasks | Projects | `/Projects/{id}/Tasks` |
| ProjectNotes | Projects | `/Projects/{id}/ProjectNotes` |
| TaskNotes | Tasks | `/Tasks/{id}/TaskNotes` |
| TicketNotes | Tickets | `/Tickets/{id}/TicketNotes` |

## Gotchas

1. **Silent permission failures** — empty results instead of errors when missing permissions
2. **UDFs missing from response** when no values have been set on the entity
3. **No call batching** — each operation is a separate HTTP request
4. **Rich text not supported** via API
5. **Password expiry** can silently break API users
6. **Zone URL must be discovered** — cannot hardcode (though we cache it)

## Webhooks (Limited)

Only 5 entity types support webhooks:
- Companies, Contacts, ConfigurationItems, Tickets, TicketNotes
- 1,500 callouts per rolling hour per entity
- 1-5 minute latency
