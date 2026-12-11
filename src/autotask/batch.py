"""Preflight, ordered execution, and read-back checks for Autotask writes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, TypeGuard

from pydantic import ValidationError

from autotask.entities.manager import EntityManager, PreparedWrite
from autotask.exceptions import AutotaskError, AutotaskWriteUncertainError

_MAX_BATCH = 50
_STOP_AFTER_FAILURES = 3
_ENTITY_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{1,60}")
_REF_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_UPDATE_KEYS = frozenset({"id", "fields", "parent_id"})
_OPERATION_KEYS = _UPDATE_KEYS | {"op", "entity", "parent_entity", "ref"}
_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:$|[Tt ])")
_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


class BatchValidationError(ValueError):
    """The batch cannot run because preflight failed."""


def valid_entity_name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _ENTITY_NAME_RE.fullmatch(value) is not None


def positive_id(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _ref_name(value: object) -> str | None:
    if isinstance(value, str) and value.startswith("$"):
        name = value[1:]
        if _REF_NAME_RE.fullmatch(name):
            return name
    return None


@dataclass(frozen=True)
class WriteOperation:
    entity: str
    fields: dict[str, Any]
    entity_id: int | str | None = None
    parent_id: int | str | None = None
    parent_entity: str | None = None
    ref: str | None = None
    dependencies: dict[str, int] = field(default_factory=dict)

    async def prepare(self, manager: EntityManager, ids: dict[str, int]) -> PreparedWrite:
        entity_id = ids[self.entity_id[1:]] if isinstance(self.entity_id, str) else self.entity_id
        parent_id = ids[self.parent_id[1:]] if isinstance(self.parent_id, str) else self.parent_id
        fields = self.fields
        if self.dependencies:
            fields = {
                key: ids[name] if (name := _ref_name(value)) is not None else value
                for key, value in fields.items()
            }
        return await manager.prepare_write(
            self.entity,
            fields,
            entity_id=entity_id,
            parent_id=parent_id,
            parent_entity=self.parent_entity,
        )


def _items(value: object, name: str) -> list[Any]:
    if not isinstance(value, list) or not value:
        raise BatchValidationError(f"{name} must be a non-empty list")
    if len(value) > _MAX_BATCH:
        raise BatchValidationError(f"{name} holds {len(value)} items. At most {_MAX_BATCH} per call")
    return value


def _fields(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or not value or any(
        not isinstance(key, str) or key.casefold() == "id" for key in value
    ):
        raise BatchValidationError("needs a non-empty fields object with string keys and without id")
    return value


def _parse_item(item: object, earlier_refs: dict[str, int]) -> WriteOperation:
    if not isinstance(item, dict) or not _OPERATION_KEYS.issuperset(item):
        raise BatchValidationError("must be an operation object with supported keys")
    op, entity = item.get("op"), item.get("entity")
    if op not in ("create", "update"):
        raise BatchValidationError("op must be create or update")
    if not valid_entity_name(entity):
        raise BatchValidationError("invalid entity name")

    entity_id = item.get("id")
    if op == "create" and "id" in item:
        raise BatchValidationError("id is only allowed on updates")
    if op == "update" and not positive_id(entity_id) and _ref_name(entity_id) is None:
        raise BatchValidationError("update id must be a positive integer or a $ref")
    parent_id = item.get("parent_id")
    if parent_id is not None and not positive_id(parent_id) and _ref_name(parent_id) is None:
        raise BatchValidationError("parent_id must be a positive integer or a $ref")
    parent_entity = item.get("parent_entity")
    if parent_entity is not None and not valid_entity_name(parent_entity):
        raise BatchValidationError("invalid parent_entity name")

    ref = item.get("ref")
    if "ref" in item:
        if op != "create" or not isinstance(ref, str) or not _REF_NAME_RE.fullmatch(ref):
            raise BatchValidationError(
                "ref must be an identifier on a create, using ASCII letters, digits and "
                "underscores and starting with a letter or underscore"
            )
        if ref in earlier_refs:
            raise BatchValidationError(f"ref {ref!r} is already used by item {earlier_refs[ref]}")
    fields = _fields(item.get("fields"))
    dependencies = {}
    for value in (entity_id, parent_id, *fields.values()):
        if (name := _ref_name(value)) is not None:
            if name not in earlier_refs:
                raise BatchValidationError(f"${name} must refer to an earlier create")
            dependencies[name] = earlier_refs[name]
    return WriteOperation(
        entity, fields, entity_id, parent_id, parent_entity, ref=ref, dependencies=dependencies
    )


def parse_operations(operations: object) -> list[WriteOperation]:
    parsed: list[WriteOperation] = []
    earlier_refs: dict[str, int] = {}
    for number, item in enumerate(_items(operations, "operations"), start=1):
        try:
            operation = _parse_item(item, earlier_refs)
        except BatchValidationError as e:
            raise BatchValidationError(f"item {number} {e}") from e
        if (name := _ref_name(operation.entity_id)) is not None:
            source_number = earlier_refs[name]
            source_entity = parsed[source_number - 1].entity
            if source_entity.casefold() != operation.entity.casefold():
                raise BatchValidationError(
                    f"item {number} id ${name} refers to {source_entity} created by item "
                    f"{source_number}. Expected {operation.entity}."
                )
        parsed.append(operation)
        if operation.ref is not None:
            earlier_refs[operation.ref] = number

    if earlier_refs:
        for number, operation in enumerate(parsed, start=1):
            if (name := _nested_ref(operation.fields, earlier_refs)) is not None:
                raise BatchValidationError(f"item {number} uses ${name} in a nested field value")
    return parsed


def _nested_ref(fields: dict[str, Any], refs: dict[str, int]) -> str | None:
    pending = [(value, False) for value in fields.values()]
    visited: set[int] = set()
    while pending:
        value, nested = pending.pop()
        if nested and (name := _ref_name(value)) is not None and name in refs:
            return name
        if isinstance(value, (dict, list, tuple)) and id(value) not in visited:
            visited.add(id(value))
            children = value.values() if isinstance(value, dict) else value
            pending.extend((child, True) for child in children)
    return None


def parse_updates(entity: str, updates: object, parent_entity: str | None) -> list[WriteOperation]:
    parsed = []
    seen: set[int] = set()
    for number, item in enumerate(_items(updates, "updates"), start=1):
        if not isinstance(item, dict) or not _UPDATE_KEYS.issuperset(item):
            raise BatchValidationError(
                f"update {number} must be an object with id, fields and an optional parent_id"
            )
        entity_id = item.get("id")
        if not positive_id(entity_id):
            raise BatchValidationError(f"update {number} has no positive integer id")
        if entity_id in seen:
            raise BatchValidationError(f"id {entity_id} appears twice")
        seen.add(entity_id)
        parent_id = item.get("parent_id")
        if parent_id is not None and not positive_id(parent_id):
            raise BatchValidationError(
                f"update {number} (id {entity_id}) needs a positive integer parent_id"
            )
        try:
            fields = _fields(item.get("fields"))
        except BatchValidationError as e:
            raise BatchValidationError(f"update {number} (id {entity_id}) {e}") from e
        parsed.append(WriteOperation(entity, fields, entity_id, parent_id, parent_entity))
    return parsed


def failure_text(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return f"Field validation failed: {error.errors(include_url=False)}"
    if isinstance(error, AutotaskError):
        return str(error)
    return "Internal error"


async def run_batch(
    manager: EntityManager, operations: list[WriteOperation]
) -> list[dict[str, Any]]:
    await manager.client.admit_bulk()
    prepared: list[PreparedWrite] = []
    for number, operation in enumerate(operations, start=1):
        try:
            # A positive ID lets preflight check the payload and route before the create runs.
            placeholder_ids = dict.fromkeys(operation.dependencies, 1)
            prepared.append(await operation.prepare(manager, placeholder_ids))
        except Exception as e:  # noqa: BLE001 - all preflight failures prevent the batch from writing
            record = f" (id {operation.entity_id})" if operation.entity_id is not None else ""
            raise BatchValidationError(
                f"item {number}{record}: {failure_text(e)}. "
                "The batch stopped and nothing was written."
            ) from e

    results: list[dict[str, Any]] = []
    ids: dict[str, int] = {}
    unsuccessful: dict[int, str] = {}
    failures_in_a_row = 0
    stop: str | None = None
    for number, (operation, write) in enumerate(zip(operations, prepared, strict=True), start=1):
        entity_id = operation.entity_id
        if isinstance(entity_id, str):
            entity_id = ids.get(entity_id[1:])
        result: dict[str, Any] = {"id": entity_id, "ok": False}
        results.append(result)
        failed_item = next((n for ref, n in operation.dependencies.items() if ref not in ids), None)
        if failed_item is not None:
            result["error"] = (
                f"not run: depends on item {failed_item}, which {unsuccessful[failed_item]}"
            )
            unsuccessful[number] = "did not run"
            continue
        if stop is not None:
            result["error"] = f"not run: {stop}"
            unsuccessful[number] = "did not run"
            continue

        try:
            if operation.dependencies:
                write = await operation.prepare(manager, ids)
            row = await manager.write_and_read(write)
        except AutotaskWriteUncertainError as e:
            result.update(error=str(e), uncertain=True)
            unsuccessful[number] = "may have been written (uncertain)"
            stop = "the batch stopped after an uncertain write"
        except Exception as e:  # noqa: BLE001 - failures are reported per item
            result["error"] = failure_text(e)
            unsuccessful[number] = "failed"
            failures_in_a_row += 1
            if failures_in_a_row == _STOP_AFTER_FAILURES:
                stop = f"the batch stopped after {_STOP_AFTER_FAILURES} failures in a row"
        else:
            failures_in_a_row = 0
            if operation.ref is not None:
                ids[operation.ref] = row["id"]
            result.update(id=row["id"], ok=True, **check_written_fields(write.body, row))
    return results


def check_written_fields(sent: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """Report persisted values, mismatches, and any fields omitted from the read-back."""
    if "read_back_error" in row:
        return {"read_back_error": row["read_back_error"]}

    observed = {key.casefold(): value for key, value in row.items()}
    now: dict[str, Any] = {}
    missing = []
    different = []
    for name, expected in sent.items():
        key = name.casefold()
        if key == "id":
            continue
        if key in observed:
            now[name] = observed[key]
        else:
            missing.append(name)
        if key == "userdefinedfields" and isinstance(expected, list):
            udf_mismatches = _udf_mismatches(expected, observed.get(key))
            if udf_mismatches is not None:
                different.extend(udf_mismatches)
                continue
        if key in observed and not _same_value(expected, now[name]):
            different.append(name)

    result: dict[str, Any] = {"now": now}
    if different:
        result["did_not_stick"] = different
    if missing:
        result["not_returned"] = missing
    return result


def _udf_mismatches(sent: list[Any], returned: object) -> list[str] | None:
    observed = {}
    if isinstance(returned, list):
        observed = {
            udf["name"].casefold(): udf["value"]
            for udf in returned
            if isinstance(udf, dict) and isinstance(udf.get("name"), str) and "value" in udf
        }
    different = []
    for udf in sent:
        if not isinstance(udf, dict) or not isinstance(name := udf.get("name"), str):
            return None
        if "value" not in udf:
            return None
        # Autotask leaves a UDF with no value out of the row, and returns every value as text.
        if not _same_value(udf["value"], observed.get(name.casefold()), numeric_text=True):
            different.append(f"userDefinedFields.{name}")
    return different


def _same_value(expected: Any, actual: Any, *, numeric_text: bool = False) -> bool:
    """Compare a sent value with the one read back. Two texts match as numbers only with
    `numeric_text`: a postal code changed from 2134 to 02134 is a real change."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        return expected.keys() == actual.keys() and all(
            _same_value(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(
            _same_value(left, right) for left, right in zip(expected, actual, strict=True)
        )
    expected, actual = _normalize(expected), _normalize(actual)
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    both_text = isinstance(expected, str) and isinstance(actual, str)
    if (numeric_text or not both_text) and _is_number(expected) and _is_number(actual):
        try:
            return Decimal(str(expected)) == Decimal(str(actual))
        except InvalidOperation:
            return False
    return bool(expected == actual)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) or (
        isinstance(value, str) and _NUMBER_RE.fullmatch(value) is not None
    )


def _normalize(value: Any) -> Any:
    if isinstance(value, str):
        value = value.rstrip()
        if not _TIMESTAMP_RE.match(value):
            return value
    if isinstance(value, (str, datetime)):
        try:
            timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            return timestamp.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    return value
