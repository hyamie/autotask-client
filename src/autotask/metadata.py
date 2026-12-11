"""Cached field definitions from Autotask's entity information endpoint."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from difflib import get_close_matches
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


class EntityFields:
    """The original field information and a case-insensitive lookup by name."""

    def __init__(self, entity: str, response: dict[str, Any]) -> None:
        self.entity = entity
        self.response = response
        self.by_name: dict[str, dict[str, Any]] = {}
        fields = response.get("fields") if isinstance(response, dict) else None
        if not isinstance(fields, list):
            raise AutotaskError(f"{entity} entityInformation/fields returned no field list")
        for field in fields:
            name = field.get("name") if isinstance(field, dict) else None
            if not isinstance(name, str) or not name:
                raise AutotaskError(f"{entity} entityInformation/fields returned an unnamed field")
            self.by_name[name.casefold()] = field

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
                suggestions = [self.by_name[match]["name"] if match != "id" else "id"
                               for match in matches]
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
    """Cache one fields request per entity per 24 hours per machine.

    The cache is shared by processes using the same directory. Its default is
    ~/.cache/autotask/fields, and AUTOTASK_CACHE_DIR can supply a different directory.
    Failed requests and invalid responses are never cached.
    """

    def __init__(
        self,
        fetch: Callable[[str], Awaitable[dict[str, Any]]],
        cache_dir: Path | None = None,
    ) -> None:
        self._fetch = fetch
        if cache_dir is None:
            configured = os.environ.get("AUTOTASK_CACHE_DIR")
            cache_dir = Path(configured) if configured else Path.home() / ".cache/autotask/fields"
        self._cache_dir = cache_dir
        self._entries: dict[str, tuple[float, EntityFields]] = {}

    async def get(self, entity: str) -> EntityFields:
        entry = self._entries.get(entity)
        if entry is not None and _fresh(entry[0]):
            return entry[1]

        path = self._cache_dir / f"{quote(entity, safe='')}.json"
        self._cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The separate lock file has a stable inode while the cache entry is replaced.
        fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            await _lock(fd)
            entry = self._entries.get(entity)
            if entry is not None and _fresh(entry[0]):
                return entry[1]
            entry = self._read(entity, path)
            if entry is None:
                fields = EntityFields(entity, await self._fetch(entity))
                entry = (time(), fields)
                self._write(path, entry)
            self._entries[entity] = entry
            return entry[1]
        finally:
            os.close(fd)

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
    return 0 <= time() - fetched_at < _TTL_SECONDS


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
