"""Native CAD access-table observations with explicit cell boundaries."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Literal, Mapping, Sequence
from unicodedata import normalize
import re

from pv_topology.extract.semantics import (
    SemanticProfile,
    cad_access_header,
    cad_count,
    cad_mppt,
    header_field,
    is_count_value,
    is_sequence_header,
    is_terminal_value,
    resolve_profile,
    string_id_for,
)
from .cad import CadScene


CAD_ACCESS_RULES = "cad-access/1"
Rect = tuple[float, float, float, float]
OrderStatus = Literal["supported", "conflict", "not_checked"]


@dataclass(frozen=True)
class CadAccessRow:
    """One physical CAD table row, including printed and blank rows."""

    inverter: str
    code: str
    mppt: str
    terminal: str
    count: int | None
    order: int | None
    bbox: Rect
    sequence: str
    unit_id: str | None = None
    order_status: OrderStatus = "not_checked"
    order_scope: tuple[tuple[str | None, int | None, Rect], ...] = ()
    order_issues: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class CadAccessTable:
    """One physical native CAD access table and its merged-cell evidence."""

    inverter: str
    bbox: Rect
    headers: dict[str, str]
    rows: list[CadAccessRow]
    issues: tuple[str, ...]
    evidence: dict[str, Any]
    physical_id: str
    views: tuple[str, ...]
    status: str


def active_row_ranks(table: CadAccessTable) -> dict[str, int]:
    """Relative order of the labelled connections, independent of physical terminal numbers."""
    if table.status != "supported" or table.issues != ("no_terminal_column",):
        return {}
    ranks: dict[str, int] = {}
    orphan = False
    for index, row in enumerate(table.rows, 1):
        if row.sequence != str(index) or row.issues or row.terminal or not row.mppt:
            return {}
        if not row.code:
            orphan |= row.count is not None
            continue
        rank = len(ranks) + 1
        if orphan or not row.count or row.code != f"{table.inverter}-{rank:02d}":
            return {}
        ranks[row.code] = rank
    return ranks


@dataclass(frozen=True)
class CadAccessObservation:
    tables: list[CadAccessTable]
    unresolved: list[dict[str, Any]]
    rules: str = CAD_ACCESS_RULES
    layout: str = ""
    unit_id: str | None = None


@dataclass(frozen=True)
class _Segment:
    fixed: float
    low: float
    high: float
    handle: str
    entity_id: str
    instance_id: str
    occurrence_id: str


@dataclass(frozen=True)
class _Text:
    raw: str
    text: str
    x: float
    y: float
    bbox: Rect
    handle: str
    entity_id: str
    instance_id: str
    occurrence_id: str
    view_id: str
    height: float
    layer: str

    @property
    def identity(self) -> tuple[str, str]:
        return self.instance_id, self.entity_id


@dataclass
class _ParsedTable:
    table: CadAccessTable
    view_id: str
    occurrence_ids: set[str]


def _clean(value: float) -> float:
    rounded = round(float(value), 9)
    return 0.0 if rounded == 0 else rounded


def _rect(values: Iterable[float]) -> Rect:
    x0, y0, x1, y1 = values
    return _clean(min(x0, x1)), _clean(min(y0, y1)), _clean(max(x0, x1)), _clean(max(y0, y1))


def _union_rects(*rects: Rect) -> Rect:
    values = [
        min(rect[0] for rect in rects),
        min(rect[1] for rect in rects),
        max(rect[2] for rect in rects),
        max(rect[3] for rect in rects),
    ]
    return (
        0.0 if values[0] == 0 else float(values[0]),
        0.0 if values[1] == 0 else float(values[1]),
        0.0 if values[2] == 0 else float(values[2]),
        0.0 if values[3] == 0 else float(values[3]),
    )


def _scene_tolerance(scene: CadScene) -> float:
    x0, y0, x1, y1 = scene.bounds
    return max(1e-7, max(abs(x1 - x0), abs(y1 - y0), 1.0) * 1e-7)


def _overlap(bbox: Sequence[float], bounds: Sequence[float], tolerance: float = 0.0) -> bool:
    return not (
        bbox[2] < bounds[0] - tolerance
        or bounds[2] + tolerance < bbox[0]
        or bbox[3] < bounds[1] - tolerance
        or bounds[3] + tolerance < bbox[1]
    )


def _view_segments(primitives: list[dict[str, Any]], tolerance: float,
                   bounds: Sequence[float] | None) -> tuple[list[_Segment], list[_Segment]]:
    horizontal: list[_Segment] = []
    vertical: list[_Segment] = []
    for primitive in primitives:
        if "path" not in primitive.get("kinds", ()) or primitive.get("kind") == "text":
            continue
        points = primitive.get("points") or ()
        if len(points) < 2:
            continue
        metadata = dict(
            handle=str(primitive["handle"]),
            entity_id=str(primitive["entity_id"]),
            instance_id=str(primitive["instance_id"]),
            occurrence_id=str(primitive["occurrence_id"]),
        )
        for first, second in zip(points, points[1:]):
            x0, y0 = float(first[0]), float(first[1])
            x1, y1 = float(second[0]), float(second[1])
            segment_box = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            if bounds is not None and not _overlap(segment_box, bounds, tolerance):
                continue
            if abs(y1 - y0) <= tolerance and abs(x1 - x0) > tolerance:
                horizontal.append(_Segment(_clean((y0 + y1) / 2), _clean(min(x0, x1)),
                                           _clean(max(x0, x1)), **metadata))
            elif abs(x1 - x0) <= tolerance and abs(y1 - y0) > tolerance:
                vertical.append(_Segment(_clean((x0 + x1) / 2), _clean(min(y0, y1)),
                                         _clean(max(y0, y1)), **metadata))
    return horizontal, vertical


def _unique_levels(values: Iterable[float], tolerance: float) -> list[float]:
    levels: list[float] = []
    for value in sorted((float(item) for item in values), reverse=True):
        if not levels or abs(value - levels[-1]) > tolerance:
            levels.append(value)
    return levels


def _covers_at(segments: Iterable[_Segment], y: float, left: float, right: float,
               tolerance: float) -> bool:
    intervals = sorted(
        (segment.low, segment.high) for segment in segments
        if abs(segment.fixed - y) <= tolerance
        and segment.high >= left - tolerance and segment.low <= right + tolerance
    )
    reach = left
    for low, high in intervals:
        if low > reach + tolerance:
            return False
        reach = max(reach, high)
        if reach >= right - tolerance:
            return True
    return False


def _levels_covering(segments: Iterable[_Segment], x: float, lower: float, upper: float,
                     tolerance: float) -> list[float]:
    values = [
        segment.fixed for segment in segments
        if segment.low - tolerance <= x <= segment.high + tolerance
        and lower - tolerance <= segment.fixed <= upper + tolerance
    ]
    return _unique_levels(values, tolerance)


def _cell_y(horizontal: list[_Segment], x: float, y: float, lower: float, upper: float,
            tolerance: float) -> tuple[float, float] | None:
    levels = _levels_covering(horizontal, x, lower, upper, tolerance)
    high = next((level for level in reversed(levels) if level > y + tolerance), None)
    low = next((level for level in levels if level < y - tolerance), None)
    if high is None or low is None or high - low <= tolerance:
        return None
    return low, high


def _cell_texts(texts: Iterable[_Text], left: float, right: float, low: float, high: float,
                tolerance: float) -> list[_Text]:
    return sorted(
        (
            text for text in texts
            if left - tolerance <= text.x <= right + tolerance
            and low - tolerance <= text.y <= high + tolerance
        ),
        key=lambda item: (item.y, item.x, item.handle),
        reverse=True,
    )


def _header_bottom(horizontal: list[_Segment], top: float, bottom: float, left: float,
                   right: float, tolerance: float) -> float | None:
    levels = [
        segment.fixed for segment in horizontal
        if bottom + tolerance < segment.fixed < top - tolerance
    ]
    for level in _unique_levels(levels, tolerance):
        if _covers_at(horizontal, level, left, right, tolerance):
            return level
    return None


def _find_top(horizontal: list[_Segment], vertical: list[_Segment], title: _Text,
              tolerance: float) -> tuple[float, float, float, float, list[float]] | None:
    candidates = sorted(
        (
            segment for segment in horizontal
            if segment.fixed < title.y - tolerance
            and segment.low - tolerance <= title.x <= segment.high + tolerance
        ),
        key=lambda segment: (segment.fixed, -(segment.high - segment.low)),
        reverse=True,
    )
    for top_line in candidates:
        left, right, top = top_line.low, top_line.high, top_line.fixed
        if right - left <= tolerance:
            continue
        touches = [
            segment for segment in vertical
            if segment.low < top - tolerance and segment.high >= top - tolerance
            and left - tolerance <= segment.fixed <= right + tolerance
        ]
        cuts = _unique_levels((segment.fixed for segment in touches), tolerance)
        cuts.reverse()
        if len(cuts) < 3:
            continue
        if abs(cuts[0] - left) > tolerance or abs(cuts[-1] - right) > tolerance:
            continue
        outer_lows = [
            segment.low for segment in touches
            if (abs(segment.fixed - left) <= tolerance or abs(segment.fixed - right) <= tolerance)
        ]
        if not outer_lows:
            continue
        bottom = min(outer_lows)
        if top - bottom <= tolerance:
            continue
        return bottom, left, right, top, cuts
    return None


def _terminal_number(value: str) -> int | None:
    raw = normalize("NFKC", value).strip()
    if not raw or not is_terminal_value(raw):
        return None
    match = re.search(r"(\d+)$", raw)
    if match is None:
        return None
    number = int(match.group(1))
    return number if number > 0 else None


def _with_order(rows: list[CadAccessRow], *, terminal_present: bool,
                table_bbox: Rect) -> list[CadAccessRow]:
    if not terminal_present:
        return [replace(
            row,
            order=None,
            order_status="not_checked",
            order_scope=(),
            order_issues=tuple(dict.fromkeys((*row.order_issues, "no_terminal_column"))),
        ) for row in rows]
    coded = [row for row in rows if row.code]
    if not coded:
        return rows
    numbers = [_terminal_number(row.terminal) for row in coded]
    missing = any(number is None for number in numbers)
    present = [number for number in numbers if number is not None]
    duplicate = len(present) != len(set(present))
    contiguous = not missing and sorted(present) == list(range(1, len(coded) + 1))
    if missing:
        status: OrderStatus = "not_checked"
        reason = "missing_terminal"
    elif duplicate:
        status = "conflict"
        reason = "duplicate_terminal_number"
    elif not contiguous:
        status = "conflict"
        reason = "terminal_gap"
    else:
        status = "supported"
        reason = ""
    scope = ((None, None, table_bbox),) if status == "supported" else ()
    result = []
    coded_numbers = iter(numbers)
    for row in rows:
        number = next(coded_numbers) if row.code else None
        issues = list(row.order_issues)
        if row.code and reason and reason not in issues:
            issues.append(reason)
        result.append(replace(
            row,
            order=number if status == "supported" else None,
            order_status=status,
            order_scope=scope,
            order_issues=tuple(dict.fromkeys(issues)),
        ))
    return result


def _parse_view(scene: CadScene, view_primitives: list[dict[str, Any]], view_id: str,
                tolerance: float, bounds: Sequence[float] | None,
                semantics: SemanticProfile) -> tuple[list[_ParsedTable], list[dict[str, Any]]]:
    horizontal, vertical = _view_segments(view_primitives, tolerance, bounds)
    texts: list[_Text] = []
    for primitive in view_primitives:
        if "text" not in primitive:
            continue
        point = primitive["points"][0]
        x, y = _clean(point[0]), _clean(point[1])
        if bounds is not None and not (
            bounds[0] - tolerance <= x <= bounds[2] + tolerance
            and bounds[1] - tolerance <= y <= bounds[3] + tolerance
        ):
            continue
        x0, y0, x1, y1 = primitive["bbox"]
        raw = str(primitive.get("text") or "")
        texts.append(_Text(
            raw=raw,
            text=normalize("NFKC", raw).strip(),
            x=x,
            y=y,
            bbox=(float(x0), float(y0), float(x1), float(y1)),
            handle=str(primitive["handle"]),
            entity_id=str(primitive["entity_id"]),
            instance_id=str(primitive["instance_id"]),
            occurrence_id=str(primitive["occurrence_id"]),
            view_id=view_id,
            height=float(primitive.get("height") or 0.0),
            layer=str(primitive.get("layer") or ""),
        ))

    parsed: list[_ParsedTable] = []
    unresolved: list[dict[str, Any]] = []
    titles = [(text, match) for text in texts
              if (match := cad_access_header(text.text, semantics)) is not None]
    for title, match in titles:
        inverter = normalize("NFKC", match[1]).strip()
        found = _find_top(horizontal, vertical, title, tolerance)
        if found is None:
            unresolved.append(dict(
                reason="table_grid_unresolved", inverter=inverter,
                layout=scene.layout, bbox=title_bbox(title), view_id=view_id,
            ))
            continue
        bottom, left, right, top, cuts = found
        header_bottom = _header_bottom(horizontal, top, bottom, left, right, tolerance)
        if header_bottom is None:
            unresolved.append(dict(
                reason="missing_header", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id,
            ))
            continue
        header_columns: list[tuple[float, float, list[_Text]]] = []
        for start, end in zip(cuts, cuts[1:]):
            header_columns.append((start, end, _cell_texts(
                texts, start, end, header_bottom, top, tolerance,
            )))

        headers: dict[str, str] = {}
        columns: dict[str, tuple[float, float]] = {}
        duplicate_headers: list[str] = []
        for start, end, found_headers in header_columns:
            if not found_headers:
                continue
            if len(found_headers) != 1:
                unresolved.append(dict(
                    reason="ambiguous_header", inverter=inverter, layout=scene.layout,
                    bbox=(start, header_bottom, end, top), view_id=view_id,
                    handles=[item.handle for item in found_headers],
                ))
                continue
            header = found_headers[0]
            name = header.text
            field_name: str | None
            if is_sequence_header(name, semantics):
                field_name = "sequence"
            else:
                field_name = header_field(name, semantics)
            if field_name is None:
                continue
            if field_name in columns:
                duplicate_headers.append(field_name)
                continue
            headers[field_name] = name
            columns[field_name] = (start, end)

        required = ("sequence", "string", "mppt")
        missing = [name for name in required if name not in columns]
        if duplicate_headers:
            unresolved.append(dict(
                reason="duplicate_header", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id, fields=duplicate_headers,
            ))
            continue
        if missing:
            unresolved.append(dict(
                reason="missing_header", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id, fields=missing,
            ))
            continue

        sequence_left, sequence_right = columns["sequence"]
        sequence_x = (sequence_left + sequence_right) / 2
        row_levels = _levels_covering(horizontal, sequence_x, bottom, header_bottom, tolerance)
        row_levels = [level for level in row_levels if level <= header_bottom + tolerance]
        if header_bottom not in row_levels and any(abs(level - header_bottom) <= tolerance for level in row_levels):
            row_levels = [header_bottom if abs(level - header_bottom) <= tolerance else level
                          for level in row_levels]
        if len(row_levels) < 2:
            unresolved.append(dict(
                reason="table_rows_unresolved", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id,
            ))
            continue

        rows: list[CadAccessRow] = []
        table_issues: list[str] = []
        terminal_present = "terminal" in columns
        if not terminal_present:
            table_issues.append("no_terminal_column")
        for row_top, row_bottom in zip(row_levels, row_levels[1:]):
            if row_top - row_bottom <= tolerance:
                continue
            row_mid = (row_top + row_bottom) / 2
            row_issues: list[str] = []
            handles: list[str] = []
            entity_ids: list[str] = []
            occurrence_ids: list[str] = []
            text_boxes: list[Rect] = []

            def read_column(field_name: str) -> list[_Text]:
                column_left, column_right = columns[field_name]
                cell = _cell_y(
                    horizontal, (column_left + column_right) / 2, row_mid,
                    bottom, header_bottom, tolerance,
                )
                if cell is None:
                    return []
                return _cell_texts(texts, column_left, column_right, cell[0], cell[1], tolerance)

            sequence_cells = read_column("sequence")
            sequence = sequence_cells[0].text if len(sequence_cells) == 1 else ""
            if len(sequence_cells) != 1:
                row_issues.append("missing_sequence" if not sequence_cells else "ambiguous_sequence")
            for item in sequence_cells:
                handles.append(item.handle)
                entity_ids.append(item.entity_id)
                occurrence_ids.append(item.occurrence_id)
                text_boxes.append(item.bbox)

            string_cells = read_column("string")
            code = ""
            if len(string_cells) > 1:
                row_issues.append("ambiguous_string")
            elif string_cells:
                label = string_cells[0]
                handles.append(label.handle)
                entity_ids.append(label.entity_id)
                occurrence_ids.append(label.occurrence_id)
                text_boxes.append(label.bbox)
                parsed_code = string_id_for(label.text, inverter, semantics)
                if parsed_code is None:
                    row_issues.append("invalid_string")
                else:
                    code = parsed_code

            mppt_cells = read_column("mppt")
            mppt_values = [(item, cad_mppt(item.text, semantics)) for item in mppt_cells]
            valid_mppt = [(item, value) for item, value in mppt_values if value is not None]
            if len(mppt_cells) != len(valid_mppt):
                row_issues.append("unexpected_mppt_cell_text")
            mppt = ""
            if not mppt_cells:
                row_issues.append("missing_mppt")
            elif len(valid_mppt) == 1 and len(mppt_cells) == 1:
                mppt = str(valid_mppt[0][1])
                handles.append(valid_mppt[0][0].handle)
                entity_ids.append(valid_mppt[0][0].entity_id)
                occurrence_ids.append(valid_mppt[0][0].occurrence_id)
                text_boxes.append(valid_mppt[0][0].bbox)
            else:
                row_issues.append("ambiguous_mppt" if len(valid_mppt) > 1 else "invalid_mppt")

            count: int | None = None
            if "count" in columns:
                count_cells = read_column("count")
                parsed_counts: list[tuple[_Text, int]] = []
                for item in count_cells:
                    value = cad_count(item.text, semantics)
                    if value is None and is_count_value(item.text, semantics):
                        value = int(item.text)
                    if value is not None:
                        parsed_counts.append((item, value))
                if len(parsed_counts) == 1 and len(count_cells) == 1:
                    count = parsed_counts[0][1]
                    handles.append(parsed_counts[0][0].handle)
                    entity_ids.append(parsed_counts[0][0].entity_id)
                    occurrence_ids.append(parsed_counts[0][0].occurrence_id)
                    text_boxes.append(parsed_counts[0][0].bbox)
                elif code:
                    row_issues.append("ambiguous_count" if len(parsed_counts) > 1 else "missing_count")
            elif code:
                row_issues.append("missing_count_header")

            terminal = ""
            if terminal_present:
                terminal_cells = read_column("terminal")
                if len(terminal_cells) == 1 and is_terminal_value(terminal_cells[0].text):
                    terminal = terminal_cells[0].text
                    handles.append(terminal_cells[0].handle)
                    entity_ids.append(terminal_cells[0].entity_id)
                    occurrence_ids.append(terminal_cells[0].occurrence_id)
                    text_boxes.append(terminal_cells[0].bbox)
                elif code:
                    row_issues.append("missing_terminal" if not terminal_cells else "invalid_terminal")

            rows.append(CadAccessRow(
                inverter=inverter,
                code=_clean_text(code),
                mppt=mppt,
                terminal=terminal,
                count=count,
                order=None,
                bbox=_union_rects(_rect((left, row_bottom, right, row_top)), *text_boxes)
                if text_boxes else _rect((left, row_bottom, right, row_top)),
                sequence=_clean_text(sequence),
                order_status="not_checked",
                order_scope=(),
                order_issues=(),
                issues=tuple(dict.fromkeys(row_issues)),
                evidence=dict(
                    handles=tuple(dict.fromkeys(handles)),
                    entity_ids=tuple(dict.fromkeys(entity_ids)),
                    occurrence_ids=tuple(dict.fromkeys(occurrence_ids)),
                    view_id=view_id,
                ),
            ))
        if not rows:
            unresolved.append(dict(
                reason="table_rows_unresolved", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id,
            ))
            continue
        if rows and not any(row.code for row in rows):
            unresolved.append(dict(
                reason="no_printed_strings", inverter=inverter, layout=scene.layout,
                bbox=(left, bottom, right, top), view_id=view_id,
            ))
            continue

        table_bbox = _rect((left, bottom, right, top))
        rows = _with_order(rows, terminal_present=terminal_present, table_bbox=table_bbox)
        severe = {
            "ambiguous_mppt", "ambiguous_count", "duplicate_terminal_number", "terminal_gap",
        }
        has_severe = any(severe.intersection(row.issues) or severe.intersection(row.order_issues)
                         for row in rows)
        grid_segments = [
            segment for segment in horizontal
            if bottom - tolerance <= segment.fixed <= top + tolerance
            and segment.high >= left - tolerance and segment.low <= right + tolerance
        ] + [
            segment for segment in vertical
            if left - tolerance <= segment.fixed <= right + tolerance
            and segment.high >= bottom - tolerance and segment.low <= top + tolerance
        ]
        entity_ids = list(dict.fromkeys(
            [title.entity_id]
            + [item for row in rows for item in row.evidence.get("entity_ids", ())]
            + [segment.entity_id for segment in grid_segments]
        ))
        handles = list(dict.fromkeys(
            [title.handle]
            + [item for row in rows for item in row.evidence.get("handles", ())]
            + [segment.handle for segment in grid_segments]
        ))
        occurrence_ids = list(dict.fromkeys(
            [title.occurrence_id]
            + [item for row in rows for item in row.evidence.get("occurrence_ids", ())]
            + [segment.occurrence_id for segment in grid_segments]
        ))
        evidence_bbox = _union_rects(
            table_bbox, title.bbox, *(row.bbox for row in rows),
        )
        table = CadAccessTable(
            inverter=inverter,
            bbox=evidence_bbox,
            headers=headers,
            rows=rows,
            issues=tuple(dict.fromkeys(table_issues)),
            evidence=dict(
                handles=tuple(handles),
                entity_ids=tuple(entity_ids),
                occurrence_ids=tuple(occurrence_ids),
                title=dict(handle=title.handle, entity_id=title.entity_id,
                           instance_id=title.instance_id, occurrence_id=title.occurrence_id),
                columns={name: [start, end] for name, (start, end) in columns.items()},
                header_bottom=header_bottom,
                cuts=cuts,
                view_id=view_id,
            ),
            physical_id=f"cad-table:{title.instance_id}|{title.entity_id}",
            views=(view_id,),
            status="unresolved" if has_severe else "supported",
        )
        parsed.append(_ParsedTable(table, view_id, set(occurrence_ids)))
    return parsed, unresolved


def _clean_text(value: str) -> str:
    return normalize("NFKC", value).strip()


def title_bbox(title: _Text) -> Rect:
    return title.bbox


def _merge_views(parsed: list[_ParsedTable], unresolved: list[dict[str, Any]]) -> list[CadAccessTable]:
    groups: dict[str, list[_ParsedTable]] = defaultdict(list)
    for item in parsed:
        groups[item.table.physical_id].append(item)
    tables: list[CadAccessTable] = []
    for physical_id, items in sorted(groups.items()):
        items.sort(key=lambda item: item.view_id)
        canonical = items[0].table
        views = tuple(sorted({item.view_id for item in items}))
        signatures = {
            (
                tuple(sorted(item.table.headers.items())),
                tuple((row.sequence, row.code, row.mppt, row.terminal, row.count) for row in item.table.rows),
            )
            for item in items
        }
        status = canonical.status
        issues = canonical.issues
        if len(signatures) > 1:
            status = "conflict"
            issues = tuple(dict.fromkeys((*issues, "inconsistent_repeated_view")))
        tables.append(replace(
            canonical,
            views=views,
            status=status,
            issues=issues,
            evidence={**canonical.evidence,
                      "views": [
                          dict(view_id=item.view_id,
                               occurrence_ids=sorted(item.occurrence_ids),
                               bbox=[item.table.bbox[0], item.table.bbox[1], item.table.bbox[2], item.table.bbox[3]])
                          for item in items
                      ]},
        ))

    by_inverter: dict[str, list[CadAccessTable]] = defaultdict(list)
    for table in tables:
        by_inverter[table.inverter.casefold()].append(table)
    result: list[CadAccessTable] = []
    for group in by_inverter.values():
        if len({table.physical_id for table in group}) > 1:
            for table in group:
                result.append(replace(
                    table,
                    status="conflict",
                    issues=tuple(dict.fromkeys((*table.issues, "duplicate_inverter_table"))),
                ))
                unresolved.append(dict(
                    reason="duplicate_inverter_table", inverter=table.inverter,
                    physical_id=table.physical_id, bbox=table.bbox,
                    views=list(table.views),
                ))
        else:
            result.extend(group)
    result.sort(key=lambda table: (table.bbox[1], table.bbox[0], table.inverter, table.physical_id))
    return result


def observe_access(
    scene: CadScene,
    *,
    bounds: Sequence[float] | None = None,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> CadAccessObservation:
    """Read native CAD access tables without treating business sequence as terminals."""
    profile = resolve_profile(semantics)
    tolerance = _scene_tolerance(scene)
    selected = tuple(float(value) for value in bounds) if bounds is not None else None
    by_view: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for primitive in scene.primitives:
        if selected is not None and not _overlap(primitive["bbox"], selected, tolerance):
            continue
        by_view[str(primitive["view_id"])].append(primitive)
    parsed: list[_ParsedTable] = []
    unresolved: list[dict[str, Any]] = []
    for view_id, primitives in sorted(by_view.items()):
        view_parsed, view_unresolved = _parse_view(
            scene, primitives, view_id, tolerance, selected, profile,
        )
        parsed.extend(view_parsed)
        unresolved.extend(view_unresolved)
    tables = _merge_views(parsed, unresolved)
    return CadAccessObservation(
        tables=tables,
        unresolved=unresolved,
        layout=scene.layout,
        unit_id=scene.source_id,
    )


def cross_check_wiring(
    access_observation: CadAccessObservation,
    routes: Iterable[Any],
) -> list[dict[str, Any]]:
    """Expose conflicts between printed string counts and recovered CAD members."""
    by_code: dict[str, list[Any]] = defaultdict(list)
    for route in routes:
        by_code[str(route.code).strip().upper()].append(route)
    conflicts: list[dict[str, Any]] = []
    for table in access_observation.tables:
        for row in table.rows:
            if not row.code or row.count is None:
                continue
            matches = by_code.get(row.code.strip().upper(), [])
            for route in matches:
                observed = len(route.panels)
                if observed == row.count:
                    continue
                conflicts.append(dict(
                    field="count",
                    code=row.code,
                    inverter=row.inverter,
                    expected=row.count,
                    observed=observed,
                    table_bbox=row.bbox,
                    route_bbox=tuple(route.bbox),
                    physical_id=table.physical_id,
                ))
    return conflicts
