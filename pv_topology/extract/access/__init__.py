"""Deterministic access-table image and row helpers used before VLM policy."""

from __future__ import annotations

from typing import Any
from io import BytesIO

from PIL import Image

ACCESS_TILE_PIXELS = 1_400_000
ACCESS_TILE_MIN_HEIGHT = 480
ACCESS_TILE_OVERLAP = 0.12
ACCESS_TILE_LIMIT = 24


def access_image_slices(data: bytes, limit: int = ACCESS_TILE_LIMIT) -> list[bytes]:
    """Split a tall table image into overlapping vertical tiles for finer model detail."""
    with Image.open(BytesIO(data)) as image:
        image.load()
        width, height = image.size
        if width * height <= ACCESS_TILE_PIXELS:
            return [data]
        body = max(ACCESS_TILE_MIN_HEIGHT, int(ACCESS_TILE_PIXELS / max(width, 1)))
        while True:
            overlap = max(1, int(body * ACCESS_TILE_OVERLAP))
            step = max(1, body - overlap)
            starts = list(range(0, max(1, height - body + 1), step))
            if not starts or starts[-1] + body < height:
                starts.append(max(0, height - body))
            if len(starts) <= limit or body >= height:
                break
            body = min(height, int(body * 1.5))
        tiles = []
        for start in starts:
            tile = image.crop((0, start, width, min(height, start + body)))
            output = BytesIO()
            tile.save(output, format="PNG")
            tiles.append(output.getvalue())
        return tiles


def merge_access_tiles(access):
    """Join overlapping transcriptions without dropping repeated rows inside a table."""
    if "row_tiles" not in access:
        return access
    tiles = access["row_tiles"]
    if "rows" in access or not isinstance(tiles, list) or not tiles:
        raise ValueError("Use access.row_tiles with one non-empty row list per tile instead of access.rows")
    columns = access.get("columns")
    if columns is not None and (not isinstance(columns, list) or "string_id" not in columns):
        raise ValueError("Compact row tiles require a string_id column")
    rows: list[Any] = []
    for tile in tiles:
        if not isinstance(tile, list) or not tile:
            raise ValueError("Each access tile needs a non-empty row list")
        overlap = 0
        for n in range(1, min(len(rows), len(tile)) + 1):
            if rows[-n:] != tile[:n]:
                continue
            ids = []
            for row in tile[:n]:
                if isinstance(row, dict):
                    ids.append(row.get("string_id"))
                elif columns and isinstance(row, list) and len(row) == len(columns):
                    ids.append(row[columns.index("string_id")])
            if len(ids) == n and all(isinstance(key, str) and key.strip() for key in ids):
                overlap = n
        rows.extend(tile[overlap:])
    return {**{k: v for k, v in access.items() if k != "row_tiles"}, "rows": rows}


def native_access_conflict(rows: list[dict]) -> dict | None:
    assignments: dict[str, set[tuple]] = {}
    for row in rows:
        string_id = row.get("string_id")
        if not isinstance(string_id, str) or not string_id.strip():
            continue
        key = (row.get("group_id"), row.get("inverter_id"), row.get("mppt"), row.get("terminal"))
        assignments.setdefault(string_id.strip(), set()).add(key)
    conflicts = {string_id: values for string_id, values in assignments.items() if len(values) > 1}
    if not conflicts:
        return None
    sample = {string_id: [list(value) for value in sorted(values, key=str)]
              for string_id, values in sorted(conflicts.items())[:5]}
    return {"string_ids": len(assignments), "compound_strings": len(conflicts), "sample": sample}
