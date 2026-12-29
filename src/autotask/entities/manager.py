"""Generic entity manager for CRUD operations.

Provides typed access when a model class is used, or raw dict access
for the ~200 entity types without hand-crafted models.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from time import monotonic
from typing import Any

from autotask.client import AutotaskClient
from autotask.entity_paths import WriteRouteError, child_routes, write_path
from autotask.exceptions import (
    AutotaskError,
    AutotaskFieldError,
    AutotaskJSONEncodingError,
    AutotaskNotFoundError,
    AutotaskReadBackError,
    AutotaskWriteUncertainError,
)
from autotask.metadata import EntityFields, FieldCatalog
from autotask.models.base import AutotaskModel, get_model_class
from autotask.query import Q

_PARENT_ENTITIES_BY_ROUTE = {
    "expenses": "expensereports",
    "userdefinedfields": "userdefinedfielddefinitions",
}
_REFERENCE_NAMES = {
    "resource": ("Resources", ("firstName", "lastName")),
    "company": ("Companies", ("companyName",)),
    "contact": ("Contacts", ("firstName", "lastName")),
    "project": ("Projects", ("projectName",)),
    "ticket": ("Tickets", ("ticketNumber", "title")),
    "contract": ("Contracts", ("contractName",)),
    "opportunity": ("Opportunities", ("title",)),
}
_REFERENCE_BATCH_SIZE = 500
_REFERENCE_TTL_SECONDS = 60 * 60


@dataclass(frozen=True)
class PreparedWrite:
    """The checked request body and route for a create or update."""

    entity: str
    body: dict[str, Any]
    entity_id: int | None
    path: str | None
    parent_id: int | None = None
    parent_entity: str | None = None
    parent_field: str | None = None


def _collection_name(reference: str) -> str:
    """The collection of a reference type: Department -> Departments, Country -> Countries."""
    if reference.endswith("y") and reference[-2:-1] not in "aeiou":
        return f"{reference[:-1]}ies"
    return f"{reference}s"


class EntityManager:
    """CRUD operations for Autotask entities.

    Usage:
        async with AutotaskClient(config) as client:
            em = EntityManager(client)

            # Typed access (returns model instances)
            tickets = await em.query(Ticket, Q(status=8))

            # Generic access (returns dicts)
            items = await em.query("SomeObscureEntity", Q(isActive=True))
    """

    def __init__(self, client: AutotaskClient) -> None:
        self._client = client
        self._field_catalog = FieldCatalog(
            self._fetch_field_info, identity=lambda: (client.base_url, client.username)
        )
        self._capabilities: dict[str, dict[str, Any]] = {}
        self._name_cache: dict[str, dict[int, tuple[float, str | None]]] = {}

    @property
    def client(self) -> AutotaskClient:
        """The client this manager sends its requests through."""
        return self._client

    async def get(
        self,
        entity_type: type[AutotaskModel] | str,
        entity_id: int,
        *,
        parent_id: int | None = None,
        fields: list[str] | None = None,
        parent_entity: str | None = None,
        labels: bool = False,
        expand: list[str] | None = None,
    ) -> AutotaskModel | dict[str, Any]:
        """Get an entity by ID, using a query for parent filters or field projections.

        Return a dict when projecting fields or requesting labels or reference names.
        """
        if entity_id is None:
            raise ValueError("entity_id is required for get()")
        if expand:
            await self._client.admit_bulk()
        path = self._entity_path(entity_type)
        model_class = self._resolve_model(entity_type)
        catalog = None
        expansions = {}
        if parent_id is not None or fields or labels or expand:
            catalog = await self._field_catalog.get(path)
            expansions = await self._prepare_expansions(catalog, expand)
        if parent_id is not None or fields:
            assert catalog is not None
            filters: list[dict[str, Any]] = [{"field": "id", "op": "eq", "value": entity_id}]
            include_fields = self._prepare_query(
                catalog, model_class, filters, fields, parent_id, parent_entity
            )
            rows = await self._client.query_all(path, filters, include_fields=include_fields)
            if not rows:
                raise AutotaskNotFoundError(f"{path} {entity_id} not found")
            item = rows[0]
        else:
            result = await self._client.get(f"{path}/{entity_id}")
            item = result.get("item", result)
        if item is None:
            raise AutotaskNotFoundError(f"{path} {entity_id} not found")
        if labels or expansions:
            assert catalog is not None
            rows = await self._enrich_rows(
                catalog, [item], model_class if not fields else None, labels, expansions
            )
            return rows[0]
        if model_class and not fields:
            return model_class.model_validate(item)
        return dict(item)

    async def query(
        self,
        entity_type: type[AutotaskModel] | str,
        *filters: Q,
        parent_id: int | None = None,
        max_records: int | None = None,
        fields: list[str] | None = None,
        parent_entity: str | None = None,
        labels: bool = False,
        expand: list[str] | None = None,
    ) -> list[AutotaskModel] | list[dict[str, Any]]:
        """Query entities with filters.

        Return dicts when projecting fields or requesting labels or reference names.
        """
        if expand:
            await self._client.admit_bulk()
        path = self._entity_path(entity_type)
        model_class = self._resolve_model(entity_type)
        combined_filters: list[dict[str, Any]] = []
        for f in filters:
            combined_filters.extend(f.to_filter())
        catalog = await self._field_catalog.get(path)
        include_fields = self._prepare_query(
            catalog, model_class, combined_filters, fields, parent_id, parent_entity
        )
        expansions = await self._prepare_expansions(catalog, expand)
        items = await self._client.query_all(
            path, combined_filters, max_records=max_records, include_fields=include_fields
        )
        if labels or expansions:
            return await self._enrich_rows(
                catalog, items, model_class if not fields else None, labels, expansions
            )
        if model_class and not fields:
            return [model_class.model_validate(item) for item in items]
        return items

    def _prepare_query(
        self,
        catalog: EntityFields,
        model_class: type[AutotaskModel] | None,
        filters: list[dict[str, Any]],
        fields: list[str] | None,
        parent_id: int | None,
        parent_entity: str | None,
    ) -> list[str] | None:
        if parent_id is not None:
            parent_field = self._parent_field(catalog, model_class, parent_entity)
            filters.append({"field": parent_field, "op": "eq", "value": parent_id})
        checked = [clause for clause in filters if not clause.get("udf")]
        filter_names = []
        for clause in checked:
            name = clause.get("field")
            if not isinstance(name, str):
                raise AutotaskFieldError(f"{catalog.entity} filters require a field name")
            filter_names.append(name)
        names = catalog.canonical_names(fields or (), filter_names=filter_names)
        for clause in checked:
            clause["field"] = names[clause["field"]]
        return [names[field] for field in fields] if fields else fields

    async def _prepare_expansions(
        self, catalog: EntityFields, expand: list[str] | None
    ) -> dict[str, tuple[tuple[str, ...], list[str]]]:
        """Validate requested fields and group them by referenced entity."""
        canonical = catalog.canonical_names(expand or ())
        grouped: dict[str, tuple[tuple[str, ...], list[str]]] = {}
        for name in dict.fromkeys(canonical.values()):
            field = catalog.by_name.get(name.casefold(), {})
            reference = field.get("referenceEntityType")
            if (
                field.get("isReference") is not True
                or not isinstance(reference, str)
                or not reference
            ):
                raise AutotaskFieldError(f"{catalog.entity} field {name!r} is not a reference")
            entity, name_fields = _REFERENCE_NAMES.get(
                reference.casefold(), (_collection_name(reference), ())
            )
            _, source_fields = grouped.setdefault(entity, (name_fields, []))
            source_fields.append(name)
        for entity, (name_fields, source_fields) in grouped.items():
            if not name_fields:
                target = await self._field_catalog.get(entity)
                if (name_field := target.by_name.get("name")) is None:
                    fields = ", ".join(source_fields)
                    raise AutotaskFieldError(f"Cannot expand {fields}: {entity} has no name field")
                grouped[entity] = ((name_field["name"],), source_fields)
        return grouped

    async def _enrich_rows(
        self,
        catalog: EntityFields,
        rows: list[dict[str, Any]],
        model_class: type[AutotaskModel] | None,
        labels: bool,
        expansions: dict[str, tuple[tuple[str, ...], list[str]]],
    ) -> list[dict[str, Any]]:
        enriched = [
            model_class.model_validate(row).model_dump(mode="json", exclude_none=True)
            if model_class
            else dict(row)
            for row in rows
        ]
        if labels:
            for row, result in zip(rows, enriched, strict=True):
                result.update(catalog.inline_labels(row))

        async def names_for(
            entity: str, name_fields: tuple[str, ...], source_fields: list[str]
        ) -> dict[int, str | None]:
            ids = dict.fromkeys(
                value
                for row in rows
                for field in source_fields
                if (value := row.get(field)) is not None
            )
            return await self._reference_names(entity, name_fields, list(ids))

        found = await asyncio.gather(
            *(names_for(entity, *fields) for entity, fields in expansions.items())
        )
        for names, (_, source_fields) in zip(found, expansions.values(), strict=True):
            for row, result in zip(rows, enriched, strict=True):
                for field in source_fields:
                    if (value := row.get(field)) is not None:
                        result[f"{field}_name"] = names.get(value)
        return enriched

    async def _reference_names(
        self, entity: str, name_fields: tuple[str, ...], ids: list[int]
    ) -> dict[int, str | None]:
        cache = self._name_cache.setdefault(entity.casefold(), {})
        now = monotonic()
        names = {uid: cache[uid][1] for uid in ids if uid in cache and cache[uid][0] > now}
        missing = [uid for uid in ids if uid not in names]
        for start in range(0, len(missing), _REFERENCE_BATCH_SIZE):
            batch = missing[start : start + _REFERENCE_BATCH_SIZE]
            rows = await self._client.query_all(
                entity, [{"field": "id", "op": "in", "value": batch}],
                max_records=len(batch),
                include_fields=["id", *name_fields],
            )
            found = {
                row["id"]: " ".join(str(row[field]) for field in name_fields if row.get(field))
                or None
                for row in rows
                if "id" in row
            }
            expires = monotonic() + _REFERENCE_TTL_SECONDS
            for uid in batch:
                name = found.get(uid)
                cache[uid] = (expires, name)
                names[uid] = name
        return names

    @staticmethod
    def _parent_field(
        catalog: EntityFields,
        model_class: type[AutotaskModel] | None,
        parent_entity: str | None,
    ) -> str:
        if model_class and model_class._parent_id_field and (
            parent_entity is None
            or parent_entity.casefold() == (model_class._parent_entity or "").casefold()
        ):
            return model_class._parent_id_field

        entity = catalog.entity
        parent = parent_entity
        if parent is None:
            parents = sorted({route.parent for route in child_routes(entity)})
            if len(parents) != 1:
                options = ", ".join(parents) or "none"
                raise AutotaskFieldError(
                    f"{entity} needs one parent entity. Available parents: {options}"
                )
            parent = parents[0]

        parent_key = parent.casefold()
        parent_type = _PARENT_ENTITIES_BY_ROUTE.get(parent_key, parent_key)
        candidates: list[str] = []
        for name in dict.fromkeys((parent_key, parent_type)):
            singular = name[:-3] + "y" if name.endswith("ies") else name.removesuffix("s")
            candidates = [
                field["name"]
                for field in catalog.by_name.values()
                if field.get("isReference") is True
                and str(field.get("referenceEntityType", "")).casefold() == singular
            ]
            if candidates:
                break
        if not candidates and (fallback := catalog.by_name.get("parentid")) is not None:
            candidates.append(fallback["name"])
        if len(candidates) != 1:
            options = ", ".join(candidates) or "none"
            raise AutotaskFieldError(
                f"{entity} needs one parent field for {parent}. Candidate fields: {options}"
            )
        return candidates[0]

    async def normalize_write_fields(
        self, entity_type: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate field names and preserve the UDF payload for Autotask."""
        catalog = await self._field_catalog.get(entity_type)
        names = catalog.canonical_names(
            name for name in fields if name.casefold() != "userdefinedfields"
        )
        return {names.get(name, "userDefinedFields"): value for name, value in fields.items()}

    async def create(
        self,
        entity: AutotaskModel,
        *,
        parent_id: int | None = None,
    ) -> AutotaskModel:
        """Create an entity. Returns the created entity.

        Raises AutotaskReadBackError, which carries the new ID, when the create landed and the
        read after it failed.
        """
        cls = type(entity)
        write = await self._prepare_model_write(entity, updating=False, parent_id=parent_id)
        result = await self._send_write(write)
        item = result.get("item")
        item_id = result.get("itemId")
        if item is None and item_id is not None:
            try:
                fetched = await self.get(cls, item_id, parent_id=write.parent_id)
            except Exception as exc:
                raise AutotaskReadBackError(cls._entity_type, int(item_id), exc) from exc
            return fetched  # type: ignore[return-value]
        return cls.model_validate(item or result)

    async def update(
        self,
        entity: AutotaskModel,
        *,
        parent_id: int | None = None,
    ) -> AutotaskModel:
        """Update an entity via PATCH (partial update, safe)."""
        cls = type(entity)
        write = await self._prepare_model_write(entity, updating=True, parent_id=parent_id)
        result = await self._send_write(write)
        return cls.model_validate(result.get("item", result))

    async def prepare_write(
        self,
        entity_type: str,
        fields: dict[str, Any],
        *,
        entity_id: int | None = None,
        parent_id: int | None = None,
        parent_entity: str | None = None,
    ) -> PreparedWrite:
        """Validate a field write. With no entity ID, prepare a create."""
        model_class = get_model_class(entity_type)
        if model_class is None:
            write = await self._prepare_raw_write(
                entity_type,
                fields,
                entity_id=entity_id,
                parent_id=parent_id,
                parent_entity=parent_entity,
            )
        else:
            body = await self.normalize_write_fields(model_class._entity_type, fields)
            if entity_id is not None:
                body["id"] = entity_id
            write = await self._prepare_model_write(
                model_class.model_validate(body),
                updating=entity_id is not None,
                parent_id=parent_id,
                parent_entity=parent_entity,
            )
        # Check the same JSON encoding httpx uses, including finite numbers and valid UTF-8.
        try:
            json.dumps(write.body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as e:
            raise AutotaskJSONEncodingError(f"Field values cannot be sent as JSON: {e}") from e
        return write

    async def _prepare_model_write(
        self,
        entity: AutotaskModel,
        *,
        updating: bool,
        parent_id: int | None,
        parent_entity: str | None = None,
    ) -> PreparedWrite:
        cls = type(entity)
        parent_field = None
        if cls._parent_entity or cls._parent_id_field:
            if not parent_entity or not cls._parent_entity or (
                parent_entity.casefold() == cls._parent_entity.casefold()
            ):
                parent_entity = parent_entity or cls._parent_entity
                parent_id = parent_id or self._extract_parent_id(entity)
                if updating and parent_id is None:
                    parent_field = cls._parent_id_field
        elif parent_entity is None:
            parent_id = None

        # Validate a child update's route now, even if the record's parent ID is still unknown.
        path = write_path(
            cls._entity_type,
            "PATCH" if updating else "POST",
            parent_id=1 if parent_field else parent_id,
            parent_entity=parent_entity,
        )
        fields = entity.for_update() if updating else entity.for_create()
        body = await self.normalize_write_fields(cls._entity_type, fields)
        if parent_field:
            catalog = await self._field_catalog.get(cls._entity_type)
            parent_field = catalog.canonical_names([parent_field])[parent_field]
        return PreparedWrite(
            entity=cls._entity_type,
            body=body,
            entity_id=entity.id if updating else None,
            path=None if parent_field else path,
            parent_id=parent_id,
            parent_entity=parent_entity,
            parent_field=parent_field,
        )

    async def _prepare_raw_write(
        self,
        entity_type: str,
        fields: dict[str, Any],
        *,
        entity_id: int | None,
        parent_id: int | None,
        parent_entity: str | None,
    ) -> PreparedWrite:
        creating = entity_id is None
        path = write_path(
            entity_type,
            "POST" if creating else "PATCH",
            parent_id=parent_id,
            parent_entity=parent_entity,
        )
        body = await self.normalize_write_fields(entity_type, fields)
        if creating:
            body.pop("id", None)
        else:
            body["id"] = entity_id
        await self._require_capability(entity_type, "canCreate" if creating else "canUpdate")
        return PreparedWrite(entity_type, body, entity_id, path)

    async def _send_write(self, write: PreparedWrite) -> dict[str, Any]:
        path = write.path
        if path is None:
            assert write.entity_id is not None and write.parent_field is not None
            parent_id = await self._parent_of(write.entity, write.entity_id, write.parent_field)
            path = write_path(
                write.entity, "PATCH", parent_id=parent_id, parent_entity=write.parent_entity
            )
        if write.entity_id is None:
            return await self._client.post(path, json=write.body)
        return await self._client.patch(path, json=write.body)

    async def write_and_read(self, write: PreparedWrite) -> dict[str, Any]:
        """Send the prepared write and fetch the persisted record by ID."""
        response = await self._send_write(write)
        entity_id = write.entity_id
        if entity_id is None:
            item = response.get("item")
            item_id = item.get("id") if isinstance(item, dict) else None
            entity_id = self._created_id(response.get("itemId"), item_id, response.get("id"))
            if entity_id is None:
                raise AutotaskWriteUncertainError(
                    f"{write.entity} create returned no usable ID. The write may have landed."
                )
        return await self._read_back(write.entity, entity_id)

    @staticmethod
    def _created_id(*values: object) -> int | None:
        for value in values:
            if isinstance(value, str) and value.isdecimal():
                try:
                    value = int(value)
                except ValueError:
                    continue
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return None

    async def _parent_of(self, entity_type: str, entity_id: int, field: str) -> int | None:
        rows = await self._client.query_all(
            entity_type,
            [{"field": "id", "op": "eq", "value": entity_id}],
            include_fields=[field],
        )
        if not rows:
            raise AutotaskNotFoundError(f"{entity_type} {entity_id} not found")
        value = rows[0].get(field)
        return int(value) if value is not None else None

    async def create_raw(
        self,
        entity_type: str,
        fields: dict[str, Any],
        *,
        parent_id: int | None = None,
        parent_entity: str | None = None,
    ) -> dict[str, Any]:
        """Create an entity that has no model: its REST spec must offer the route and Autotask
        must allow the create (entityInformation canCreate). Returns the created record."""
        write = await self._prepare_raw_write(
            entity_type, fields, entity_id=None, parent_id=parent_id, parent_entity=parent_entity
        )
        result = await self._send_write(write)
        item = result.get("item")
        if item is not None:
            return dict(item)
        item_id = result.get("itemId")
        if item_id is None:
            raise AutotaskError(f"{entity_type} create returned no item or itemId: {result}")
        return await self._read_back(entity_type, int(item_id))

    async def update_raw(
        self,
        entity_type: str,
        entity_id: int,
        fields: dict[str, Any],
        *,
        parent_id: int | None = None,
        parent_entity: str | None = None,
    ) -> dict[str, Any]:
        """PATCH an entity that has no model (only the named fields change): its REST spec must
        offer the route and Autotask must allow the update (entityInformation canUpdate).
        Returns the record as Autotask holds it after the write."""
        if entity_id is None:
            raise ValueError("entity_id is required for update_raw()")
        write = await self._prepare_raw_write(
            entity_type,
            fields,
            entity_id=entity_id,
            parent_id=parent_id,
            parent_entity=parent_entity,
        )
        return await self.write_and_read(write)

    async def update_fields(
        self,
        entity_type: str,
        entity_id: int,
        fields: dict[str, Any],
        *,
        parent_id: int | None = None,
        parent_entity: str | None = None,
    ) -> dict[str, Any]:
        """PATCH the named fields of one record, modeled or not, and return the record as
        Autotask holds it after the write (a PATCH answers with little more than the id)."""
        if entity_id is None:
            raise ValueError("entity_id is required for update_fields()")
        write = await self.prepare_write(
            entity_type,
            fields,
            entity_id=entity_id,
            parent_id=parent_id,
            parent_entity=parent_entity,
        )
        return await self.write_and_read(write)

    async def _require_capability(self, entity_type: str, capability: str) -> None:
        """Autotask's own canCreate/canUpdate flag, read once per entity per process."""
        if entity_type not in self._capabilities:
            info = (await self.entity_info(entity_type)).get("info")
            if not isinstance(info, dict):
                raise AutotaskError(f"{entity_type}: entityInformation returned no info")
            self._capabilities[entity_type] = info
        info = self._capabilities[entity_type]
        if capability not in info:
            raise AutotaskError(f"{entity_type}: entityInformation has no {capability}")
        if info[capability] is not True:
            raise WriteRouteError(f"Autotask does not allow {capability} on {entity_type}")

    async def _read_back(self, entity_type: str, entity_id: int) -> dict[str, Any]:
        """The record after a write. The write already succeeded, so a failed read is reported
        beside the id, never raised as if the write had failed."""
        try:
            rows = await self._client.query_all(
                entity_type, [{"field": "id", "op": "eq", "value": entity_id}]
            )
            if rows:
                return {**rows[0], "id": entity_id}
        except Exception as e:  # noqa: BLE001 - any failure here follows a committed write
            return {"id": entity_id, "read_back_error": f"{type(e).__name__}: {e}"}
        return {"id": entity_id, "read_back_error": f"{entity_type} {entity_id} not found"}

    async def delete(
        self,
        entity_type: type[AutotaskModel] | str,
        entity_id: int,
        *,
        parent_id: int | None = None,
    ) -> None:
        """Delete an entity by ID."""
        path = self._entity_path(entity_type, parent_id)
        await self._client.delete(f"{path}/{entity_id}")

    async def entity_info(
        self, entity_type: type[AutotaskModel] | str
    ) -> dict[str, Any]:
        """Get entity capabilities (canCreate, canQuery, etc.)."""
        path = self._entity_path(entity_type)
        return await self._client.get(f"{path}/entityInformation")

    async def field_info(
        self, entity_type: type[AutotaskModel] | str
    ) -> dict[str, Any]:
        """Get a copy of the cached field definitions, including types and picklists."""
        catalog = await self._field_catalog.get(self._entity_path(entity_type))
        return deepcopy(catalog.response)

    async def _fetch_field_info(self, entity: str) -> dict[str, Any]:
        return await self._client.get(f"{entity}/entityInformation/fields")

    async def user_defined_field_info(
        self, entity_type: type[AutotaskModel] | str
    ) -> dict[str, Any]:
        """Get user-defined field definitions separately from the standard field catalog."""
        path = self._entity_path(entity_type)
        return await self._client.get(f"{path}/entityInformation/userDefinedFields")

    async def resolve_picklist(
        self, entity_type: type[AutotaskModel] | str, field_name: str
    ) -> dict[int, str]:
        """Resolve a picklist field to an ID-to-label mapping using cached definitions."""
        catalog = await self._field_catalog.get(self._entity_path(entity_type))
        field = catalog.by_name.get(field_name.casefold(), {})
        return {
            int(value["value"]): value["label"]
            for value in field.get("picklistValues") or ()
            if value.get("value") is not None and value.get("label") is not None
        }

    async def whoami(self) -> AutotaskModel | dict[str, Any]:
        """Get the authenticated user's Resource record."""
        from autotask.models.resource import Resource

        username = self._client.username
        results = await self.query(Resource, Q(email=username), max_records=1)
        if not results:
            raise AutotaskNotFoundError(
                f"No resource found for authenticated user: {username}"
            )
        return results[0]

    def _entity_path(
        self,
        entity_type: type[AutotaskModel] | str,
        parent_id: int | None = None,
    ) -> str:
        """Build a flat entity path with optional parent routing for deletes."""
        if isinstance(entity_type, type) and issubclass(entity_type, AutotaskModel):
            if entity_type._parent_entity and parent_id is not None:
                child = entity_type._child_path or entity_type._entity_type
                return f"{entity_type._parent_entity}/{parent_id}/{child}"
            return entity_type._entity_type
        return str(entity_type)

    def _extract_parent_id(self, entity: AutotaskModel) -> int | None:
        """Pull parent ID from the entity's parent ID field, if defined."""
        if entity._parent_id_field:
            return getattr(entity, entity._parent_id_field, None)
        return None

    def _resolve_model(
        self, entity_type: type[AutotaskModel] | str
    ) -> type[AutotaskModel] | None:
        """Resolve entity_type to a model class (or None for generic access)."""
        if isinstance(entity_type, type) and issubclass(entity_type, AutotaskModel):
            return entity_type
        if isinstance(entity_type, str):
            return get_model_class(entity_type)
        return None
