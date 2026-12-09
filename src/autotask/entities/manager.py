"""Generic entity manager for CRUD operations.

Provides typed access when a model class is used, or raw dict access
for the ~200 entity types without hand-crafted models.
"""

from __future__ import annotations

from typing import Any

from autotask.client import AutotaskClient
from autotask.entity_paths import WriteRouteError, write_path
from autotask.exceptions import AutotaskError, AutotaskNotFoundError
from autotask.models.base import AutotaskModel, get_model_class
from autotask.query import Q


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
        self._capabilities: dict[str, dict[str, Any]] = {}

    async def get(
        self,
        entity_type: type[AutotaskModel] | str,
        entity_id: int,
        *,
        parent_id: int | None = None,
        fields: list[str] | None = None,
    ) -> AutotaskModel | dict[str, Any]:
        """Get a single entity by ID. With `fields`, only those fields come back, as a dict (the
        single-item endpoint takes no field list, so that path is an id query)."""
        if entity_id is None:
            raise ValueError("entity_id is required for get()")
        path = self._entity_path(entity_type, parent_id)
        if fields:
            rows = await self._client.query_all(
                path, [{"field": "id", "op": "eq", "value": entity_id}], include_fields=fields
            )
            if not rows:
                raise AutotaskNotFoundError(f"{path} {entity_id} not found")
            return rows[0]
        result = await self._client.get(f"{path}/{entity_id}")
        item = result.get("item", result)
        if item is None:
            entity_name = (
                entity_type._entity_type
                if isinstance(entity_type, type) and issubclass(entity_type, AutotaskModel)
                else str(entity_type)
            )
            raise AutotaskNotFoundError(f"{entity_name} {entity_id} not found")
        model_class = self._resolve_model(entity_type)
        if model_class:
            return model_class.model_validate(item)
        return dict(item)

    async def query(
        self,
        entity_type: type[AutotaskModel] | str,
        *filters: Q,
        parent_id: int | None = None,
        max_records: int | None = None,
        fields: list[str] | None = None,
    ) -> list[AutotaskModel] | list[dict[str, Any]]:
        """Query entities with filters. Returns typed models or raw dicts; with `fields`, always
        dicts holding just those fields (a model would fill the rest with defaults)."""
        path = self._entity_path(entity_type, parent_id)
        combined_filters: list[dict[str, Any]] = []
        for f in filters:
            combined_filters.extend(f.to_filter())
        items = await self._client.query_all(
            path, combined_filters, max_records=max_records, include_fields=fields
        )
        model_class = self._resolve_model(entity_type)
        if model_class and not fields:
            return [model_class.model_validate(item) for item in items]
        return items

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
        result = await self._client.post(path, json=entity.for_create())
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
        # A model with no parent field is written at its own path, whatever parent_id says.
        has_parent = cls._parent_entity or cls._parent_id_field
        parent_id = (parent_id or self._extract_parent_id(entity)) if has_parent else None
        if has_parent and parent_id is None and cls._parent_id_field and entity.id is not None:
            # An update names the record, not its parent: read the parent id off the record.
            parent_id = await self._parent_of(cls, entity.id)
        path = write_path(
            cls._entity_type, "PATCH", parent_id=parent_id, parent_entity=cls._parent_entity
        )
        result = await self._client.patch(path, json=entity.for_update())
        item = result.get("item", result)
        return cls.model_validate(item)

    async def _parent_of(self, cls: type[AutotaskModel], entity_id: int) -> int | None:
        field = cls._parent_id_field
        assert field is not None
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
        await self._require_capability(entity_type, "canCreate")
        body = {k: v for k, v in fields.items() if k != "id"}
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
        await self._require_capability(entity_type, "canUpdate")
        await self._client.patch(path, json={**fields, "id": entity_id})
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
        await self.update(model_class.model_validate({**fields, "id": entity_id}), parent_id=parent_id)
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
        """Get field definitions (types, required, picklists)."""
        path = self._entity_path(entity_type)
        return await self._client.get(f"{path}/entityInformation/fields")

    async def resolve_picklist(
        self, entity_type: type[AutotaskModel] | str, field_name: str
    ) -> dict[int, str]:
        """Resolve a picklist field to {id: label} mapping.

        Uses the field info endpoint to find picklist values for the given field.
        """
        info = await self.field_info(entity_type)
        fields = info.get("fields", [])
        for f in fields:
            if f.get("name") == field_name:
                picklist_values = f.get("picklistValues", [])
                return {
                    int(pv["value"]): pv["label"]
                    for pv in picklist_values
                    if pv.get("value") is not None and pv.get("label") is not None
                }
        return {}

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
        """Build the API path for an entity type.

        For child entities with parent_id, builds the parent-child URL
        (e.g., Contracts/123/Services). Falls back to the flat entity path
        when parent_id is not provided (works for queries).
        """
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
