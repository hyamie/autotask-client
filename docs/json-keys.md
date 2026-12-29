# JSON keys at the Autotask boundary

The five decoders below keep the last value for an exact duplicate key in an object, including nested objects. Keys with different capitalization stay distinct at decode time. This describes today's behavior. Once a decoder has produced a dictionary, the original duplicate entries are gone.

## Owners and proposed policy

| Input | Owner of the raw JSON | Proposed handling of exact duplicates |
| --- | --- | --- |
| CLI `--fields` for create and update | [`cli._parse_json_fields`](../src/autotask/cli.py) | Reject the input with a parameter error before either write. Continue to require an object. |
| MCP query filters supplied as a string | [`mcp_server._parse_filters`](../src/autotask/mcp_server.py) | Report an invalid filter before building a query. |
| Zone discovery response | [`AutotaskClient._discover_zone`](../src/autotask/client.py) | Reject ambiguous discovery data before selecting or caching a URL. Keep the existing HTTPS and host checks. |
| Local zone cache for the current user | [`AutotaskClient._load_zone_cache`](../src/autotask/client.py) | Treat a duplicate as a cache miss and rediscover the zone. |
| API response body | [`AutotaskClient._request`](../src/autotask/client.py) | Surface a decode error on a read. On a successful write with an ambiguous body, use the existing `AutotaskWriteUncertainError` path. Read the record before considering a retry. |

MCP object filters and create or update arguments arrive as dictionaries. Only the transport decoder can check those for original duplicates. The separate threshold response reader, field metadata cache and packaged entity path table are outside these five sites.

## Proposed offline regression tests

Use raw JSON strings or response bytes. A dictionary fixture cannot represent a repeated key.

1. Exercise both CLI writes and the MCP string filter with repeated names at the top level and inside an object. Assert a clear error and zero outbound calls.
2. Give the zone cache a repeated `username` or `url` and assert fresh discovery. Give discovery a repeated `url` and assert no URL is selected or persisted.
3. Return a repeated field in a synthetic API read and in a successful write response. Check the respective error types and that the write runs exactly once.
4. For each decoder, confirm `{"customField":1,"CustomField":2}` retains both spellings. Keep case-sensitive lookups for required fields. Verify both extra fields survive the [model](../src/autotask/models/base.py) round trip alongside [`TestExtraFields`](../tests/test_models.py). Do not lowercase names or reject unknown fields.
