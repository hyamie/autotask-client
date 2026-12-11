"""Cached field definitions from Autotask's entity information endpoint."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from difflib import get_close_matches
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Any
from urllib.parse import quote

from autotask.exceptions import AutotaskError, AutotaskFieldError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_TTL_SECONDS = 24 * 60 * 60
_logger = logging.getLogger(__name__)


class EntityFields:
    """The original field information and a case-insensitive lookup by name."""

    def __init__(self, entity: str, response: dict[str, Any]) -> None:
        self.entity = entity
        self.response = response
        self.by_name: dict[str, dict[str, Any]] = {}
        self.picklist_labels: dict[str, dict[str, str]] = {}
        fields = response.get("fields") if isinstance(response, dict) else None
        if not isinstance(fields, list):
            raise AutotaskError(f"{entity} entityInformation/fields returned no field list")
        if not fields:
            raise AutotaskError(f"{entity} entityInformation/fields returned an empty field list")
        for field in fields:
            name = field.get("name") if isinstance(field, dict) else None
            if not isinstance(name, str) or not name:
                raise AutotaskError(f"{entity} entityInformation/fields returned an unnamed field")
            key = name.casefold()
            self.by_name[key] = field
            if field.get("isPickList") is True and key != "userdefinedfields":
                self.picklist_labels[key] = {
                    str(value["value"]): value["label"]
                    for value in field.get("picklistValues") or ()
                    if isinstance(value, dict)
                    and value.get("value") is not None
                    and isinstance(value.get("label"), str)
                }

    def inline_labels(self, row: dict[str, Any]) -> dict[str, str | None]:
        """Look up labels for picklist fields present in an API row."""
        labels = {}
        for name, value in row.items():
            key = name.casefold()
            if value is not None and key in self.picklist_labels:
                labels[f"{self.by_name[key]['name']}_label"] = self.picklist_labels[key].get(
                    str(value)
                )
        return labels

    def canonical_names(
        self, names: Iterable[str], *, filter_names: Iterable[str] = ()
    ) -> dict[str, str]:
        """Resolve names together and report every invalid field in the request."""
        filter_names = tuple(filter_names)
        filtered = set(filter_names)
        canonical: dict[str, str] = {}
        problems = []
        for name in dict.fromkeys((*filter_names, *names)):
            key = name.casefold()
            if key == "id":
                canonical[name] = "id"
            elif (field := self.by_name.get(key)) is None:
                matches = get_close_matches(key, self.by_name.keys() | {"id"}, n=3)
                suggestions = [
                    self.by_name[match]["name"] if match != "id" else "id" for match in matches
                ]
                problem = f"Unknown field {name!r}."
                if suggestions:
                    problem += f" Close matches are {', '.join(suggestions)}."
                problems.append(problem)
            elif name in filtered and field.get("isQueryable") is False:
                problems.append(f"Field {field['name']!r} is not queryable.")
            else:
                canonical[name] = field["name"]
        if problems:
            raise AutotaskFieldError(f"{self.entity} field validation failed. {' '.join(problems)}")
        return canonical


class FieldCatalog:
    """Cache an identity's field definitions for up to 24 hours.

    Processes with the same connected identity share a disk cache under
    ~/.cache/autotask/fields by default. Set AUTOTASK_CACHE_DIR to use a different
    directory. Without an identity or a usable cache directory, cache in memory.
    """

    def __init__(
        self,
        fetch: Callable[[str], Awaitable[dict[str, Any]]],
        cache_dir: Path | None = None,
        *,
        identity: Callable[[], tuple[str | None, str]] | None = None,
    ) -> None:
        self._fetch = fetch
        if cache_dir is None:
            configured = os.environ.get("AUTOTASK_CACHE_DIR")
            cache_dir = Path(configured) if configured else Path.home() / ".cache/autotask/fields"
        self._cache_dir = cache_dir
        self._identity = identity
        self._identity_dir: Path | None = None
        self._entries: dict[str, tuple[float, EntityFields]] = {}

    def _cache_path(self, entity: str) -> Path | None:
        if self._identity_dir is None and self._identity is not None:
            base_url, username = self._identity()
            if isinstance(base_url, str) and base_url and isinstance(username, str) and username:
                identity_key = sha256(f"{base_url}\0{username}".encode()).hexdigest()[:16]
                self._identity_dir = self._cache_dir / identity_key
        if self._identity_dir is None:
            return None
        return self._identity_dir / f"{quote(entity, safe='')}.json"

    async def get(self, entity: str) -> EntityFields:
        entry = self._entries.get(entity)
        if entry is not None and _fresh(entry[0]):
            return entry[1]

        path = self._cache_path(entity)
        entry = None
        fd = None
        try:
            try:
                if path is not None:
                    self._cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    # The separate lock file has a stable inode while the cache entry is replaced.
                    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
                    await _lock(fd)
                    entry = self._entries.get(entity)
                    if entry is not None and _fresh(entry[0]):
                        return entry[1]
                    entry = self._read(entity, path)
            except OSError as error:
                _logger.warning("Could not read the field cache for %s: %s", entity, error)
                entry = None
                path = None
            if entry is None:
                fields = EntityFields(entity, await self._fetch(entity))
                entry = (time(), fields)
                if path is not None:
                    try:
                        self._write(path, entry)
                    except OSError as error:
                        _logger.warning("Could not write the field cache for %s: %s", entity, error)
            self._entries[entity] = entry
            return entry[1]
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError as error:
                    _logger.warning("Could not close the field cache lock for %s: %s", entity, error)

    @staticmethod
    def _read(entity: str, path: Path) -> tuple[float, EntityFields] | None:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = entry["fetched_at"]
            if isinstance(fetched_at, (int, float)) and _fresh(fetched_at):
                return fetched_at, EntityFields(entity, entry["response"])
        except (FileNotFoundError, ValueError, KeyError, TypeError, AutotaskError):
            # Missing, corrupt and invalid entries are cache misses.
            pass
        return None

    @staticmethod
    def _write(path: Path, entry: tuple[float, EntityFields]) -> None:
        fetched_at, fields = entry
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as handle:
                temporary_path = Path(handle.name)
                json.dump({"fetched_at": fetched_at, "response": fields.response}, handle)
            temporary_path.replace(path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _fresh(fetched_at: float) -> bool:
    now = time()
    return now - _TTL_SECONDS < fetched_at <= now


async def _lock(fd: int) -> None:
    while True:
        try:
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            await asyncio.sleep(0.05)
