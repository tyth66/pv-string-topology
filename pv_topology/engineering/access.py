"""Direct observations and table-location helpers for PDF access sheets."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeGuard
from unicodedata import normalize

import pymupdf

from pv_topology.extract.access.pdf_tables import access_page, native_access_search
from pv_topology.extract.semantics import (
    SemanticProfile,
    compact_text,
    header_field,
    is_count_value,
    is_device_value,
    is_mppt_value,
    is_named_mppt_value,
    is_string_label,
    is_terminal_value,
    resolve_profile,
)
from pv_topology.extract.sources import pdf_page


@dataclass(frozen=True)
class Row:
    """One complete printed access-table row in PDF display coordinates.

    ``order_status`` is ``supported`` only for a unique complete terminal grid,
    ``conflict`` for contradictory physical evidence, and ``not_checked`` when
    evidence is incomplete or unlinked. ``order_scope`` lists every
    ``(unit_id, page, bbox)`` table region inspected for the order, and
    ``order_issues`` carries stable reasons that prevented confirmation.
    """

    inverter: str
    code: str
    mppt: str
    terminal: str
    count: int | None
    order: int | None
    bbox: tuple[float, float, float, float]
    unit_id: str | None = field(default=None, compare=False)
    page: int | None = field(default=None, compare=False)
    order_status: OrderStatus = field(default="not_checked", compare=False)
    order_scope: tuple[tuple[str | None, int | None, tuple[float, float, float, float]], ...] = field(
        default=(), compare=False
    )
    order_issues: tuple[str, ...] = field(default=(), compare=False)


OrderStatus = Literal["supported", "conflict", "not_checked"]


@dataclass(frozen=True)
class Detection:
    """Strong evidence that a page region contains an access table.

    The result is advisory input for scope and adjudication. ``missing`` records
    required header or terminal-cell evidence that prevented a complete observation.
    """

    inverter: str | None
    bbox: tuple[float, float, float, float]
    signals: tuple[str, ...]
    missing: tuple[str, ...]
    rows: int


_CONTINUATION_MARKERS = (
    "续表", "接上页", "承上页", "续上页", "续前页", "接前页", "(续)",
    "continued", "continuation", "cont'd", "cont’d",
)


def locate_terminal_marker(
    words: Iterable[tuple[str, Any]],
    terminal: str,
    refs: Iterable[Mapping[str, Any]],
    *,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> tuple[tuple[float, float], str, tuple[int, str]]:
    """Locate a terminal cell, its printed header, and the aligned string marker.

    ``words`` uses the ``(text, Rect)`` pairs returned by the PDF reader and ``refs``
    contains the evidence records whose bboxes identify the terminal text. The return
    shape matches the former private access-evidence helper.
    """

    profile = resolve_profile(semantics)
    word_list = list(words)
    boxes = {tuple(ref["bbox"]): ref["uid"] for ref in refs}
    matches = [(box, boxes[tuple(box)]) for text, box in word_list
               if text == terminal and tuple(box) in boxes]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous original terminal")
    box, ref = matches[0]
    x = (box.x0 + box.x1) / 2
    y = (box.y0 + box.y1) / 2
    headers = [r for text, r in word_list
               if header_field(text, profile) == "terminal"
               and r.x1 < x and r.y0 < y < r.y1]
    if len(headers) != 1:
        raise ValueError("Missing or ambiguous terminal row")
    labels = [r for text, r in word_list
              if header_field(text, profile) == "string"
              and headers[0].x0 < (r.x0 + r.x1) / 2 < headers[0].x1
              and y < r.y0 < y + 3 * box.height]
    if len(labels) != 1:
        raise ValueError("Missing or ambiguous string row")
    cy = (labels[0].y0 + labels[0].y1) / 2
    marks = [(i, text) for i, (text, r) in enumerate(word_list)
             if r.y0 < cy < r.y1 and abs((r.x0 + r.x1) / 2 - x) < box.height]
    if len(marks) != 1:
        raise ValueError("Missing or ambiguous original string marker")
    return (headers[0].y0, x), ref, marks[0]


def _valid_bbox(value: Any) -> TypeGuard[Sequence[float]]:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 4
        and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
        and value[0] < value[2]
        and value[1] < value[3]
    )


def _row_bbox(row: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    boxes = []
    for key in ("mppt_source_ref", "terminal_source_ref", "source_ref", "count_source_ref"):
        ref = row.get(key)
        if isinstance(ref, Mapping) and _valid_bbox(ref.get("bbox")):
            boxes.append(ref["bbox"])
    if not boxes:
        return None
    return (
        float(min(box[0] for box in boxes)),
        float(min(box[1] for box in boxes)),
        float(max(box[2] for box in boxes)),
        float(max(box[3] for box in boxes)),
    )


def _is_continuation(words: Iterable[Mapping[str, Any]]) -> bool:
    for word in words:
        value = normalize("NFKC", str(word.get("text", ""))).casefold()
        compact = compact_text(value)
        if any(marker in compact for marker in _CONTINUATION_MARKERS):
            return True
        if "(续)" in value:
            return True
    return False


def _bbox_union(boxes: Iterable[Sequence[float]]) -> tuple[float, float, float, float] | None:
    values = [box for box in boxes if _valid_bbox(box)]
    if not values:
        return None
    return (
        float(min(box[0] for box in values)),
        float(min(box[1] for box in values)),
        float(max(box[2] for box in values)),
        float(max(box[3] for box in values)),
    )


def _title_words(words: list[Mapping[str, Any]], profile: SemanticProfile) -> set[int]:
    aliases = [compact_text(alias) for alias in profile.access_titles]
    lines: dict[int, list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)
    for index, word in enumerate(words):
        lines[round(word["bbox_pt"][1])].append((index, word))
    matched: set[int] = set()
    for entries in lines.values():
        ordered = sorted(entries, key=lambda item: item[1]["bbox_pt"][0])
        line = "".join(compact_text(str(word.get("text", ""))) for _, word in ordered)
        if any(alias and alias in line for alias in aliases):
            matched.update(index for index, _ in ordered)
    return matched


def _inverter_value(words: list[Mapping[str, Any]], headings: list[Mapping[str, Any]],
                    profile: SemanticProfile) -> str | None:
    if len(headings) != 1:
        return None
    heading = headings[0]
    left, _, right, bottom = heading["bbox_pt"]
    candidates = [
        word["text"]
        for word in words
        if word["bbox_pt"][1] > bottom
        and left < (word["bbox_pt"][0] + word["bbox_pt"][2]) / 2 < right
        and header_field(word["text"], profile) is None
        and is_device_value(word["text"], profile)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _detect_region(record: Mapping[str, Any], *,
                   semantics: SemanticProfile | Mapping[str, Any] | None = None) -> Detection | None:
    profile = resolve_profile(semantics)
    words = list(record["words"])
    if not words:
        return None
    title_indices = _title_words(words, profile)
    headers = {}
    header_indices: set[int] = set()
    for index, word in enumerate(words):
        field = header_field(str(word.get("text", "")), profile)
        if field is None:
            continue
        headers[field] = word["text"]
        header_indices.add(index)
    heading_words = [word for word in words if header_field(str(word.get("text", "")), profile) == "inverter"]
    mppt_values = [index for index, word in enumerate(words)
                   if header_field(str(word.get("text", "")), profile) != "mppt"
                   and is_named_mppt_value(str(word.get("text", "")), profile)]

    def aligned_values(field: str, predicate: Callable[[str], bool]) -> list[int]:
        headers_for_field = [word for word in words if header_field(str(word.get("text", "")), profile) == field]
        if not headers_for_field:
            return []
        result = []
        for index, word in enumerate(words):
            if index in header_indices or not predicate(str(word.get("text", ""))):
                continue
            center = (word["bbox_pt"][1] + word["bbox_pt"][3]) / 2
            if any(abs(center - (header["bbox_pt"][1] + header["bbox_pt"][3]) / 2)
                   <= max(header["bbox_pt"][3] - header["bbox_pt"][1], 1.0) / 2
                   for header in headers_for_field):
                result.append(index)
        return result

    terminal_values = aligned_values("terminal", lambda text: is_terminal_value(text, profile))
    string_values = aligned_values("string", lambda text: is_string_label(text, profile))
    count_values = aligned_values("count", lambda text: is_count_value(text, profile))
    grid_dividers = [path for path in record.get("paths", ())
                     if _valid_bbox(path.get("bbox_pt"))
                     and path["bbox_pt"][2] - path["bbox_pt"][0] < 1.0
                     and path["bbox_pt"][3] - path["bbox_pt"][1]
                     > 3 * (path["bbox_pt"][2] - path["bbox_pt"][0])]

    specific_headers = {"mppt", "terminal", "string", "count"} & set(headers)
    if title_indices and not specific_headers and not mppt_values:
        text = compact_text("".join(word["text"] for word in words))
        if all(marker in text for marker in ("图纸目录", "图号", "图名")):
            # A table of contents lists the sheet title in its own ruled grid.
            return None
    signals = []
    if title_indices:
        signals.append("access_title")
    signals.extend(f"header:{field}" for field in ("inverter", "mppt", "terminal", "string", "count")
                   if field in headers)
    if mppt_values:
        signals.append("mppt_values")
    if terminal_values:
        signals.append("terminal_values")
    if string_values:
        signals.append("string_values")
    if count_values:
        signals.append("count_values")
    if len(grid_dividers) >= 2:
        signals.append("grid_dividers")

    strong = (
        ("access_title" in signals and (bool(specific_headers) or len(grid_dividers) >= 2))
        or len(specific_headers) >= 2
        or ("mppt" in headers and (bool(mppt_values) or len(grid_dividers) >= 2)
            and ("terminal" in headers or bool(terminal_values) or "string" in headers))
    )
    if not strong:
        return None

    signal_indices = set(title_indices) | header_indices | set(mppt_values) | set(terminal_values)
    signal_indices.update(string_values)
    signal_indices.update(count_values)
    bbox = _bbox_union(words[index]["bbox_pt"] for index in signal_indices)
    if bbox is None:
        return None
    missing = []
    for field in ("inverter", "mppt", "terminal", "string"):
        if field not in headers:
            missing.append(f"header:{field}")
    if "terminal" in headers and not terminal_values:
        missing.append("terminal_values")
    if "mppt" in headers and not any(header_field(str(words[index].get("text", "")), profile) is None
                                     and is_mppt_value(str(words[index].get("text", "")), profile)
                                     for index in range(len(words))):
        missing.append("mppt_values")

    rows = observe_record(record, semantics=profile)
    inverter = rows[0].inverter if rows else _inverter_value(words, heading_words, profile)
    return Detection(
        inverter=inverter,
        bbox=bbox,
        signals=tuple(signals),
        missing=tuple(missing),
        rows=len(rows),
    )


def _heading_groups(words: list[Mapping[str, Any]], profile: SemanticProfile) -> list[list[Mapping[str, Any]]]:
    headings = [word for word in words if header_field(str(word["text"]), profile) == "inverter"]
    groups: list[list[Mapping[str, Any]]] = []
    for heading in sorted(headings, key=lambda word: (word["bbox_pt"][1], word["bbox_pt"][0])):
        bbox = heading["bbox_pt"]
        if groups:
            previous = groups[-1][0]["bbox_pt"]
            height = max(1.0, min(bbox[3] - bbox[1], previous[3] - previous[1]))
            if abs(bbox[1] - previous[1]) <= height / 2:
                groups[-1].append(heading)
                continue
        groups.append([heading])
    return groups


def _block_record(record: Mapping[str, Any], top: float, bottom: float) -> dict[str, Any]:
    width = record["display_bbox_pt"]

    def center_y(word: Mapping[str, Any]) -> float:
        bbox = word["bbox_pt"]
        return (bbox[1] + bbox[3]) / 2

    words = [word for word in record["words"] if top <= center_y(word) <= bottom]
    paths = [path for path in record["paths"]
             if path["bbox_pt"][3] >= top and path["bbox_pt"][1] <= bottom]
    return {
        **record,
        "display_bbox_pt": [width[0], top, width[2], bottom],
        "words": words,
        "paths": paths,
    }


def _header_set(words: Iterable[Mapping[str, Any]], profile: SemanticProfile) -> frozenset[str]:
    return frozenset(
        name for word in words
        if (name := header_field(str(word.get("text", "")), profile)) is not None
    )


def _crop_record(record: Mapping[str, Any], bounds: Sequence[float]) -> dict[str, Any]:
    x0, y0, x1, y1 = bounds

    def covered(bbox: Sequence[float]) -> bool:
        return x0 <= (bbox[0] + bbox[2]) / 2 <= x1 and y0 <= (bbox[1] + bbox[3]) / 2 <= y1

    def overlaps(bbox: Sequence[float]) -> bool:
        return not (bbox[2] < x0 or x1 < bbox[0] or bbox[3] < y0 or y1 < bbox[1])

    return {
        **record,
        "display_bbox_pt": [float(value) for value in bounds],
        "words": [word for word in record.get("words", ()) if covered(word["bbox_pt"])],
        "paths": [path for path in record.get("paths", ()) if overlaps(path["bbox_pt"])],
    }


_ORDER_CONFLICT_ISSUES = frozenset({
    "duplicate_terminal_number",
    "duplicate_terminal_cell",
    "duplicate_mppt_parent",
    "multiple_blocks_same_page",
    "continuation_order_conflict",
    "continuation_origin_ambiguous",
    "used_terminal_multiple_rows",
    "row_terminal_unmapped",
})


def _order_status(issues: Sequence[str], orders: Sequence[int | None]) -> OrderStatus:
    if issues:
        return "conflict" if _ORDER_CONFLICT_ISSUES.intersection(issues) else "not_checked"
    return "supported" if orders and all(order is not None for order in orders) else "not_checked"


def _assign_orders_detailed(
    rows: list[Mapping[str, Any]],
    terminals: list[Mapping[str, Any]],
    mppt_inventory: list[Mapping[str, Any]],
) -> tuple[list[int | None], tuple[str, ...]]:
    """Resolve ranks only from one complete explicit physical terminal grid."""

    orders: list[int | None] = [None] * len(rows)
    issues: list[str] = []
    mppt_headers = [item for item in mppt_inventory
                    if isinstance(item.get("mppt"), str) and item["mppt"]]
    mppt_values = {item["mppt"] for item in mppt_headers}
    if not mppt_values:
        issues.append("missing_mppt_inventory")
    elif len(mppt_values) != len(mppt_headers):
        issues.append("duplicate_mppt_parent")

    slots: list[dict[str, Any]] = []
    seen_cells: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for item in terminals:
        ref = item.get("source_ref")
        bbox = ref.get("bbox") if isinstance(ref, Mapping) else None
        mppt = item.get("mppt")
        if not _valid_bbox(bbox) or not isinstance(mppt, str) or not mppt:
            issues.append("missing_terminal_inventory")
            continue
        cell_key = (item.get("_unit_id"), item.get("_page"), tuple(float(value) for value in bbox))
        previous = seen_cells.get(cell_key)
        if previous is not None:
            issues.append("duplicate_terminal_cell")
            continue
        seen_cells[cell_key] = item
        slots.append({"bbox": tuple(float(value) for value in bbox), "item": item})
    if not slots:
        issues.append("missing_terminal_inventory")
        return orders, tuple(dict.fromkeys(issues))

    slot_mppts = {slot["item"]["mppt"] for slot in slots}
    if slot_mppts != mppt_values:
        issues.append("mppt_parent_unresolved")

    exact: dict[tuple[Any, ...], list[int]] = defaultdict(list)
    for index, slot in enumerate(slots):
        item = slot["item"]
        unit_id, page = item.get("_unit_id"), item.get("_page")
        terminal = item.get("terminal")
        if isinstance(terminal, str) and terminal:
            exact[(unit_id, page, item["mppt"], terminal, slot["bbox"])].append(index)

    matched: dict[int, list[int]] = defaultdict(list)
    for row_index, row in enumerate(rows):
        ref = row.get("terminal_source_ref")
        bbox = ref.get("bbox") if isinstance(ref, Mapping) else None
        mppt, terminal = row.get("mppt"), row.get("terminal")
        if not isinstance(mppt, str) or not mppt or not isinstance(terminal, str) or not terminal:
            issues.append("row_terminal_unmapped")
            continue
        unit_id, page = row.get("_unit_id"), row.get("_page")
        owners = exact.get((unit_id, page, mppt, terminal, tuple(bbox)), []) if _valid_bbox(bbox) else []
        if len(owners) > 1:
            issues.append("duplicate_terminal_cell")
            continue
        if not owners:
            issues.append("row_terminal_unmapped")
            continue
        matched[owners[0]].append(row_index)

    numbered: dict[int, int] = {}
    numeric_slots = True
    pv_terminals = all(str(slot["item"].get("terminal")).startswith("PV") for slot in slots)
    for index, slot in enumerate(slots):
        terminal = slot["item"].get("terminal")
        if pv_terminals:
            terminal = terminal[2:]
        if not isinstance(terminal, str) or not terminal.isdecimal() or len(terminal) > 8:
            issues.append("explicit_terminal_number_required")
            numeric_slots = False
            continue
        number = int(terminal)
        if number <= 0:
            issues.append("explicit_terminal_number_required")
            numeric_slots = False
        elif number in numbered:
            issues.append("duplicate_terminal_number")
            numeric_slots = False
        else:
            numbered[number] = index
    if numeric_slots and set(numbered) != set(range(1, len(slots) + 1)):
        issues.append("terminal_gap")

    position = 0
    accepted_rows: set[int] = set()
    for number in sorted(numbered):
        index = numbered[number]
        item = slots[index]["item"]
        usage = item.get("usage_status")
        row_indices = matched.get(index, [])
        if usage == "unused":
            if not item.get("usage_marker") and not item.get("usage_source_ref"):
                issues.append("unused_marker_missing")
            if row_indices:
                issues.append("row_terminal_unmapped")
            continue
        if usage != "used":
            issues.append("terminal_usage_unknown")
            continue
        if not row_indices:
            issues.append("used_terminal_without_row")
            continue
        if len(row_indices) != 1:
            issues.append("used_terminal_multiple_rows")
            continue
        position += 1
        orders[row_indices[0]] = position
        accepted_rows.add(row_indices[0])

    for index, row_indices in matched.items():
        if slots[index]["item"].get("usage_status") == "used":
            accepted_rows.update(row_indices)
    if len(accepted_rows) != len(rows):
        issues.append("row_terminal_unmapped")

    unique_issues = tuple(dict.fromkeys(issues))
    if unique_issues:
        return [None] * len(rows), unique_issues
    return orders, ()


def _assign_orders(rows: list[Mapping[str, Any]], terminals: list[Mapping[str, Any]],
                   mppt_inventory: list[Mapping[str, Any]]) -> list[int | None]:
    return _assign_orders_detailed(rows, terminals, mppt_inventory)[0]


def _page_number(record: Mapping[str, Any]) -> int | None:
    value = record.get("page")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _scope_entry(unit_id: str | None, page: int | None, bounds: Sequence[float]) -> tuple[
        str | None, int | None, tuple[float, float, float, float]]:
    x0, y0, x1, y1 = (float(value) for value in bounds)
    return unit_id, page, (x0, y0, x1, y1)


def _block_scope(block: Mapping[str, Any]) -> tuple[
        str | None, int | None, tuple[float, float, float, float]]:
    return _scope_entry(block.get("unit_id"), block.get("page"), block["bbox"])


def _ordered_scope(blocks: Iterable[Mapping[str, Any]]) -> tuple[
        tuple[str | None, int | None, tuple[float, float, float, float]], ...]:
    entries = {_block_scope(block) for block in blocks}
    return tuple(sorted(entries, key=lambda item: (
        item[0] or "", -1 if item[1] is None else item[1], item[2]
    )))


def _block_from_search(
    region: Mapping[str, Any],
    found: Mapping[str, Any],
    heading: Mapping[str, Any],
    *,
    unit_id: str | None,
    continuation: bool,
    profile: SemanticProfile,
) -> dict[str, Any] | None:
    parsed, rows = found.get("parsed"), list(found.get("rows") or ())
    if not parsed or not rows:
        return None
    inverters = {row.get("inverter_id") or row.get("group_id") for row in rows}
    if len(inverters) != 1 or None in inverters or "" in inverters:
        return None
    inverter = next(iter(inverters))
    if not isinstance(inverter, str):
        return None
    return {
        "unit_id": unit_id,
        "page": _page_number(region),
        "rows": rows,
        "terminals": list(parsed.get("terminal_inventory") or ()),
        "mppts": list(parsed.get("mppt_inventory") or ()),
        "continuation": continuation,
        "heading": tuple(float(value) for value in heading["bbox_pt"]),
        "bbox": tuple(float(value) for value in region["display_bbox_pt"]),
        "headers": _header_set(region.get("words", ()), profile),
        "inverter": inverter,
        "incomplete": False,
    }


def _incomplete_block(
    region: Mapping[str, Any], heading: Mapping[str, Any], *,
    unit_id: str | None, continuation: bool, profile: SemanticProfile,
    inverter: str | None = None,
) -> dict[str, Any] | None:
    value = inverter or _inverter_value(list(region.get("words", ())), [heading], profile)
    if not isinstance(value, str) or not value:
        return None
    return {
        "unit_id": unit_id,
        "page": _page_number(region),
        "rows": [],
        "terminals": [],
        "mppts": [],
        "continuation": continuation,
        "heading": tuple(float(item) for item in heading["bbox_pt"]),
        "bbox": tuple(float(item) for item in region["display_bbox_pt"]),
        "headers": _header_set(region.get("words", ()), profile),
        "inverter": value,
        "incomplete": True,
    }


def _section_bounds(
    page: Mapping[str, Any], headed: Sequence[Sequence[Mapping[str, Any]]], index: int,
) -> tuple[float, float]:
    heading = headed[index][0]
    height = max(1.0, heading["bbox_pt"][3] - heading["bbox_pt"][1])
    top = max(page["display_bbox_pt"][1], heading["bbox_pt"][1] - max(1.0, height / 2))
    bottom = page["display_bbox_pt"][3]
    for later in headed[index + 1:]:
        later_heading = later[0]
        if later_heading["bbox_pt"][1] > heading["bbox_pt"][1]:
            bottom = min(bottom, later_heading["bbox_pt"][1] - max(1.0, height / 2))
            break
    return float(top), float(bottom)


def _split_side_by_side_headings(
    page: Mapping[str, Any], group: Sequence[Mapping[str, Any]], top: float, bottom: float,
) -> list[tuple[float, float]] | None:
    headings = sorted(group, key=lambda word: (word["bbox_pt"][0] + word["bbox_pt"][2]) / 2)
    if len(headings) < 2 or any(
            left["bbox_pt"][2] >= right["bbox_pt"][0]
            for left, right in zip(headings, headings[1:])):
        return None
    first_center = (headings[0]["bbox_pt"][0] + headings[0]["bbox_pt"][2]) / 2
    last_center = (headings[-1]["bbox_pt"][0] + headings[-1]["bbox_pt"][2]) / 2
    intervals: list[tuple[float, float]] = []
    for word in page.get("words", ()):
        box = word["bbox_pt"]
        if top <= (box[1] + box[3]) / 2 <= bottom:
            intervals.append((float(box[0]), float(box[2])))
    for path in page.get("paths", ()):
        box = path["bbox_pt"]
        if box[3] < top or box[1] > bottom:
            continue
        if box[0] <= first_center <= box[2] and box[0] <= last_center <= box[2]:
            continue
        intervals.append((float(box[0]), float(box[2])))
    intervals.sort()
    merged: list[tuple[float, float]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + 0.25:
            merged[-1] = merged[-1][0], max(merged[-1][1], end)
        else:
            merged.append((start, end))

    cuts = [float(page["display_bbox_pt"][0])]
    minimum_gap = max(1.0, min(
        heading["bbox_pt"][3] - heading["bbox_pt"][1] for heading in headings
    ) * 0.25)
    for left, right in zip(headings, headings[1:]):
        low, high = float(left["bbox_pt"][2]), float(right["bbox_pt"][0])
        if low >= high:
            return None
        gaps: list[tuple[float, float]] = []
        cursor = low
        for start, end in merged:
            if end <= low:
                continue
            if start >= high:
                break
            if start > cursor:
                gaps.append((cursor, min(start, high)))
            cursor = max(cursor, end)
            if cursor >= high:
                break
        if cursor < high:
            gaps.append((cursor, high))
        usable = [gap for gap in gaps if gap[1] - gap[0] >= minimum_gap]
        if not usable:
            return None
        start, end = max(usable, key=lambda gap: gap[1] - gap[0])
        cuts.append((start + end) / 2)
    cuts.append(float(page["display_bbox_pt"][2]))
    return list(zip(cuts, cuts[1:]))


def _side_by_side_blocks(
    page: Mapping[str, Any], group: Sequence[Mapping[str, Any]], top: float, bottom: float,
    *, unit_id: str | None, continuation: bool, profile: SemanticProfile,
) -> list[dict[str, Any]]:
    ranges = _split_side_by_side_headings(page, group, top, bottom)
    if ranges is None:
        return []
    headings = sorted(group, key=lambda word: (word["bbox_pt"][0] + word["bbox_pt"][2]) / 2)
    blocks = []
    for heading, (left, right) in zip(headings, ranges, strict=True):
        region = _crop_record(page, [left, top, right, bottom])
        found = native_access_search(region, region["display_bbox_pt"], semantics=profile)
        block = _block_from_search(
            region, found, heading, unit_id=unit_id,
            continuation=continuation or _is_continuation(region["words"]), profile=profile,
        )
        if block is None:
            block = _incomplete_block(
                region, heading, unit_id=unit_id,
                continuation=continuation or _is_continuation(region["words"]), profile=profile,
            )
            if block is None:
                return []
        blocks.append(block)
    return blocks


def _shared_header_blocks(
    page: Mapping[str, Any], heading: Mapping[str, Any], bottom: float,
    *, unit_id: str | None, continuation: bool, profile: SemanticProfile,
) -> list[dict[str, Any]]:
    """Split stacked tables sharing one inverter header, retaining incomplete candidates."""

    heading_box = heading["bbox_pt"]
    height = max(1.0, heading_box[3] - heading_box[1])
    top = max(page["display_bbox_pt"][1], heading_box[1] - max(1.0, height / 2))
    tolerance = max(2.0, (heading_box[2] - heading_box[0]) * 0.15)
    candidates = []
    for word in page.get("words", ()):
        box = word["bbox_pt"]
        center_x, center_y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        text = str(word.get("text", ""))
        if (center_y <= heading_box[3] or center_y >= bottom
                or not heading_box[0] - tolerance <= center_x <= heading_box[2] + tolerance
                or header_field(text, profile) is not None
                or is_named_mppt_value(text, profile)
                or not is_device_value(text, profile)):
            continue
        candidates.append(word)
    candidates.sort(key=lambda word: (word["bbox_pt"][1], word["bbox_pt"][0]))
    if len(candidates) < 2 or len({word["text"] for word in candidates}) != len(candidates):
        return []
    if any(
            current["bbox_pt"][1] - previous["bbox_pt"][1] <= height * 0.75
            for previous, current in zip(candidates, candidates[1:])):
        region = _block_record(page, top, bottom)
        return [
            block for candidate in candidates
            if (block := _incomplete_block(
                region, heading, unit_id=unit_id, continuation=continuation,
                profile=profile, inverter=candidate["text"],
            )) is not None
        ]

    segments = []
    for index, candidate in enumerate(candidates):
        margin = max(2.0, height * 0.25)
        segment_top = max(top, candidate["bbox_pt"][1] - margin)
        segment_bottom = bottom if index + 1 == len(candidates) else (
            candidates[index + 1]["bbox_pt"][1] - margin
        )
        if segment_bottom <= segment_top:
            continue
        words = [word for word in page.get("words", ())
                 if segment_top <= (word["bbox_pt"][1] + word["bbox_pt"][3]) / 2 <= segment_bottom]
        segments.append((candidate, segment_top, segment_bottom, words))

    blocks = []
    for candidate, segment_top, segment_bottom, words in segments:
        paths = [path for path in page.get("paths", ())
                 if path["bbox_pt"][3] >= segment_top and path["bbox_pt"][1] <= segment_bottom]
        region = {
            **page,
            "display_bbox_pt": [page["display_bbox_pt"][0], top, page["display_bbox_pt"][2], segment_bottom],
            "words": [heading, *words],
            "paths": paths,
        }
        found = native_access_search(region, region["display_bbox_pt"], semantics=profile)
        block = _block_from_search(
            region, found, heading, unit_id=unit_id,
            continuation=continuation or _is_continuation(region["words"]), profile=profile,
        )
        if block is None or block["inverter"] != candidate["text"]:
            block = _incomplete_block(
                region, heading, unit_id=unit_id,
                continuation=continuation or _is_continuation(region["words"]),
                profile=profile, inverter=candidate["text"],
            )
            if block is None:
                continue
        blocks.append(block)
    return blocks


def _observe_blocks(
    record: Mapping[str, Any], *, unit_id: str | None = None,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    profile = resolve_profile(semantics)
    page = access_page(dict(record))
    outlined = _outlined_tables(page, profile, unit_id)
    return outlined[0] if outlined else _native_blocks(page, profile, unit_id)


def _outlined_tables(page, profile, unit_id=None):
    from pv_topology.extract.access.stroked_tables import read_stroked_access_tables

    tables = read_stroked_access_tables(page, semantics=profile)
    if not tables:
        return None
    blocks, signals = [], []
    for table in tables:
        bounds = tuple(table["bounds"])
        inverter = table["inverters"][0]["group_id"]
        headers = {"inverter", "mppt", "terminal", "string"}
        if any(row["count"] is not None for row in table["rows"]):
            headers.add("count")
        blocks.append({
            "unit_id": unit_id, "page": _page_number(page), "rows": table["rows"],
            "terminals": table["terminal_inventory"], "mppts": table["mppt_inventory"],
            "continuation": False, "heading": bounds, "bbox": bounds, "headers": frozenset(headers),
            "inverter": inverter, "incomplete": bool(table["unresolved"]),
        })
        signals.append(Detection(
            inverter=inverter, bbox=bounds, rows=len(table["rows"]), missing=(),
            signals=("stroked_access_table", *(f"header:{name}" for name in sorted(headers - {"inverter"}))),
        ))
    return blocks, signals


def inspect_tables(record: Mapping[str, Any]):
    """Share one reading of the current page between row and header observations."""
    profile = resolve_profile(None)
    page = access_page(dict(record))
    return _outlined_tables(page, profile) or (_native_blocks(page, profile, None), _native_signals(page, profile))


def _native_blocks(page, profile, unit_id):
    words = list(page.get("words", ()))
    if not words:
        return []
    page_continuation = _is_continuation(words)
    headed = _heading_groups(words, profile)
    blocks: list[dict[str, Any]] = []
    for index, group in enumerate(headed):
        top, bottom = _section_bounds(page, headed, index)
        if bottom <= top:
            continue
        if len(group) > 1:
            parallel = _side_by_side_blocks(
                page, group, top, bottom, unit_id=unit_id,
                continuation=page_continuation, profile=profile,
            )
            if parallel:
                blocks.extend(parallel)
            else:
                region = _block_record(page, top, bottom)
                for heading in group:
                    incomplete = _incomplete_block(
                        region, heading, unit_id=unit_id,
                        continuation=page_continuation, profile=profile,
                    )
                    if incomplete is not None:
                        blocks.append(incomplete)
            continue
        heading = group[0]
        region = _block_record(page, top, bottom)
        continuation = page_continuation or _is_continuation(region["words"])
        found = native_access_search(region, region["display_bbox_pt"], semantics=profile)
        block = _block_from_search(
            region, found, heading, unit_id=unit_id,
            continuation=continuation, profile=profile,
        )
        if block is not None:
            blocks.append(block)
            continue
        shared = _shared_header_blocks(
            page, heading, bottom, unit_id=unit_id,
            continuation=continuation, profile=profile,
        )
        if shared:
            blocks.extend(shared)
        else:
            incomplete = _incomplete_block(
                region, heading, unit_id=unit_id,
                continuation=continuation, profile=profile,
            )
            if incomplete is not None:
                blocks.append(incomplete)
    return blocks


def observe_blocks(
    record: Mapping[str, Any], *, unit_id: str | None = None,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return cacheable native access-table blocks without workflow state.

    Each block keeps the parsed rows, physical terminal and MPPT inventories,
    explicit continuation marker, headers, heading and section bounds. Pass the
    cached blocks to ``resolve_blocks`` to join pages without parsing again.
    """

    return _observe_blocks(record, unit_id=unit_id, semantics=semantics)


def _row_from_raw(
    raw_row: Mapping[str, Any], *, order: int | None, status: OrderStatus,
    issues: Sequence[str], scope: Sequence[tuple[str | None, int | None, tuple[float, float, float, float]]],
    unit_id: str | None, page: int | None,
) -> Row | None:
    inverter = raw_row.get("inverter_id") or raw_row.get("group_id")
    code = raw_row.get("string_id")
    mppt = raw_row.get("mppt")
    terminal = raw_row.get("terminal")
    bbox = _row_bbox(raw_row)
    if not (isinstance(inverter, str) and inverter
            and isinstance(code, str) and code
            and isinstance(mppt, str) and mppt
            and isinstance(terminal, str) and terminal):
        return None
    if bbox is None:
        return None
    count = raw_row.get("count")
    if not isinstance(count, int) or isinstance(count, bool):
        count = None
    return Row(
        inverter=inverter,
        code=code,
        mppt=mppt,
        terminal=terminal,
        count=count,
        order=order,
        bbox=bbox,
        unit_id=unit_id,
        page=page,
        order_status=status,
        order_scope=tuple(scope),
        order_issues=tuple(issues),
    )


def _row_sort_key(block: Mapping[str, Any], raw_row: Mapping[str, Any], bbox: Sequence[float]) -> tuple[Any, ...]:
    heading = block["heading"]
    source = raw_row.get("source_ref") or {}
    cell = source.get("bbox") or bbox
    return (
        -1 if block.get("page") is None else block["page"],
        heading[1], heading[0], cell[1], cell[0], cell[3], cell[2],
        raw_row.get("string_id"), raw_row.get("mppt"),
    )


def observe_record(record: Mapping[str, Any], *,
                   semantics: SemanticProfile | Mapping[str, Any] | None = None) -> list[Row]:
    """Read access-table rows from a PDF page record without workflow state.

    Scope is limited to table sections introduced by an ``inverter`` header on this
    page, including horizontally separated inverter blocks and stacked tables that
    share one explicit inverter header. Missing required headers are not guessed.
    Duplicate printed codes remain as separate observations. ``order`` is emitted
    only for one self-contained table block per inverter with a complete, explicit
    terminal grid. Continuation markers and multiple blocks for one inverter keep
    rows but clear order until ``resolve_pages`` or ``resolve_blocks`` can join an
    explicit continuation.
    """

    profile = resolve_profile(semantics)
    blocks = _observe_blocks(record, semantics=profile)
    block_counts: dict[str, int] = defaultdict(int)
    for block in blocks:
        if isinstance(block["inverter"], str):
            block_counts[block["inverter"]] += 1

    observed: list[tuple[tuple[Any, ...], Row]] = []
    for block in blocks:
        eligible = not block["continuation"] and block_counts[block["inverter"]] == 1
        if eligible:
            assigned, issues = _assign_orders_detailed(block["rows"], block["terminals"], block["mppts"])
            issues = tuple(dict.fromkeys((*issues, *(
                () if {"inverter", "mppt", "terminal", "string"} <= block["headers"]
                else ("missing_table_headers",)
            ))))
            if issues:
                assigned = [None] * len(block["rows"])
        else:
            assigned = [None] * len(block["rows"])
            issues = ("continuation_marker",) if block["continuation"] else ("multiple_blocks_same_inverter",)
        status: OrderStatus = _order_status(issues, assigned) if eligible else "not_checked"
        scope = _ordered_scope((block,))
        for raw_row, order in zip(block["rows"], assigned, strict=True):
            bbox = _row_bbox(raw_row)
            if bbox is None:
                continue
            row = _row_from_raw(
                raw_row, order=order, status=status, issues=issues, scope=scope,
                unit_id=block.get("unit_id"), page=block.get("page"),
            )
            if row is not None:
                observed.append((_row_sort_key(block, raw_row, bbox), row))
    observed.sort(key=lambda item: item[0])
    return [row for _, row in observed]


def _chain_blocks(blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    ordered = sorted(blocks, key=lambda block: (
        -1 if block.get("page") is None else block["page"],
        block["heading"][1], block["heading"][0], block["bbox"][0],
    ))
    if len(ordered) == 1:
        if ordered[0]["continuation"]:
            return ordered, ("continuation_without_origin",)
        return ordered, ()
    pages = [block.get("page") for block in ordered]
    if any(page is None for page in pages):
        return ordered, ("page_identity_missing",)
    if len(set(pages)) != len(pages):
        return ordered, ("multiple_blocks_same_page",)
    origins = [block for block in ordered if not block["continuation"]]
    if len(origins) != 1:
        if any(block["continuation"] for block in ordered):
            return ordered, ("continuation_origin_ambiguous",)
        return ordered, ("multiple_origin_blocks",)
    origin = origins[0]
    if any(block["page"] <= origin["page"] for block in ordered if block is not origin):
        return ordered, ("continuation_order_conflict",)
    return ordered, ()


_BLOCK_FIELDS = frozenset({
    "inverter", "rows", "terminals", "mppts", "continuation",
    "heading", "bbox", "headers", "page",
})


def _normalize_block_groups(
    blocks: Mapping[str, Iterable[Mapping[str, Any]]] | Iterable[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    if isinstance(blocks, Mapping):
        entries = blocks.items()
    else:
        grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for block in blocks:
            if not isinstance(block, Mapping):
                raise ValueError("Each cached access block must be a mapping")
            unit_id = block.get("unit_id")
            if not isinstance(unit_id, str) or not unit_id:
                raise ValueError("A flat access block sequence requires block unit_id values")
            grouped[unit_id].append(block)
        entries = grouped.items()

    result: dict[str, list[dict[str, Any]]] = {}
    for unit_id, items in entries:
        if not isinstance(unit_id, str) or not unit_id:
            raise ValueError("Cached access blocks need nonempty string unit_id keys")
        if isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
            raise ValueError(f"Cached access blocks for {unit_id!r} must be an iterable")
        normalized = []
        for raw in items:
            if not isinstance(raw, Mapping):
                raise ValueError("Each cached access block must be a mapping")
            declared = raw.get("unit_id")
            if declared is not None and declared != unit_id:
                raise ValueError(
                    f"Cached access block unit_id {declared!r} conflicts with key {unit_id!r}"
                )
            missing = _BLOCK_FIELDS - set(raw)
            if missing:
                raise ValueError(f"Cached access block is missing fields: {sorted(missing)}")
            inverter = raw["inverter"]
            headers = raw["headers"]
            if not isinstance(inverter, str) or not inverter:
                raise ValueError("Cached access block needs a nonempty inverter")
            if isinstance(headers, (str, bytes)) or not isinstance(headers, Iterable):
                raise ValueError("Cached access block headers must be an iterable")
            normalized.append({**raw, "unit_id": unit_id})
        result[unit_id] = normalized
    return result


def _resolve_block_groups(
    groups: Mapping[str, list[dict[str, Any]]],
) -> dict[str, list[Row]]:
    observed: dict[str, list[tuple[tuple[Any, ...], Row]]] = {unit: [] for unit in groups}
    blocks_by_inverter: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for blocks in groups.values():
        for block in blocks:
            blocks_by_inverter[block["inverter"]].append(block)

    for blocks in blocks_by_inverter.values():
        ordered, chain_issues = _chain_blocks(blocks)
        scope = _ordered_scope(ordered)
        block_issues = []
        for block in ordered:
            if not {"inverter", "mppt", "terminal", "string"} <= frozenset(block["headers"]):
                block_issues.append("missing_table_headers")
            if block.get("incomplete") or not block.get("rows"):
                block_issues.append("incomplete_table_block")
        header_issues = tuple(dict.fromkeys(block_issues))
        combined_rows: list[Mapping[str, Any]] = []
        row_origins: list[tuple[dict[str, Any], Mapping[str, Any], tuple[float, float, float, float]]] = []
        terminals: list[Mapping[str, Any]] = []
        mppts: list[Mapping[str, Any]] = []
        for block in ordered:
            block_unit, page = block.get("unit_id"), block.get("page")
            for raw_row in block["rows"]:
                bbox = _row_bbox(raw_row)
                if bbox is None:
                    continue
                combined_rows.append({**raw_row, "_unit_id": block_unit, "_page": page})
                row_origins.append((block, raw_row, bbox))
            terminals.extend({**item, "_unit_id": block_unit, "_page": page} for item in block["terminals"])
            mppts.extend({**item, "_unit_id": block_unit, "_page": page} for item in block["mppts"])

        issues = (*chain_issues, *header_issues)
        assigned: list[int | None]
        if issues:
            assigned = [None] * len(combined_rows)
        else:
            assigned, order_issues = _assign_orders_detailed(combined_rows, terminals, mppts)
            issues = (*issues, *order_issues)
            if issues:
                assigned = [None] * len(combined_rows)
        status = _order_status(issues, assigned)
        for (block, raw_row, bbox), order in zip(row_origins, assigned, strict=True):
            row = _row_from_raw(
                raw_row, order=order, status=status, issues=issues, scope=scope,
                unit_id=block.get("unit_id"), page=block.get("page"),
            )
            if row is not None:
                row_unit = block.get("unit_id")
                if isinstance(row_unit, str) and row_unit in observed:
                    observed[row_unit].append((_row_sort_key(block, raw_row, bbox), row))

    return {
        unit_id: [row for _, row in sorted(items, key=lambda item: item[0])]
        for unit_id, items in observed.items()
    }


def resolve_blocks(
    blocks: Mapping[str, Iterable[Mapping[str, Any]]] | Iterable[Mapping[str, Any]],
) -> dict[str, list[Row]]:
    """Resolve cached native access blocks without reopening or reparsing pages.

    Input is either ``unit_id -> blocks`` or a flat sequence of blocks carrying
    ``unit_id``. Blocks come from ``observe_blocks`` and may be cached per page.
    This function only joins their explicit terminal, MPPT, continuation and
    scope evidence; it never calls the PDF parser, OCR or CAD visual inference.
    """

    return _resolve_block_groups(_normalize_block_groups(blocks))


def resolve_pages(
    records: Mapping[str, Mapping[str, Any]], *,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> dict[str, list[Row]]:
    """Jointly resolve native access tables across explicitly continued pages.

    ``records`` maps source unit IDs to detailed PDF page records. The result keeps
    the same P2 ``unit_id -> list[Row]`` shape as ``observe_record`` so a Worker can
    replace its per-page loop directly. Every row records the inspected page scope
    and an order status: ``supported`` only for a unique complete physical terminal
    inventory, ``conflict`` for contradictory terminal/parent evidence, and
    ``not_checked`` when the evidence is incomplete or unlinked. Same-inverter pages
    are joined only when exactly one origin block and subsequent explicit
    continuation markers form an ordered chain. OCR, raster guesses and CAD visual
    evidence never enter this function and cannot confirm a physical rank.
    """

    profile = resolve_profile(semantics)
    groups = {
        unit_id: observe_blocks(record, unit_id=unit_id, semantics=profile)
        for unit_id, record in records.items()
    }
    return _resolve_block_groups(groups)


def detect_record(record: Mapping[str, Any], *,
                  semantics: SemanticProfile | Mapping[str, Any] | None = None) -> list[Detection]:
    """Return strong access-table candidates even when headers or terminals are incomplete.

    Regions with inverter headers are evaluated per header. Without one, the whole
    page is returned as an unscoped candidate when title, headers, values, or grid
    rules provide a strong table signal. No result means no recognized table signal;
    it does not prove that an embedded raster scan contains no table.
    """

    profile = resolve_profile(semantics)
    page = access_page(dict(record))
    outlined = _outlined_tables(page, profile)
    return outlined[1] if outlined else _native_signals(page, profile)


def _native_signals(page, profile):
    words = list(page["words"])
    if not words:
        return []
    page_bounds = page["display_bbox_pt"]
    headed = _heading_groups(words, profile)
    if not headed:
        found = _detect_region(page, semantics=profile)
        return [found] if found else []

    detections = []
    for index, group in enumerate(headed):
        heading = group[0]
        height = max(1.0, heading["bbox_pt"][3] - heading["bbox_pt"][1])
        top = max(page_bounds[1], heading["bbox_pt"][1] - max(1.0, height / 2))
        bottom = page_bounds[3]
        for later in headed[index + 1:]:
            later_heading = later[0]
            if later_heading["bbox_pt"][1] > heading["bbox_pt"][1]:
                bottom = min(bottom, later_heading["bbox_pt"][1] - max(1.0, height / 2))
                break
        if bottom <= top:
            continue
        region = _block_record(page, top, bottom)
        found = _detect_region(region, semantics=profile)
        if found:
            detections.append(found)

    def order(detection: Detection) -> tuple[float, float, float, float]:
        return detection.bbox[1], detection.bbox[0], detection.bbox[3], detection.bbox[2]

    return sorted(detections, key=order)


def observe(page: pymupdf.Page, *,
            semantics: SemanticProfile | Mapping[str, Any] | None = None) -> list[Row]:
    """Return direct access-table observations from one PyMuPDF page."""

    return observe_record(pdf_page(page, True), semantics=semantics)


def detect(page: pymupdf.Page, *,
           semantics: SemanticProfile | Mapping[str, Any] | None = None) -> list[Detection]:
    """Return strong access-table candidates from one PyMuPDF page."""

    return detect_record(pdf_page(page, True), semantics=semantics)
