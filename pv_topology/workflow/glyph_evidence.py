"""Glyph review evidence loading from prepared region artifacts."""

from __future__ import annotations

import re
from pathlib import Path

from pv_topology.workspace import TaskStore

SAFE_REGION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def glyph_region(task_id: str, region_id: str, *, store: TaskStore):
    return _load_region(store.task_directory(task_id), region_id, store)


def _load_region(root, region_id, store):
    if not isinstance(region_id, str) or not SAFE_REGION_ID.fullmatch(region_id):
        raise ValueError("Use a region_id from region_results or issues, not a path.")
    directory = root / "regions" / region_id
    prepared_path = directory / "prepared.json"
    if not prepared_path.is_file():
        raise ValueError(f"Glyph evidence for {region_id!r} has not been produced.")
    prepared = store.read_json(prepared_path)
    region = next((item for item in prepared["regions"] if item.get("region_id") == region_id), None)
    if region is None:
        raise ValueError(f"Glyph evidence for {region_id!r} does not match the produced region.")
    return directory, prepared, region


def sheet_glyphs(sheets, glyphs, page):
    if len(sheets) == 1:
        return glyphs
    match = re.search(r"-(\d+)-(\d+)\.png$", sheets[page - 1])
    if match is None:
        raise ValueError("Glyph review sheet name does not contain its glyph range.")
    first, last = (int(value) for value in match.groups())
    if not 1 <= first <= last <= len(glyphs):
        raise ValueError("Glyph review sheet range is outside prepared glyphs.")
    return glyphs[first - 1:last]


def glyph_evidence(task_id: str, region_id: str, page, *, store: TaskStore):
    """Return the glyph-sheet index, or one sheet's metadata and PNG bytes."""
    return _sheet(*glyph_region(task_id, region_id, store=store), region_id, page)


def region_glyph_evidence(root: Path, region_id: str, page, *, store: TaskStore):
    return _sheet(*_load_region(root, region_id, store), region_id, page)


def _sheet(directory, prepared, region, region_id, page):
    sheets, glyphs = prepared["glyph_review_sheets"], prepared["glyphs"]
    if page is None:
        return {
            "region_id": region_id,
            "glyph_review_sheets": sheets,
            "pages": [{"page": index, "file": name,
                       "glyph_ids": [glyph["id"] for glyph in sheet_glyphs(sheets, glyphs, index)]}
                      for index, name in enumerate(sheets, 1)],
            "glyph_count": len(glyphs),
        }
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(sheets):
        raise ValueError(f"Use page in 1..{len(sheets)} for glyph review sheets.")
    sheet = sheets[page - 1]
    if Path(sheet).name != sheet or Path(sheet).suffix.lower() != ".png":
        raise ValueError("Prepared glyph review sheet is not a local PNG name.")
    image = (directory / sheet).resolve()
    if image.parent != directory.resolve() or not image.is_file():
        raise ValueError("Prepared glyph review sheet is missing or outside the region directory.")
    meta = {
        "region_id": region_id,
        "page": page,
        "file": sheet,
        "glyph_review_sheets": sheets,
        "glyphs": sheet_glyphs(sheets, glyphs, page),
        "source_page": region.get("page"),
        "bounds_pt": region.get("bounds_pt"),
    }
    return {"meta": meta, "image": image.read_bytes()}
