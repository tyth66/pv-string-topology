"""Glyph atlas evidence loading and consistent glyph-map task helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from pv_topology.automation.consistency import read_majority_sequence
from pv_topology.automation.prompts import GLYPH_SYSTEM, glyph_prompt
from pv_topology.automation.tasks import glyph_payload
from pv_topology.workspace import TaskStore


@dataclass(frozen=True)
class GlyphAtlasJob:
    region_id: str
    glyphs: list
    images: list[bytes]


def glyph_atlas_jobs(store: TaskStore, task_id: str, result: dict) -> list[GlyphAtlasJob]:
    """Load prepared glyph atlases for wiring regions that still need label decoding."""
    if not result.get("label_candidates"):
        return []
    jobs: list[GlyphAtlasJob] = []
    for region_id, record in (result.get("region_results") or {}).items():
        if not isinstance(record, dict) or record.get("role") != "wiring" or record.get("status") != "done":
            continue
        prepared_path = store.task_directory(task_id) / "regions" / region_id / "prepared.json"
        if not prepared_path.is_file():
            continue
        prepared = store.read_json(prepared_path)
        glyphs = prepared.get("glyphs") or []
        sheets = prepared.get("glyph_review_sheets") or []
        images = []
        for name in sheets:
            sheet = prepared_path.parent / name
            if not sheet.is_file():
                images = []
                break
            images.append(sheet.read_bytes())
        if glyphs and images:
            jobs.append(GlyphAtlasJob(region_id=region_id, glyphs=glyphs, images=images))
    return jobs


def read_glyph_map(ask: Callable[..., dict], glyphs: list, images: list[bytes]) -> tuple[dict[str, str] | None, int]:
    """Ask for one glyph mapping, confirm reads, and map glyph ids to characters."""
    ids = []
    for entry in glyphs:
        glyph_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(glyph_id, str) or not glyph_id:
            return None, 0
        ids.append(glyph_id)
    prompt = glyph_prompt(ids)
    chosen, reads = read_majority_sequence(
        lambda: glyph_payload(ask(system=GLYPH_SYSTEM, prompt=prompt, images=images), len(ids)),
        len(ids),
    )
    if chosen is None:
        return None, reads
    return dict(zip(ids, chosen, strict=True)), reads


def merge_glyph_maps(region_maps: dict[str, dict[str, str]]) -> tuple[dict[str, str], list[str]]:
    """Merge per-region glyph maps and drop conflicting glyph ids."""
    merged: dict[str, str] = {}
    conflicts: set[str] = set()
    for mapping in region_maps.values():
        for glyph_id, character in mapping.items():
            if glyph_id in merged and merged[glyph_id] != character:
                conflicts.add(glyph_id)
                continue
            merged[glyph_id] = character
    for glyph_id in conflicts:
        merged.pop(glyph_id, None)
    return merged, sorted(conflicts)
