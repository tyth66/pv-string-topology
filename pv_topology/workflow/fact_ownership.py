"""Independent no-table checks of drawing-string to inverter ownership.

The helpers in this module only consume observations made from the original
page.  They do not inspect a draft's basis text or accept an identifier prefix
without first establishing that the designation is printed on a typed symbol.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence
from unicodedata import normalize

from pv_topology.extract.glyph.recognition import boxed_groups, original_labels
from pv_topology.extract.pdf.inverter_symbols import inverter_symbols


Rect = tuple[float, float, float, float]
_STRING_CODE = re.compile(r"^(.+)-(\d+)$")
_PRINTED_TOKEN = re.compile(r"[A-Z0-9#()._-]+")
_INVERTER_TERMS = ("逆变器", "inverter")


@dataclass(frozen=True)
class EquipmentMark:
    """One typed equipment symbol positioned on an original page."""

    code: str
    bbox: Rect
    seqnos: tuple[int, ...]
    kind: str
    fill: tuple[float, ...] | None = None
    legend_bbox: Rect | None = None
    legend_seqnos: tuple[int, ...] = ()
    legend_pattern: str | None = None
    caption: str | None = None


@dataclass(frozen=True)
class PrintedString:
    """One complete string designation printed on an original page."""

    code: str
    bbox: Rect
    seqnos: tuple[int, ...] = ()
    source: str = "route"


@dataclass(frozen=True)
class PageOwnership:
    """Original-page equipment and string identifiers relevant to ownership."""

    unit_id: str
    page: int | None
    page_bbox: Rect | None
    symbols: tuple[EquipmentMark, ...]
    strings: tuple[PrintedString, ...]
    source_id: str | None = None
    origin_sha256: str | None = None
    duplicate_of: str | None = None
    available: bool = True


@dataclass(frozen=True)
class OwnershipVerdict:
    state: str
    reason: str
    subject_code: str
    inverter_code: str
    evidence: dict[str, Any]


def _norm(value: Any) -> str:
    return normalize("NFKC", str(value or "")).strip().upper()


def _rect(values: Sequence[Any]) -> Rect:
    x0, y0, x1, y1 = (float(value) for value in values)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _same_bbox(left: Rect, right: Rect, tolerance: float = 0.5) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(left, right, strict=True))


def _same_fill(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    left_values, right_values = tuple(left), tuple(right)
    return len(left_values) == len(right_values) and all(
        abs(float(a) - float(b)) <= 1e-6 for a, b in zip(left_values, right_values, strict=True)
    )


def _fill(values: Any) -> tuple[float, ...] | None:
    if values is None:
        return None
    return tuple(round(float(value), 6) for value in values)


def _inside(inner: Rect, outer: Rect, tolerance: float = 0.5) -> bool:
    return (outer[0] - tolerance <= inner[0] < inner[2] <= outer[2] + tolerance
            and outer[1] - tolerance <= inner[1] < inner[3] <= outer[3] + tolerance)


def _overlap_area(left: Rect, right: Rect) -> float:
    width = min(left[2], right[2]) - max(left[0], right[0])
    height = min(left[3], right[3]) - max(left[1], right[1])
    return max(0.0, width) * max(0.0, height)


def _semantic_caption(text: str) -> bool:
    folded = normalize("NFKC", text).casefold()
    return any(term in folded for term in _INVERTER_TERMS)


def _marker_seqnos(paths: Sequence[Mapping[str, Any]], index: int) -> tuple[int, ...]:
    return tuple(
        int(paths[position]["seqno"])
        for position in range(max(0, index - 3), min(len(paths), index + 1))
        if isinstance(paths[position].get("seqno"), int)
    )


def _boxed_match(code: str, pattern: str) -> bool:
    code, pattern = _norm(code), _norm(pattern)
    if len(code) != len(pattern):
        return False
    return all(
        (wanted == "*" and actual.isdigit()) or wanted == actual
        for actual, wanted in zip(code, pattern, strict=True)
    )


def _legend_caption(
    marker: Mapping[str, Any],
    legend_captions: Sequence[Mapping[str, Any]],
) -> str | None:
    bbox = _rect(marker["bbox"])
    for row in legend_captions:
        candidate = _rect(row["bbox"])
        text = str(row.get("text") or "")
        if _same_bbox(bbox, candidate) and _semantic_caption(text):
            return normalize("NFKC", text).strip()
    return None


def _legend_text_near_words(record: Mapping[str, Any], bbox: Rect) -> str | None:
    x0, y0, x1, y1 = bbox
    height = max(1.0, y1 - y0)
    nearby = []
    for word in record.get("words", ()):
        bounds = _rect(word["bbox_pt"])
        same_band = bounds[3] >= y0 - 0.4 * height and bounds[1] <= y1 + 0.4 * height
        adjacent = bounds[2] >= x0 - 8.0 * height and bounds[0] <= x1 + 8.0 * height
        if same_band and adjacent:
            nearby.append((float(word.get("line", (0, 0))[0]), bounds[0], str(word["text"])))
    text = "".join(value for _, _, value in sorted(nearby))
    return normalize("NFKC", text).strip() if _semantic_caption(text) else None


def _page_bbox(record: Mapping[str, Any]) -> Rect | None:
    bounds = record.get("display_bbox_pt")
    return _rect(bounds) if isinstance(bounds, (list, tuple)) and len(bounds) == 4 else None


def _canonical_string_code(value: Any) -> str:
    return _norm(value)


def observe_page_ownership(
    record: Mapping[str, Any],
    unit_id: str,
    page: int | None,
    *,
    routes: Sequence[Any] = (),
    ambiguous: Sequence[Any] = (),
    legend_captions: Sequence[Mapping[str, Any]] = (),
    source_id: str | None = None,
    origin_sha256: str | None = None,
    duplicate_of: str | None = None,
    available: bool = True,
) -> PageOwnership:
    """Derive typed equipment marks and printed strings from one page record."""
    paths = list(record.get("paths") or ())
    markers = list(boxed_groups(paths))
    wildcard = [mark for mark in markers if "*" in str(mark.get("code") or "")]
    concrete = [mark for mark in markers if "*" not in str(mark.get("code") or "")]

    typed_legends: list[dict[str, Any]] = []
    for mark in wildcard:
        index = int(mark["frame_index"])
        caption = _legend_caption(mark, legend_captions) or _legend_text_near_words(record, _rect(mark["bbox"]))
        layer = str(paths[index].get("layer") or "") if index < len(paths) else ""
        if caption is None and not _semantic_caption(layer):
            continue
        typed_legends.append(dict(
            pattern=_norm(mark["code"]),
            bbox=_rect(mark["bbox"]),
            seqnos=_marker_seqnos(paths, index),
            fill=_fill(mark.get("fill")),
            caption=caption or layer,
        ))

    symbols: list[EquipmentMark] = []
    for mark in concrete:
        index = int(mark["frame_index"])
        layer = str(paths[index].get("layer") or "") if index < len(paths) else ""
        legend = next(
            (
                item for item in typed_legends
                if _same_fill(mark.get("fill"), item["fill"]) and _boxed_match(mark["code"], item["pattern"])
            ),
            None,
        )
        if legend is None and not _semantic_caption(layer):
            continue
        symbols.append(EquipmentMark(
            code=_norm(mark["code"]),
            bbox=_rect(mark["bbox"]),
            seqnos=_marker_seqnos(paths, index),
            kind="boxed_inverter",
            fill=_fill(mark.get("fill")),
            legend_bbox=None if legend is None else legend["bbox"],
            legend_seqnos=() if legend is None else legend["seqnos"],
            legend_pattern=None if legend is None else legend["pattern"],
            caption=legend["caption"] if legend is not None else layer,
        ))

    for symbol in inverter_symbols(paths):
        reference = symbol["symbol_ref"]
        symbols.append(EquipmentMark(
            code=_norm(symbol["inverter_id"]),
            bbox=_rect(reference["bbox"]),
            seqnos=tuple(int(value) for value in reference.get("seqnos") or ()),
            kind="hatched_inverter",
            caption=str(symbol.get("caption") or ""),
        ))

    strings: list[PrintedString] = []
    for item in original_labels(dict(record)):
        strings.append(PrintedString(
            code=_canonical_string_code(item.get("code") or item.get("text")),
            bbox=_rect(item["bbox"]),
            seqnos=tuple(int(value) for value in item.get("seqnos") or ()),
            source="vector_label",
        ))

    for route in routes:
        code = _canonical_string_code(getattr(route, "code", ""))
        label = getattr(route, "label_bbox", None)
        if code and label is not None:
            strings.append(PrintedString(code=code, bbox=_rect(label), source="route_label"))
    for route in ambiguous:
        code = _canonical_string_code(getattr(route, "code", ""))
        if not code:
            continue
        labels = getattr(route, "label_bboxes", ())
        if labels:
            strings.extend(PrintedString(code=code, bbox=_rect(label), source="ambiguous_label") for label in labels)
        else:
            bbox = getattr(route, "bbox", None)
            if bbox is not None:
                strings.append(PrintedString(code=code, bbox=_rect(bbox), source="ambiguous_bbox"))

    for word in record.get("words", ()):
        text = _canonical_string_code(word.get("text"))
        if (not _PRINTED_TOKEN.fullmatch(text) or len(text) > 64
                or not any(character.isalpha() for character in text)
                or not any(character.isdigit() for character in text)
                or _semantic_caption(text)):
            continue
        strings.append(PrintedString(code=text, bbox=_rect(word["bbox_pt"]), source="native_word"))

    unique_symbols: list[EquipmentMark] = []
    for symbol in symbols:
        if not any(symbol.code == other.code and _same_bbox(symbol.bbox, other.bbox)
                   for other in unique_symbols):
            unique_symbols.append(symbol)

    unique_strings: list[PrintedString] = []
    for item in strings:
        if not item.code:
            continue
        if not any(item.code == other.code and _same_bbox(item.bbox, other.bbox)
                   for other in unique_strings):
            unique_strings.append(item)

    return PageOwnership(
        unit_id=unit_id,
        page=page,
        page_bbox=_page_bbox(record),
        symbols=tuple(unique_symbols),
        strings=tuple(unique_strings),
        source_id=source_id,
        origin_sha256=origin_sha256,
        duplicate_of=duplicate_of,
        available=available,
    )


def _caption_clusters(
    record: Mapping[str, Any],
    marker_bbox: Rect,
) -> list[Rect]:
    """Locate short horizontal runs of glyph-like filled paths beside a legend."""
    x0, y0, x1, y1 = marker_bbox
    height = max(1.0, y1 - y0)
    paths = []
    for path in record.get("paths", ()):
        if path.get("type") not in ("f", "fs") or len(path.get("bbox_pt") or ()) != 4:
            continue
        a, b, c, d = _rect(path["bbox_pt"])
        width, glyph_height = c - a, d - b
        if (not 0.08 * height <= width <= 1.1 * height
                or not 0.2 * height <= glyph_height <= height
                or not y0 - 0.15 * height <= (b + d) / 2 <= y1 + 0.15 * height):
            continue
        paths.append((a, b, c, d))

    def side_runs(right: bool) -> list[Rect]:
        if right:
            placed = sorted((p for p in paths if x1 < p[0] <= x1 + 6 * height), key=lambda p: p[0])
        else:
            placed = sorted((p for p in paths if x0 - 6 * height <= p[2] < x0), key=lambda p: p[0])
        runs: list[list[tuple[float, float, float, float]]] = []
        for path in placed:
            if (runs and path[0] - runs[-1][-1][2] <= 0.65 * height
                    and abs((path[1] + path[3]) - (runs[-1][0][1] + runs[-1][0][3])) <= 0.8 * height):
                runs[-1].append(path)
            else:
                runs.append([path])
        boxes = []
        for run in runs:
            if len(run) < 2:
                continue
            a = min(p[0] for p in run)
            b = min(p[1] for p in run)
            c = max(p[2] for p in run)
            d = max(p[3] for p in run)
            if c - a <= 8 * height:
                pad = 0.125 * height
                boxes.append((a - pad, b - pad, c + pad, d + pad))
        return boxes if right else list(reversed(boxes))

    return side_runs(True) + side_runs(False)


def legend_caption_observations(page: Any, record: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Read semantic captions adjacent to wildcard equipment legends on an original PDF page."""
    import pymupdf
    from pv_topology.extract.pdf.vector_titles import _read

    observed: list[dict[str, Any]] = []
    for mark in boxed_groups(record.get("paths") or ()):
        if "*" not in str(mark.get("code") or ""):
            continue
        marker_bbox = _rect(mark["bbox"])
        for candidate in _caption_clusters(record, marker_bbox):
            text = _read(page, pymupdf.Rect(candidate))
            if _semantic_caption(text) and len(text) <= 40:
                observed.append(dict(bbox=list(marker_bbox), text=normalize("NFKC", text).strip()))
                break
    return tuple(observed)


def _split_string_code(code: str) -> tuple[str, int] | None:
    match = _STRING_CODE.fullmatch(_norm(code))
    if match is None or int(match[2]) <= 0:
        return None
    return match[1], int(match[2])


def _page_key(page: PageOwnership) -> tuple[Any, ...]:
    if page.page is not None:
        if page.origin_sha256:
            return "origin", page.origin_sha256, page.page
        if page.source_id:
            return "source", page.source_id, page.page
        return "unit", page.unit_id, page.page
    return "unit", page.unit_id, page.page, page.page_bbox


def _location(unit_id: str, page: int | None, bbox: Rect, seqnos: Sequence[int] = ()) -> dict[str, Any]:
    return dict(
        unit_id=unit_id,
        page=page,
        bbox=list(bbox),
        seqnos=list(seqnos),
    )


def _unique_strings(items: Sequence[PrintedString]) -> list[PrintedString]:
    unique: list[PrintedString] = []
    for item in items:
        if not any(item.code == other.code and _same_bbox(item.bbox, other.bbox) for other in unique):
            unique.append(item)
    return unique


def verify_sheet_ownership(
    subject_code: str,
    inverter_code: str,
    pages: Sequence[PageOwnership],
) -> OwnershipVerdict:
    """Verify that printed device and string identifiers form one typed sheet chain."""
    subject = _norm(subject_code)
    claimed = _norm(inverter_code)
    base_evidence: dict[str, Any] = dict(
        subject_code=subject,
        claimed_inverter_code=claimed,
        locations=[],
        observations=[],
    )

    def verdict(state: str, reason: str, **extra: Any) -> OwnershipVerdict:
        evidence = dict(base_evidence, **extra)
        return OwnershipVerdict(state, reason, subject, claimed, evidence)

    parsed = _split_string_code(subject)
    if parsed is None:
        return verdict("insufficient", "structured_string_code_required")
    device_code, subject_number = parsed

    candidates = [page for page in pages if page.available and not page.duplicate_of]
    if not candidates:
        return verdict("insufficient", "original_page_unavailable")

    by_key: dict[tuple[Any, ...], list[PageOwnership]] = defaultdict(list)
    for page in candidates:
        by_key[_page_key(page)].append(page)
    selected_pages: list[PageOwnership] = []
    for group in by_key.values():
        # Multiple views of one original page are one observation, never extra proof.
        page = max(
            group,
            key=lambda item: (
                any(_canonical_string_code(entry.code) == subject for entry in item.strings),
                len(item.symbols) + len(item.strings),
            ),
        )
        selected_pages.append(page)

    occurrences = []
    for page in selected_pages:
        for item in page.strings:
            if _canonical_string_code(item.code) == subject:
                occurrences.append((page, item))
    if not occurrences:
        return verdict("insufficient", "subject_label_not_observed")
    occurrence_pages = {_page_key(page) for page, _ in occurrences}
    if len(occurrence_pages) > 1:
        return verdict(
            "insufficient",
            "cross_page_duplicate_string",
            observed_locations=[
                _location(page.unit_id, page.page, item.bbox, item.seqnos)
                for page, item in occurrences
            ],
        )
    subject_page, subject_item = occurrences[0]
    local_subjects = _unique_strings([item for page, item in occurrences if page is subject_page])
    if len(local_subjects) != 1:
        return verdict(
            "insufficient",
            "duplicate_string_label",
            observed_locations=[
                _location(subject_page.unit_id, subject_page.page, item.bbox, item.seqnos)
                for item in local_subjects
            ],
        )
    subject_item = local_subjects[0]

    all_marks: list[tuple[PageOwnership, EquipmentMark]] = []
    for page in selected_pages:
        local: list[EquipmentMark] = []
        for mark in page.symbols:
            if _norm(mark.code) == device_code and not any(_same_bbox(mark.bbox, other.bbox) for other in local):
                local.append(mark)
        all_marks.extend((page, mark) for mark in local)
    if not all_marks:
        return verdict("insufficient", "typed_device_symbol_missing")
    if len(all_marks) != 1:
        return verdict(
            "insufficient",
            "duplicate_device_symbol",
            observed_locations=[
                _location(page.unit_id, page.page, mark.bbox, mark.seqnos)
                for page, mark in all_marks
            ],
        )
    symbol_page, mark = all_marks[0]
    if symbol_page is not subject_page:
        return verdict("insufficient", "cross_page_symbol_without_bridge")

    if subject_page.page_bbox is not None and not _inside(mark.bbox, subject_page.page_bbox):
        return verdict("insufficient", "symbol_outside_original_page")
    if subject_page.page_bbox is not None and not _inside(subject_item.bbox, subject_page.page_bbox):
        return verdict("insufficient", "label_outside_original_page")

    co_located = []
    for other in subject_page.symbols:
        if _norm(other.code) == device_code or _same_bbox(other.bbox, mark.bbox):
            continue
        smaller = min(
            max(0.0, mark.bbox[2] - mark.bbox[0]) * max(0.0, mark.bbox[3] - mark.bbox[1]),
            max(0.0, other.bbox[2] - other.bbox[0]) * max(0.0, other.bbox[3] - other.bbox[1]),
        )
        if smaller > 0 and _overlap_area(mark.bbox, other.bbox) >= 0.5 * smaller:
            co_located.append(other)
    if co_located:
        return verdict(
            "insufficient",
            "co_located_device_symbols",
            observed_locations=[
                _location(subject_page.unit_id, subject_page.page, other.bbox, other.seqnos)
                for other in (mark, *co_located)
            ],
        )

    page_device_strings = {
        _page_key(page): _unique_strings([
            item for item in page.strings
            if (parsed_item := _split_string_code(item.code)) is not None and parsed_item[0] == device_code
        ])
        for page in selected_pages
    }
    other_page_strings = [
        (page, item) for page in selected_pages if page is not subject_page
        for item in page_device_strings[_page_key(page)]
    ]
    if other_page_strings:
        return verdict(
            "insufficient",
            "cross_page_string_series",
            observed_locations=[
                _location(page.unit_id, page.page, item.bbox, item.seqnos)
                for page, item in other_page_strings
            ],
        )

    device_strings = _unique_strings([
        item for item in subject_page.strings
        if (parsed_item := _split_string_code(item.code)) is not None and parsed_item[0] == device_code
    ])
    by_number: dict[int, list[PrintedString]] = defaultdict(list)
    for item in device_strings:
        parsed_item = _split_string_code(item.code)
        if parsed_item is not None:
            by_number[parsed_item[1]].append(item)
    duplicates = [item for items in by_number.values() if len(items) > 1 for item in items]
    if duplicates:
        return verdict(
            "insufficient",
            "duplicate_string_label",
            observed_locations=[
                _location(subject_page.unit_id, subject_page.page, item.bbox, item.seqnos)
                for item in duplicates
            ],
        )
    ordinals = sorted(by_number)
    if not ordinals or ordinals != list(range(1, len(ordinals) + 1)) or subject_number not in by_number:
        return verdict(
            "insufficient",
            "non_contiguous_string_sequence",
            observed_numbers=ordinals,
            observed_locations=[
                _location(subject_page.unit_id, subject_page.page, item.bbox, item.seqnos)
                for item in device_strings
            ],
        )

    locations = [
        _location(subject_page.unit_id, subject_page.page, subject_item.bbox, subject_item.seqnos),
        _location(subject_page.unit_id, subject_page.page, mark.bbox, mark.seqnos),
    ]
    if mark.legend_bbox is not None:
        locations.append(_location(
            subject_page.unit_id, subject_page.page, mark.legend_bbox, mark.legend_seqnos
        ))
    base_evidence["locations"] = locations
    evidence = dict(
        subject={
            "code": subject,
            "location": locations[0],
        },
        inverter={
            "code": mark.code,
            "kind": mark.kind,
            "location": locations[1],
            "legend": None if mark.legend_bbox is None else {
                "pattern": mark.legend_pattern,
                "caption": mark.caption,
                "location": locations[2],
            },
            "caption": mark.caption,
        },
        sequence=[f"{device_code}-{number}" for number in ordinals],
    )
    if claimed != device_code:
        return verdict("contradicted", "inverter_code_mismatch", **evidence)
    return verdict("supported", "typed_symbol_and_contiguous_labels", **evidence)


__all__ = [
    "EquipmentMark",
    "OwnershipVerdict",
    "PageOwnership",
    "PrintedString",
    "observe_page_ownership",
    "legend_caption_observations",
    "verify_sheet_ownership",
]
