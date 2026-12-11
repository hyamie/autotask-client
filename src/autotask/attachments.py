"""Download attachment bytes from Autotask's single-item child routes."""

from __future__ import annotations

import asyncio
import base64
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from autotask.client import AutotaskClient
from autotask.entity_paths import ChildRoute, route_under
from autotask.exceptions import AutotaskError, AutotaskNotFoundError

# A file name may hold 255 bytes; the rest is room for the attachment ID in front.
_MAX_NAME_LEN = 200


def attachment_route(parent_entity: str) -> ChildRoute:
    """Where Autotask's spec puts the attachments of `parent_entity`."""
    route = route_under(parent_entity, "Attachments")
    if route is None:
        raise AutotaskError(f"Autotask's spec has no attachments under {parent_entity!r}")
    return route


def _attachment_filename(item: dict[str, Any], attachment_id: int) -> str:
    """A safe name that starts with the ID: one ticket often holds several `image001.png`."""
    for field in ("fullPath", "title"):
        value = item.get(field)
        if isinstance(value, str):
            basename = value.replace("\\", "/").rsplit("/", 1)[-1]
            filename = re.sub(r"[^A-Za-z0-9._ -]", "", basename).rstrip(" .")
            if filename:
                return f"{attachment_id}-{filename[-_MAX_NAME_LEN:]}"
    return f"attachment-{attachment_id}"


def _save_attachment(
    item: dict[str, Any], parent_entity: str, parent_id: int, attachment_id: int
) -> dict[str, Any]:
    encoded = item.get("data")
    if encoded is None or encoded == "":
        raise AutotaskError("Attachment response has missing or empty data")
    if not isinstance(encoded, str):
        raise AutotaskError("Attachment response has invalid base64 data")
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise AutotaskError("Attachment response has invalid base64 data") from exc
    if not content:
        raise AutotaskError("Attachment response has missing or empty data")

    cache_dir = Path(os.environ.get("AUTOTASK_CACHE_DIR") or Path.home() / ".cache" / "autotask")
    cache_dir = cache_dir.expanduser().absolute()
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    attachments_dir = cache_dir / "attachments"
    directory = attachments_dir / f"{parent_entity}-{parent_id}"
    for private_dir in (attachments_dir, directory):
        private_dir.mkdir(mode=0o700, exist_ok=True)
        if private_dir.is_symlink():
            raise AutotaskError("Attachment cache directory must not be a symbolic link")
        private_dir.chmod(0o700)

    destination = directory / _attachment_filename(item, attachment_id)
    file = NamedTemporaryFile(dir=directory, delete=False)
    temporary_path = Path(file.name)
    try:
        with file:
            file.write(content)
        temporary_path.chmod(0o600)
        temporary_path.replace(destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    return {
        "path": str(destination),
        "bytes": len(content),
        "contentType": item.get("contentType"),
        "title": item.get("title"),
    }


async def download_attachment(
    client: AutotaskClient, route: ChildRoute, parent_id: int, attachment_id: int
) -> dict[str, Any]:
    """Fetch one attachment directly and save it to the local cache.

    Autotask answers this single-record read with a one-row `items` list, not the `item` object
    other entities use.
    """
    path = f"{route.parent}/{parent_id}/{route.path}/{attachment_id}"
    response = await client.get(path)
    for item in response.get("items") or []:
        if item.get("id") == attachment_id:
            # Decoding and writing megabytes must not hold up the other calls in flight.
            return await asyncio.to_thread(
                _save_attachment, item, route.parent, parent_id, attachment_id
            )
    raise AutotaskNotFoundError(f"Not found: {path}")
