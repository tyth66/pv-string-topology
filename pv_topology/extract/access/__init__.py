"""Deterministic access-table image and row helpers used before VLM policy."""

from __future__ import annotations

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


def canonical_access_rows(rows: list[dict]) -> tuple:
    fields = ("group_id", "inverter_id", "mppt", "terminal", "string_id", "count", "blank", "reserved")
    records = []
    for row in rows:
        records.append(tuple("" if row.get(field) is None else str(row.get(field)).strip() for field in fields))
    return tuple(sorted(records))


def dedupe_tiled_access_rows(columns: list[str] | None, rows: list) -> list[dict]:
    """Drop adjacent duplicate non-blank rows introduced by overlapping tile borders."""
    items: list[dict] = []
    for row in rows:
        if isinstance(row, dict):
            items.append(dict(row))
        else:
            if columns is None:
                raise ValueError("tiled access rows need columns")
            items.append(dict(zip(columns, row)))
    fields = ("group_id", "inverter_id", "mppt", "terminal", "string_id", "count")
    result: list[dict] = []
    last_key = None
    for item in items:
        string_id = item.get("string_id")
        blank = (string_id is None or str(string_id).strip() == "") and not item.get("reserved")
        key = tuple(None if item.get(field) is None else str(item.get(field)).strip() for field in fields)
        if not blank and key == last_key:
            continue
        result.append(item)
        last_key = None if blank else key
    return result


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
