"""Generic entity manager for CRUD operations.

Provides typed access when a model class is used, or raw dict access
for the ~200 entity types without hand-crafted models.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from autotask.client import AutotaskClient
from autotask.entity_paths import WriteRouteError, child_routes, write_path
from autotask.exceptions import AutotaskError, AutotaskFieldError, AutotaskNotFoundError
from autotask.metadata import EntityFields, FieldCatalog
from autotask.models.base import AutotaskModel, get_model_class
from autotask.query import Q

_PARENT_ENTITIES_BY_ROUTE = {
    "expenses": "expensereports",
    "userdefinedfields": "userdefinedfielddefinitions",
}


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

    async def get(
        self,
        entity_type: type[AutotaskModel] | str,
        entity_id: int,
        *,
        parent_id: int | None = None,
        fields: list[str] | None = None,
        parent_entity: str | None = None,
    ) -> AutotaskModel | dict[str, Any]:
        """Get a single entity by ID, using a query for parent filters or field projections."""
        if entity_id is None:
            raise ValueError("entity_id is required for get()")
        path = self._entity_path(entity_type)
        model_class = self._resolve_model(entity_type)
        if parent_id is not None or fields:
            filters: list[dict[str, Any]] = [{"field": "id", "op": "eq", "value": entity_id}]
            include_fields = await self._prepare_query(
                path, model_class, filters, fields, parent_id, parent_entity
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
    ) -> list[AutotaskModel] | list[dict[str, Any]]:
        """Query entities with filters. Returns typed models or raw dicts; with `fields`, always
        dicts holding just those fields (a model would fill the rest with defaults)."""
        path = self._entity_path(entity_type)
        model_class = self._resolve_model(entity_type)
        combined_filters: list[dict[str, Any]] = []
        for f in filters:
            combined_filters.extend(f.to_filter())
        include_fields = await self._prepare_query(
            path, model_class, combined_filters, fields, parent_id, parent_entity
        )
        items = await self._client.query_all(
            path, combined_filters, max_records=max_records, include_fields=include_fields
        )
        if model_class and not fields:
            return [model_class.model_validate(item) for item in items]
        return items

    async def _prepare_query(
        self,
        entity: str,
        model_class: type[AutotaskModel] | None,
        filters: list[dict[str, Any]],
        fields: list[str] | None,
        parent_id: int | None,
        parent_entity: str | None,
    ) -> list[str] | None:
        catalog = await self._field_catalog.get(entity)
        if parent_id is not None:
            parent_field = self._parent_field(catalog, model_class, parent_entity)
            filters.append({"field": parent_field, "op": "eq", "value": parent_id})
        checked = [clause for clause in filters if not clause.get("udf")]
        filter_names = []
        for clause in checked:
            name = clause.get("field")
            if not isinstance(name, str):
                raise AutotaskFieldError(f"{entity} filters require a field name")
            filter_names.append(name)
        names = catalog.canonical_names(fields or (), filter_names=filter_names)
        for clause in checked:
            clause["field"] = names[clause["field"]]
        return [names[field] for field in fields] if fields else fields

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
        """Create an entity. Returns the created entity."""
        cls = type(entity)
        # A model with no parent field is written at its own path, whatever parent_id says.
        has_parent = cls._parent_entity or cls._parent_id_field
        parent_id = (parent_id or self._extract_parent_id(entity)) if has_parent else None
        path = write_path(
            cls._entity_type, "POST", parent_id=parent_id, parent_entity=cls._parent_entity
        )
        body = await self.normalize_write_fields(cls._entity_type, entity.for_create())
        result = await self._client.post(path, json=body)
        item = result.get("item")
        item_id = result.get("itemId")
        if item is None and item_id is not None:
            fetched = await self.get(cls, item_id, parent_id=parent_id)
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
        body = await self.normalize_write_fields(cls._entity_type, entity.for_update())
        # A model with no parent field is written at its own path, whatever parent_id says.
        has_parent = cls._parent_entity or cls._parent_id_field
        parent_id = (parent_id or self._extract_parent_id(entity)) if has_parent else None
        if has_parent and parent_id is None and cls._parent_id_field and entity.id is not None:
            # An update names the record, not its parent: read the parent id off the record.
            parent_id = await self._parent_of(cls, entity.id)
        path = write_path(
            cls._entity_type, "PATCH", parent_id=parent_id, parent_entity=cls._parent_entity
        )
        result = await self._client.patch(path, json=body)
        item = result.get("item", result)
        return cls.model_validate(item)

    async def _parent_of(self, cls: type[AutotaskModel], entity_id: int) -> int | None:
        field = cls._parent_id_field
        assert field is not None
        catalog = await self._field_catalog.get(cls._entity_type)
        field = catalog.canonical_names([field])[field]
        rows = await self._client.query_all(
            cls._entity_type,
            [{"field": "id", "op": "eq", "value": entity_id}],
            include_fields=[field],
        )
        if not rows:
            raise AutotaskNotFoundError(f"{cls._entity_type} {entity_id} not found")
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
        path = write_path(entity_type, "POST", parent_id=parent_id, parent_entity=parent_entity)
        body = await self.normalize_write_fields(entity_type, fields)
        body.pop("id", None)
        await self._require_capability(entity_type, "canCreate")
        result = await self._client.post(path, json=body)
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
        path = write_path(entity_type, "PATCH", parent_id=parent_id, parent_entity=parent_entity)
        body = await self.normalize_write_fields(entity_type, fields)
        await self._require_capability(entity_type, "canUpdate")
        await self._client.patch(path, json={**body, "id": entity_id})
        return await self._read_back(entity_type, entity_id)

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
        model_class = get_model_class(entity_type)
        if model_class is None:
            return await self.update_raw(
                entity_type, entity_id, fields, parent_id=parent_id, parent_entity=parent_entity
            )
        body = await self.normalize_write_fields(entity_type, fields)
        await self.update(model_class.model_validate({**body, "id": entity_id}), parent_id=parent_id)
        return await self._read_back(entity_type, entity_id)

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
        except Exception as e:  # noqa: BLE001 - any failure here follows a committed write
            return {"id": entity_id, "read_back_error": f"{type(e).__name__}: {e}"}
        if not rows:
            return {"id": entity_id, "read_back_error": f"{entity_type} {entity_id} not found"}
        return dict(rows[0])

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
