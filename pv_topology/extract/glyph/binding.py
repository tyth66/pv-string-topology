"""Bind compact character mappings to the extracted glyph atlas."""

from __future__ import annotations

import hashlib
import json
import re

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
