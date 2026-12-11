"""MCP server for Autotask REST API.

Exposes the autotask-client library as MCP tools for LLM consumption.
Uses FastMCP with stdio transport (default).

Install: pip install autotask-client[mcp]
Run: autotask-mcp
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from pydantic import ValidationError

from fastmcp import FastMCP

from autotask.client import AutotaskClient
from autotask.config import AutotaskConfig
from autotask.entities.manager import EntityManager
from autotask.entity_paths import write_path
from autotask.exceptions import AutotaskError
from autotask.models.base import AutotaskModel, get_model_class
from autotask.query import Q

_SERVER_INSTRUCTIONS = """\
Autotask PSA REST API tools. Important behavioral notes:

- Entity names are PascalCase plural (Tickets, Companies, Resources, Projects, TimeEntries).
- Child reads take parent_id (e.g., the ticket ID for TicketNotes) and are routed for you.
  Supply parent_entity when the parent is ambiguous or the child has no published write route.
- Filters use field=value with optional __op suffix: status=8, id__gt=100, title__contains=server.
- Supported operators: eq, noteq, gt, gte, lt, lte, beginsWith, endsWith, contains, in, notIn.
- Filter, projection, and write field names are case-insensitive. Unknown names are refused
  with suggestions. Filters must use queryable fields. Use autotask_field_info to inspect fields.
- Updates use PATCH (partial) — only specified fields change; unspecified fields are untouched.
- Max 500 records per query page; pagination is automatic.
- Rows are large (tickets carry full descriptions). Pass include_fields to autotask_query and
  autotask_get with just the fields you need; the result stays small enough to read whole.
- Rate limits: 10k requests/hour shared across ALL integrations, and at most 3 requests in flight
  per endpoint (this server queues parallel calls). A 429 says which one it was.
- Reads include picklist labels by default. Use expand to include names for reference fields.
- Invalid credentials return HTTP 500, not 401.
- Empty results from queries may indicate permission issues, not missing data.
"""

_ENTITY_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,60}$")
_MAX_QUERY_LIMIT = 500
_MAX_BATCH = 50  # two requests per item, one at a time: keeps a call well inside client timeouts
_STOP_AFTER_FAILURES = 3  # in a row: a systemic failure (auth, outage) should not burn the rest
_BATCH_KEYS = frozenset({"id", "fields", "parent_id"})

mcp = FastMCP(
    name="autotask",
    instructions=_SERVER_INSTRUCTIONS,
    version="0.5.0",
)


def _error(msg: str) -> str:
    return json.dumps({"error": msg})


def _validate_entity(entity: str) -> str | None:
    """Validate entity name. Returns error JSON string if invalid, None if OK."""
    if not _ENTITY_NAME_RE.fullmatch(entity):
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
async def autotask_create(
    entity: str,
    fields: dict[str, Any],
    parent_id: int | None = None,
    parent_entity: str | None = None,
) -> str:
    """Create an Autotask entity: any entity Autotask allows creating, not only modeled ones.

    The write path comes from Autotask's REST spec: a child entity (TicketChecklistItems,
    QuoteItems, TicketCharges, Tasks...) needs parent_id, and parent_entity when it has more
    than one parent. Autotask itself validates the fields.

    Args:
        entity: Entity type name (e.g., Tickets, Opportunities, TicketChecklistItems).
        fields: Dict of field values for the new entity.
        parent_id: Parent entity ID for child entities.
        parent_entity: Parent entity name, only when the child has more than one parent.
    """
    if err := _validate_entity(entity):
        return err
    model_class = get_model_class(entity)
    em = await _get_manager()
    try:
        if model_class is None:
            raw = await em.create_raw(
                entity, fields, parent_id=parent_id, parent_entity=parent_entity
            )
            return json.dumps(_serialize(raw), indent=2, default=str)
        body = await em.normalize_write_fields(entity, fields)
        instance = model_class.model_validate(body)
        result = await em.create(instance, parent_id=parent_id)
        return json.dumps(_serialize(result), indent=2, default=str)
    except ValidationError as e:
        return _error(f"Field validation failed: {e.errors(include_url=False)}")
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


@mcp.tool
async def autotask_update(
    entity: str,
    id: int,
    fields: dict[str, Any],
    parent_id: int | None = None,
    parent_entity: str | None = None,
) -> str:
    """Update an Autotask entity (PATCH: only specified fields change), for any entity Autotask
    allows updating, not only modeled ones. A child entity needs parent_id (and parent_entity
    when it has more than one parent); the path comes from Autotask's REST spec.

    Args:
        entity: Entity type name (e.g., Tickets, Opportunities).
        id: The entity ID to update.
        fields: Dict of fields to update (unspecified fields are untouched).
        parent_id: Parent entity ID for child entities.
        parent_entity: Parent entity name, only when the child has more than one parent.
    """
    if err := _validate_entity(entity):
        return err
    model_class = get_model_class(entity)
    em = await _get_manager()
    try:
        if model_class is None:
            raw = await em.update_raw(
                entity, id, fields, parent_id=parent_id, parent_entity=parent_entity
            )
            return json.dumps(_serialize(raw), indent=2, default=str)
        body = await em.normalize_write_fields(entity, fields)
        instance = model_class.model_validate({**body, "id": id})
        result = await em.update(instance, parent_id=parent_id)
        return json.dumps(_serialize(result), indent=2, default=str)
    except ValidationError as e:
        return _error(f"Field validation failed: {e.errors(include_url=False)}")
    except Exception as e:
        return _error(str(e)) if isinstance(e, AutotaskError) else _error("Internal error")


def _batch_problem(updates: Any) -> str | None:
    """Why a batch cannot run, checked for every item before any write; None when it can."""
    if not isinstance(updates, list) or not updates:
        return "updates must be a non-empty list"
    if len(updates) > _MAX_BATCH:
        return f"updates holds {len(updates)} items; at most {_MAX_BATCH} per call"
    seen: set[int] = set()
    for n, item in enumerate(updates, start=1):
        if not isinstance(item, dict) or not _BATCH_KEYS.issuperset(item):
            return f"update {n} must be an object with id, fields and an optional parent_id"
        uid = item.get("id")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            return f"update {n} has no positive integer id"
        if uid in seen:
            return f"id {uid} appears twice"
        seen.add(uid)
        fields = item.get("fields")
        if not isinstance(fields, dict) or not fields or any(key.casefold() == "id" for key in fields):
            return f"update {n} (id {uid}) needs a non-empty fields object without id"
        parent_id = item.get("parent_id")
        if parent_id is not None and (not isinstance(parent_id, int) or isinstance(parent_id, bool)):
            return f"update {n} (id {uid}) has a parent_id that is not an integer"
    return None


def _failure_text(e: Exception) -> str:
    """The message a tool returns for a failed write."""
    if isinstance(e, ValidationError):
        return f"Field validation failed: {e.errors(include_url=False)}"
    if isinstance(e, (ValueError, TypeError)) and not isinstance(e, AutotaskError):
        return f"Field values cannot be sent as JSON: {e}"
    return str(e) if isinstance(e, AutotaskError) else "Internal error"


@mcp.tool
async def autotask_update_many(
    entity: str,
    updates: list[dict[str, Any]],
    parent_entity: str | None = None,
) -> str:
    """Apply a listed set of PATCH updates to one entity type in one call, so one approval
    covers exactly these changes. The tool checks every item's shape and field names, plus
    field values for modeled entities, before writing. It then applies updates one at a time.
    After 3 consecutive failures, the remaining updates are reported as not run.

    Args:
        entity: Entity type name (e.g., Opportunities, Tickets).
        updates: Up to 50 items, each {"id": <int>, "fields": {...}, "parent_id": <int>}.
            parent_id is required for an unmodeled child entity; a modeled one looks it up
            when omitted, one extra request per item. Only the named fields change.
        parent_entity: Parent entity name, only for a child entity with more than one parent.

    Returns one result per id: ok with the updated fields as Autotask now holds them, or the
    error.
    """
    if err := _validate_entity(entity):
        return err
    if problem := _batch_problem(updates):
        return _error(problem)
    model_class = get_model_class(entity)
    em = await _get_manager()
    prepared: list[tuple[int, dict[str, Any], int | None]] = []
    for item in updates:
        # Everything a write could refuse locally is refused here, before the first write:
        # the field values as the PATCH will encode them, and (unmodeled) the route.
        uid, parent_id = item["id"], item.get("parent_id")
        try:
            if model_class is None:
                write_path(entity, "PATCH", parent_id=parent_id, parent_entity=parent_entity)
            fields = await em.normalize_write_fields(entity, item["fields"])
            body = {**fields, "id": uid}
            if model_class is not None:
                update = model_class.model_validate(body).for_update()
                body = await em.normalize_write_fields(entity, update)
            # Encoded the way httpx sends a JSON body (non-ASCII kept, UTF-8), so a value it
            # cannot carry (NaN, a lone surrogate) is refused here.
            json.dumps(body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (ValidationError, AutotaskError, ValueError, TypeError) as e:
            return _error(f"id {uid}: {_failure_text(e)}; nothing was written")
        prepared.append((uid, fields, parent_id))
    results: list[dict[str, Any]] = []
    in_a_row = 0
    for uid, fields, parent_id in prepared:
        if in_a_row >= _STOP_AFTER_FAILURES:
            results.append({"id": uid, "ok": False, "error": "not run: the batch stopped after "
                            f"{_STOP_AFTER_FAILURES} failures in a row"})
            continue
        try:
            row = await em.update_fields(
                entity, uid, fields, parent_id=parent_id, parent_entity=parent_entity
            )
        except Exception as e:  # noqa: BLE001 - reported per item
            results.append({"id": uid, "ok": False, "error": _failure_text(e)})
            in_a_row += 1
            continue
        in_a_row = 0
        if "read_back_error" in row:
            # Written, but not read back: never report fields Autotask was not seen to hold.
            results.append({"id": uid, "ok": True, "read_back_error": row["read_back_error"]})
        else:
            result: dict[str, Any] = {"id": uid, "ok": True, "now": {k: row[k] for k in fields if k in row}}
            if missing := [k for k in fields if k not in row]:
                # Autotask omits some fields from a row (an empty UDF, for one): unseen, not null.
                result["not_returned"] = missing
            results.append(result)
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
