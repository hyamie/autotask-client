"""MCP server for Autotask REST API.

Exposes the autotask-client library as MCP tools for LLM consumption.
Uses FastMCP with stdio transport (default).

Install: pip install autotask-client[mcp]
Run: autotask-mcp
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastmcp import FastMCP

from autotask.attachments import attachment_route, download_attachment
from autotask.batch import (
    BatchValidationError,
    check_written_fields,
    failure_text,
    parse_operations,
    parse_updates,
    positive_id,
    run_batch,
    valid_entity_name,
)
from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities.manager import EntityManager
from autotask.exceptions import AutotaskError, AutotaskWriteUncertainError
from autotask.models.base import AutotaskModel, get_model_class
from autotask.query import Q

_SERVER_INSTRUCTIONS = """\
Autotask PSA REST API tools. Important behavioral notes:

- Entity names are PascalCase plural (Tickets, Companies, Resources, Projects, TimeEntries).
- Child reads take parent_id (e.g., the ticket ID for TicketNotes) and are routed for you.
  Supply parent_entity when the parent is ambiguous or the child has no published write route.
- Use autotask_attachment_download to read attachment contents into a local file.
- Filters use field=value with optional __op suffix: status=8, id__gt=100, title__contains=server.
- Supported operators: eq, noteq, gt, gte, lt, lte, beginsWith, endsWith, contains, in, notIn.
- Filter, projection, and write field names are case-insensitive. Unknown names are refused
  with suggestions. Filters must use queryable fields. Use autotask_field_info to inspect fields.
- Updates use PATCH (partial) — only specified fields change; unspecified fields are untouched.
- When the owner has approved a set of changes, send them in one autotask_batch call.
- Max 500 records per query page; pagination is automatic.
- Rows are large (tickets carry full descriptions). Pass include_fields to autotask_query and
  autotask_get with just the fields you need; the result stays small enough to read whole.
- The hourly budget is shared across all integrations on the account. Use autotask_usage
  to see the latest ThresholdInformation reading. By default, batches, expansion, and
  additional query pages pause at 80% usage. Other requests pause at 90%.
- Autotask allows 3 concurrent requests per endpoint. This server queues requests and
  retries refusals from the concurrency limit.
- Reads include picklist labels by default. Use expand to include names for reference fields.
- Invalid credentials return HTTP 500, not 401.
- Empty results from queries may indicate permission issues, not missing data.
"""

_MAX_QUERY_LIMIT = 500

mcp = FastMCP(
    name="autotask",
    instructions=_SERVER_INSTRUCTIONS,
    version="0.5.0",
)


def _error(msg: str) -> str:
    return json.dumps({"error": msg})


def _validate_entity(entity: str) -> str | None:
    """Validate entity name. Returns error JSON string if invalid, None if OK."""
    if not valid_entity_name(entity):
        return _error("Invalid entity name. Use PascalCase (e.g., Tickets, Companies).")
    return None


_shared: EntityManager | None = None
_shared_lock = asyncio.Lock()


async def _get_manager() -> EntityManager:
    """The one client this process uses, connected on first use.

    One client means one zone lookup, one connection pool and one concurrency cap: AutotaskClient
    keeps at most 3 requests in flight, and Autotask answers a 4th concurrent request on an
    endpoint with HTTP 429. A client per tool call let parallel calls from one agent turn past
    that cap (six parallel Tickets queries, three refused), and repeated zone discovery on every
    call.
    """
    global _shared
    async with _shared_lock:
        if _shared is None:
            try:
                config = AutotaskConfig.from_env()
            except ValueError:
                raise AutotaskError("Server misconfigured: missing required credentials")
            client = AutotaskClient(config)
            await client.connect()
            _shared = EntityManager(client)
    return _shared


def _resolve_entity(entity: str) -> type[AutotaskModel] | str:
    model = get_model_class(entity)
    return model if model else entity


def _parse_filters(filters: dict[str, Any] | str) -> list[Q]:
    if not filters:
        return []
    parsed: dict[str, Any] = json.loads(filters) if isinstance(filters, str) else filters
    return [Q(**{k: v}) for k, v in parsed.items()]


def _serialize(data: Any) -> Any:
    if isinstance(data, AutotaskModel):
        return data.model_dump(mode="json", exclude_none=True)
    if isinstance(data, list):
        return [_serialize(item) for item in data]
    if isinstance(data, dict):
        return data
    return data


@mcp.tool
async def autotask_query(
    entity: str,
    filters: dict[str, Any] | str = {},
    limit: int = 50,
    parent_id: int | None = None,
    include_fields: list[str] | None = None,
    parent_entity: str | None = None,
    labels: bool = True,
    expand: list[str] | None = None,
) -> str:
    """Query any Autotask entity with filters.

    Args:
        entity: Entity type name (e.g., Tickets, Companies, Resources, Projects).
        filters: Filter dict with field=value pairs. Use __op suffix for operators
                 (e.g., {"status": 8, "id__gt": 100, "title__contains": "server"}).
        limit: Maximum records to return (default 50, max 500).
        parent_id: Parent entity ID for child entities (e.g., ticket ID for TicketNotes).
        include_fields: Return only these fields, e.g. ["id", "ticketNumber", "status",
                 "queueID"]. Whole rows are large (a ticket carries its full description);
                 naming the fields you need keeps the result small enough to read whole.
        parent_entity: Parent entity name when the parent is ambiguous or there is no write route.
        labels: Add <field>_label for returned picklist values. Uses the field catalog
                already loaded for the query, with no extra requests.
        expand: Add <field>_name for returned references, e.g. ["assignedResourceID"].
                Include these fields in include_fields if projecting. Adds one query per
                referenced entity per 500 distinct uncached IDs. Names are cached for an hour.
                Other reference types may need a field catalog read to find their name field.
    """
    if err := _validate_entity(entity):
        return err
    limit = min(max(limit, 1), _MAX_QUERY_LIMIT)
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        q_filters = _parse_filters(filters)
        if expand:
            await em._client.admit_bulk()
        results = await em.query(
            target,
            *q_filters,
            parent_id=parent_id,
            max_records=limit,
            fields=include_fields,
            parent_entity=parent_entity,
            labels=labels,
            expand=expand,
        )
        return json.dumps(_serialize(results), default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_get(
    entity: str,
    id: int,
    parent_id: int | None = None,
    include_fields: list[str] | None = None,
    parent_entity: str | None = None,
    labels: bool = True,
    expand: list[str] | None = None,
) -> str:
    """Get a single Autotask entity by ID.

    Args:
        entity: Entity type name (e.g., Tickets, Companies).
        id: The entity ID.
        parent_id: Parent entity ID for child entities.
        include_fields: Return only these fields, e.g. ["id", "endDate", "status"].
        parent_entity: Parent entity name when the parent is ambiguous or there is no write route.
        labels: Add <field>_label for returned picklist values using the field catalog.
                Labels require no lookup requests. A cold catalog requires a metadata request.
        expand: Add <field>_name for returned references, e.g. ["companyID"].
                Include these fields in include_fields if projecting. Adds one query per
                referenced entity per 500 distinct uncached IDs. Names are cached for an hour.
                Other reference types may need a field catalog read to find their name field.
    """
    if err := _validate_entity(entity):
        return err
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        if expand:
            await em._client.admit_bulk()
        result = await em.get(
            target,
            id,
            parent_id=parent_id,
            fields=include_fields,
            parent_entity=parent_entity,
            labels=labels,
            expand=expand,
        )
        return json.dumps(_serialize(result), default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_usage() -> str:
    """Read the shared hourly threshold, timeframe, request count, percentage, and age.

    At the default refresh interval, regular traffic costs at most one ThresholdInformation
    request per minute of activity, under 1% of the hourly pool. A 429 can prompt another reading.
    """
    try:
        em = await _get_manager()
        return json.dumps(await em._client.usage())
    except Exception as e:
        return _error(failure_text(e))


@mcp.tool
async def autotask_attachment_download(
    parent_entity: str, parent_id: int, attachment_id: int
) -> str:
    """Download an attachment to the server's local cache. Costs one GET per call.

    Returns the local file path, byte count, content type, and title.

    Args:
        parent_entity: Parent entity name (e.g., Tickets, Projects).
        parent_id: ID of the record the attachment belongs to.
        attachment_id: ID of the attachment to download.
    """
    if not positive_id(parent_id) or not positive_id(attachment_id):
        return _error("parent_id and attachment_id must be positive integers")
    try:
        route = attachment_route(parent_entity)
        em = await _get_manager()
        result = await download_attachment(em._client, route, parent_id, attachment_id)
        return json.dumps(result)
    except OSError:
        return _error("Could not save the attachment to the local cache")
    except Exception as e:
        return _error(failure_text(e))


async def _write_one(
    entity: str,
    fields: dict[str, Any],
    *,
    entity_id: int | None = None,
    parent_id: int | None,
    parent_entity: str | None,
) -> str:
    try:
        em = await _get_manager()
        write = await em.prepare_write(
            entity, fields, entity_id=entity_id, parent_id=parent_id, parent_entity=parent_entity
        )
        row = await em.write_and_read(write)
        verification = check_written_fields(write.body, row)
        verification.pop("now", None)
        return json.dumps({**row, **verification}, indent=2, default=str)
    except AutotaskWriteUncertainError as e:
        return json.dumps({"error": str(e), "uncertain": True})
    except Exception as e:
        return _error(failure_text(e))


@mcp.tool
async def autotask_create(
    entity: str,
    fields: dict[str, Any],
    parent_id: int | None = None,
    parent_entity: str | None = None,
) -> str:
    """Create any entity Autotask allows creating.

    The write path comes from Autotask's REST spec: a child entity (TicketChecklistItems,
    QuoteItems, TicketCharges, Tasks...) needs parent_id, and parent_entity when it has more
    than one parent. Returns the saved record, with did_not_stick and not_returned when applicable.

    Args:
        entity: Entity type name (e.g., Tickets, Opportunities, TicketChecklistItems).
        fields: Dict of field values for the new entity.
        parent_id: Parent entity ID for child entities.
        parent_entity: Parent entity name, only when the child has more than one parent.
    """
    if err := _validate_entity(entity):
        return err
    return await _write_one(entity, fields, parent_id=parent_id, parent_entity=parent_entity)


@mcp.tool
async def autotask_update(
    entity: str,
    id: int,
    fields: dict[str, Any],
    parent_id: int | None = None,
    parent_entity: str | None = None,
) -> str:
    """Update specified fields of an Autotask entity via PATCH.

    The write path comes from Autotask's REST spec. Supply parent_id for a child if its
    parent cannot be inferred, and parent_entity when the parent route is ambiguous.

    Returns the saved record, with did_not_stick and not_returned when applicable.

    Args:
        entity: Entity type name (e.g., Tickets, Opportunities).
        id: The entity ID to update.
        fields: Dict of fields to update (unspecified fields are untouched).
        parent_id: Parent entity ID for child entities.
        parent_entity: Parent entity name, only when the child has more than one parent.
    """
    if err := _validate_entity(entity):
        return err
    if not positive_id(id):
        return _error("id must be a positive integer")
    return await _write_one(
        entity, fields, entity_id=id, parent_id=parent_id, parent_entity=parent_entity
    )


@mcp.tool
async def autotask_update_many(
    entity: str,
    updates: list[dict[str, Any]],
    parent_entity: str | None = None,
) -> str:
    """Apply a listed set of PATCH updates to one entity type in one call, so one approval
    covers exactly these changes. The tool checks every item's shape and field names, plus
    field values for modeled entities, before writing. It then applies updates one at a time.
    The batch stops after 3 consecutive failures or immediately after an uncertain write.

    Args:
        entity: Entity type name (e.g., Opportunities, Tickets).
        updates: Up to 50 items, each {"id": <int>, "fields": {...}, "parent_id": <int>}.
            parent_id is required for an unmodeled child entity; a modeled one looks it up
            when omitted, one extra request per item. Only the named fields change.
        parent_entity: Parent entity name, only for a child entity with more than one parent.

    Returns one result per ID with the saved field values in now, and did_not_stick or
    not_returned when applicable. Failed or skipped writes include an error.
    """
    if err := _validate_entity(entity):
        return err
    try:
        operations = parse_updates(entity, updates, parent_entity)
        em = await _get_manager()
        await em._client.admit_bulk()
        results = await run_batch(em, operations)
    except (BatchValidationError, AutotaskError) as e:
        return _error(str(e))
    updated = sum(1 for r in results if r["ok"])
    return json.dumps(
        {
            "entity": entity,
            "requested": len(updates),
            "updated": updated,
            "failed": len(updates) - updated,
            "results": results,
        },
        default=str,
    )


@mcp.tool
async def autotask_batch(operations: list[dict[str, Any]]) -> str:
    """Apply up to 50 ordered creates and updates across Autotask entity types in one call.

    Each operation has op (create or update), entity, and a fields object. An update needs id.
    Supply parent_id for a child and parent_entity when the parent route is ambiguous.
    Name a create with ref, for example "t1". Ref names start with an ASCII letter or underscore
    and contain only ASCII letters, digits and underscores. A later operation can use "$t1"
    as id, parent_id, or a top-level field value. An id reference must target a create of the
    same entity. Nested field values cannot reference a create.

    Preflight checks every operation before the first write. Execution stops after three
    consecutive failures or immediately after an uncertain write. An operation that needs the
    ID of a failed create is skipped. Each item costs one write plus one read-back, plus a
    parent lookup only where a modeled child update needs one. A cold cache can also require
    field or capability metadata reads.

    Returns a result per operation in input order. A confirmed write has ok set to true, its
    id, and either the read-back values in now or a read_back_error. did_not_stick lists fields
    with different values, using userDefinedFields.<name> for UDFs. not_returned lists fields
    omitted by Autotask. An uncertain outcome has uncertain set to true.
    """
    try:
        parsed = parse_operations(operations)
        em = await _get_manager()
        await em._client.admit_bulk()
        results = await run_batch(em, parsed)
    except (BatchValidationError, AutotaskError) as e:
        return _error(str(e))
    for operation, result in zip(parsed, results, strict=True):
        result["op"] = "create" if operation.entity_id is None else "update"
        result["entity"] = operation.entity
        if "now" in result:
            result.setdefault("did_not_stick", [])
    succeeded = sum(1 for result in results if result["ok"])
    return json.dumps(
        {
            "requested": len(operations),
            "succeeded": succeeded,
            "failed": len(operations) - succeeded,
            "results": results,
        },
        default=str,
    )


@mcp.tool
async def autotask_delete(
    entity: str,
    id: int,
    parent_id: int | None = None,
) -> str:
    """Delete an Autotask entity by ID.

    Args:
        entity: Entity type name.
        id: The entity ID to delete.
        parent_id: Parent entity ID for child entities.
    """
    if err := _validate_entity(entity):
        return err
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        await em.delete(target, id, parent_id=parent_id)
        return json.dumps({"status": "deleted", "entity": entity, "id": id})
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_entity_info(entity: str) -> str:
    """Get entity capabilities (canCreate, canQuery, canUpdate, canDelete, etc.).

    Args:
        entity: Entity type name (e.g., Tickets, Companies).
    """
    if err := _validate_entity(entity):
        return err
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        result = await em.entity_info(target)
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_field_info(entity: str) -> str:
    """Get field definitions for an entity (names, types, required, picklist references).

    Args:
        entity: Entity type name (e.g., Tickets, Companies).
    """
    if err := _validate_entity(entity):
        return err
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        result = await em.field_info(target)
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_resolve_picklist(entity: str, field: str) -> str:
    """Resolve a picklist field to human-readable {id: label} mapping.

    Args:
        entity: Entity type name (e.g., Tickets).
        field: Field name with picklist values (e.g., status, priority, queueID).
    """
    if err := _validate_entity(entity):
        return err
    em = await _get_manager()
    try:
        target = _resolve_entity(entity)
        result = await em.resolve_picklist(target, field)
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_whoami() -> str:
    """Get the authenticated user's Resource record from Autotask."""
    em = await _get_manager()
    try:
        result = await em.whoami()
        return json.dumps(_serialize(result), indent=2, default=str)
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


def main() -> None:
    """Entrypoint for autotask-mcp console script."""
    mcp.run()


if __name__ == "__main__":
    main()
