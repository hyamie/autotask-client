#!/usr/bin/env python3
"""Regenerate src/autotask/entity_paths.json from Autotask's published REST spec (Swagger 2.0).

The spec is public (no credentials). It lists every collection path, so it is the one source for
which entities take writes and, for a child entity, the parent and the path segment its write URL
uses (TicketChecklistItems is written at Tickets/{parentId}/ChecklistItems). Run it when Autotask
adds entities:

    python3 scripts/gen_entity_paths.py [--spec <downloaded swagger.json>]

Without --spec it downloads the spec from SPEC_URL. A spec that does not parse, or yields no
entities, fails loud and leaves the file untouched.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

SPEC_URL = "https://webservices14.autotask.net/ATServicesRest/swagger/docs/v1"
OUT = Path(__file__).resolve().parent.parent / "src" / "autotask" / "entity_paths.json"

TOP = re.compile(r"^/V1\.0/(?P<entity>[A-Za-z]+)$")
CHILD = re.compile(r"^/V1\.0/(?P<parent>[A-Za-z]+)/\{parentId\}/(?P<child>[A-Za-z]+)$")
# PUT is left out: nothing here sends it, and an Autotask PUT nulls every field it omits.
WRITE = ("post", "patch")


def entity_tag(op: dict) -> str | None:
    """The child collection's name, from its operation's tag: the spec tags child collections
    `<Name>Child` (TicketChecklistItemsChild), and the name is what is stored."""
    tags = op.get("tags") or []
    if not tags:
        return None
    tag = tags[0]
    return tag[: -len("Child")] if tag.endswith("Child") else tag


def build(spec: dict) -> dict:
    paths = spec.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SystemExit("spec has no paths")
    top: dict[str, list[str]] = {}
    children: dict[str, list[dict]] = {}
    for path, ops in paths.items():
        methods = sorted(m.upper() for m in ops if m in WRITE)
        if not methods:
            continue
        if m := TOP.match(path):
            top[m["entity"]] = methods
        elif m := CHILD.match(path):
            name = next((t for x in ops if x in WRITE and (t := entity_tag(ops[x]))), None)
            if not name:
                raise SystemExit(f"child path {path} has no tag naming its entity")
            children.setdefault(name, []).append(
                {"parent": m["parent"], "path": m["child"], "methods": methods}
            )
    if not top or not children:
        raise SystemExit(f"spec yielded {len(top)} top-level and {len(children)} child entities")
    for routes in children.values():
        routes.sort(key=lambda r: (r["parent"], r["path"]))
    return {
        "source": SPEC_URL,
        "spec_title": spec.get("info", {}).get("title"),
        "spec_version": spec.get("info", {}).get("version"),
        "top_level": dict(sorted(top.items())),
        "children": dict(sorted(children.items())),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", type=Path)
    args = ap.parse_args()
    if args.spec:
        raw = args.spec.read_text(encoding="utf-8")
    else:
        with urllib.request.urlopen(SPEC_URL, timeout=120) as resp:  # noqa: S310 - fixed https URL
            raw = resp.read().decode("utf-8")
    table = build(json.loads(raw))
    OUT.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    print(
        f"wrote {OUT}: {len(table['top_level'])} top-level, {len(table['children'])} child entities"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
