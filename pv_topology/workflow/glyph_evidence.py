"""Glyph review evidence loading, atlas binding and compact character mapping."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from pv_topology.workspace import TaskStore

SAFE_REGION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
UNREAD_GLYPH = "?"


class GlyphBindingError(ValueError):
    """Compact glyph characters cannot bind to the current ordered atlas."""


def glyph_atlas_id(prepared, region_id):
    """Identify the actual ordered atlas, including its source digest and sheet split."""
    glyphs = prepared.get("glyphs")
    sheets = prepared.get("glyph_review_sheets")
    if not isinstance(glyphs, list) or not glyphs or not isinstance(sheets, list) or not sheets:
        return None
    ids = []
    for entry in glyphs:
        glyph_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(glyph_id, str) or not glyph_id:
            raise ValueError("Glyph atlas entry is missing its id.")
        ids.append(glyph_id)
    if not all(isinstance(name, str) and name for name in sheets):
        raise ValueError("Glyph review sheets must be local file names.")
    source = prepared.get("source")
    digest = source.get("sha256") if isinstance(source, dict) else None
    raw = json.dumps([region_id, digest, sheets, ids], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _glyph_chars_entry(entry, region_id):
    if not isinstance(entry, dict) or set(entry) != {"atlas_id", "chars"}:
        raise ValueError(f"config.glyph_chars.{region_id} must be an object with atlas_id and chars.")
    atlas_id, chars = entry["atlas_id"], entry["chars"]
    if not isinstance(atlas_id, str) or not atlas_id:
        raise ValueError(f"config.glyph_chars.{region_id}.atlas_id must be a nonempty string.")
    if not isinstance(chars, str) or not chars:
        raise ValueError(
            f"config.glyph_chars.{region_id}.chars must be a nonempty string; use ? for unread glyphs.")
    if any(char.isspace() for char in chars):
        raise ValueError(
            f"config.glyph_chars.{region_id}.chars must contain one non-whitespace character per atlas glyph.")
    return atlas_id, chars


def validate_glyph_chars(config, *, regions=None):
    """Validate compact per-region glyph strings before any extraction writes."""
    if "glyph_chars" not in config:
        return
    value = config["glyph_chars"]
    if not isinstance(value, dict):
        raise ValueError("config.glyph_chars must be an object keyed by region_id.")
    allowed = None if regions is None else {
        region["region_id"] for region in regions if region.get("role") == "wiring"
    }
    for region_id, entry in value.items():
        if not isinstance(region_id, str) or not SAFE_REGION_ID.fullmatch(region_id):
            raise ValueError("config.glyph_chars keys must be safe region ids.")
        if allowed is not None and region_id not in allowed:
            raise ValueError(f"config.glyph_chars.{region_id} is not a planned wiring region.")
        _glyph_chars_entry(entry, region_id)


def resolve_glyph_chars(prepared, region_id, glyph_chars, glyph_map=None):
    """Bind ordered region characters to actual glyph IDs, reusing the existing glyph_map path."""
    base = {} if glyph_map is None else glyph_map
    if not isinstance(base, dict):
        raise ValueError("config.glyph_map must be an object.")
    if not isinstance(glyph_chars, dict):
        raise ValueError("config.glyph_chars must be an object keyed by region_id.")
    if region_id not in glyph_chars:
        return dict(base)
    try:
        atlas_id, chars = _glyph_chars_entry(glyph_chars[region_id], region_id)
    except ValueError as error:
        raise GlyphBindingError(str(error)) from error
    if not any(isinstance(region, dict) and region.get("region_id") == region_id
               for region in prepared.get("regions") or []):
        raise GlyphBindingError(f"{region_id}: prepared glyph atlas does not contain this region.")
    expected = glyph_atlas_id(prepared, region_id)
    if expected is None:
        raise GlyphBindingError(f"{region_id}: no glyph atlas is available to apply glyph_chars.")
    if atlas_id != expected:
        raise GlyphBindingError(
            f"{region_id}: glyph_chars atlas_id {atlas_id!r} does not match current atlas {expected}. "
            "Inspect this region's current glyph pages with read_artifact or trial_glyphs and resubmit its atlas_id.")
    glyphs = prepared["glyphs"]
    if len(chars) != len(glyphs):
        raise GlyphBindingError(
            f"{region_id}: glyph_chars.chars must have {len(glyphs)} characters in atlas order "
            f"(got {len(chars)}). Use one non-whitespace character per glyph; ? keeps a glyph unread.")
    resolved = dict(base)
    for entry, char in zip(glyphs, chars):
        if char == UNREAD_GLYPH:
            continue
        glyph_id = entry["id"]
        current = resolved.get(glyph_id)
        if current not in (None, "", UNREAD_GLYPH) and current != char:
            raise GlyphBindingError(
                f"{region_id}: glyph_chars conflicts with existing config.glyph_map for a glyph in this atlas.")
        resolved[glyph_id] = char
    return resolved


def resolve_glyph_map(prepared, region_id, config):
    """Resolve one region's compact characters against its actual prepared atlas."""
    base = config.get("glyph_map") or {}
    if not isinstance(base, dict):
        raise ValueError("config.glyph_map must be an object.")
    glyph_chars = config.get("glyph_chars") or {}
    if not isinstance(glyph_chars, dict):
        raise ValueError("config.glyph_chars must be an object keyed by region_id.")
    explicit = resolve_glyph_chars(prepared, region_id, glyph_chars, base)
    if region_id in glyph_chars:
        return explicit
    return {**prepared.get("automatic_glyphs", {}), **explicit}


def _region_glyph_ids(prepared, region_id):
    region = next((item for item in prepared.get("regions") or []
                   if isinstance(item, dict) and item.get("region_id") == region_id), None)
    if region is None:
        return set()
    found: set[str] = set()

    def add(values):
        if isinstance(values, list):
            found.update(value for value in values if isinstance(value, str) and value)

    for label in region.get("labels") or []:
        if isinstance(label, dict):
            add(label.get("glyphs"))
    wiring = region.get("raster_wiring")
    ports = wiring.get("ports") if isinstance(wiring, dict) else None
    for port in ports or []:
        if not isinstance(port, dict):
            continue
        for reading in port.get("readings") or []:
            if isinstance(reading, dict):
                add(reading.get("glyphs"))
    return found


def _glyph_is_read(character):
    return isinstance(character, str) and character.strip() not in ("", UNREAD_GLYPH)


def region_glyph_review(prepared, region_id, glyph_map):
    """Return one compact unread-glyph summary from the prepared atlas used by a measurement."""
    atlas_id = glyph_atlas_id(prepared, region_id)
    if atlas_id is None:
        return None
    used = _region_glyph_ids(prepared, region_id)
    if not used:
        return None
    glyphs = prepared["glyphs"]
    unread = [entry["id"] for entry in glyphs
              if entry["id"] in used and not _glyph_is_read(glyph_map.get(entry["id"]))]
    if not unread:
        return None
    return {
        "unread_glyphs": len(unread),
        "glyph_count": len(glyphs),
        "atlas_id": atlas_id,
        "pages": list(range(1, len(prepared["glyph_review_sheets"]) + 1)),
    }


def glyph_review_summary(reviews, *, trial_id=None):
    """Return concise per-region unread glyph review data and exact follow-up call syntax."""
    regions = {
        region_id: {
            "unread_glyphs": item["unread_glyphs"],
            "glyph_count": item["glyph_count"],
            "atlas_id": item["atlas_id"],
            "pages": list(item["pages"]),
        }
        for region_id, item in reviews.items()
        if isinstance(item, dict) and item.get("unread_glyphs")
    }
    if not regions:
        return None
    first_id, first = next(iter(regions.items()))
    sample = (f"{{'{first_id}': {{'atlas_id': '{first['atlas_id']}', "
              f"'chars': '<glyph_count characters in atlas order; ? unread>'}}}}")
    if trial_id is not None:
        inspect = f"trial_glyphs(trial_id='{trial_id}', region_id='{first_id}', page={first['pages'][0]})"
        submit = (f"trial_regions(region_ids=['{first_id}'], extraction_config={{**same_trial_config, "
                  f"'glyph_chars': {sample}}})")
    else:
        inspect = f"read_artifact(role='glyphs', region_id='{first_id}', page={first['pages'][0]})"
        submit = f"extract(extraction_config={{'glyph_chars': {sample}}})"
    summary = {
        "unread_glyphs": sum(item["unread_glyphs"] for item in regions.values()),
        "regions": regions,
        "inspect": inspect,
        "submit": submit,
        "note": ("Use one non-whitespace character per glyph in atlas order; ? keeps a glyph unread. "
                 "Repeat per region with its atlas_id. glyph_chars merges by region and {} clears it. "
                 "Agent tools use extraction_config; direct MCP uses config with the same glyph_chars "
                 "object and adds task_id."),
    }
    if trial_id is not None:
        summary["note"] += (" Keep the trial's measurement config when resubmitting; "
                            "the same glyph_chars field is accepted by extract(extraction_config=...) "
                            "or extract(config=...) to store the mapping.")
    return summary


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
    directory, prepared, region = glyph_region(task_id, region_id, store=store)
    return _sheet(directory, prepared, region, region_id, page)


def region_glyph_evidence(root: Path, region_id: str, page, *, store: TaskStore):
    directory, prepared, region = _load_region(root, region_id, store)
    return _sheet(directory, prepared, region, region_id, page)


def _sheet(directory, prepared, region, region_id, page):
    sheets, glyphs = prepared["glyph_review_sheets"], prepared["glyphs"]
    atlas_id = glyph_atlas_id(prepared, region_id)
    if page is None:
        result = {
            "region_id": region_id,
            "glyph_review_sheets": sheets,
            "pages": [{"page": index, "file": name,
                       "glyph_ids": [glyph["id"] for glyph in sheet_glyphs(sheets, glyphs, index)]}
                      for index, name in enumerate(sheets, 1)],
            "glyph_count": len(glyphs),
        }
        if atlas_id is not None:
            result["atlas_id"] = atlas_id
        return result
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
    if atlas_id is not None:
        meta.update(atlas_id=atlas_id, glyph_count=len(glyphs))
    return {"meta": meta, "image": image.read_bytes()}
