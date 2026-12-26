"""Independent verification of access tables printed as embedded raster images.

The extractor in :mod:`pv_topology.extract.access.raster_table` supplies only
low-level image segmentation and OCR primitives.  This module performs its own
column-role inference, dual-read verification, physical-grid validation and
port-order ranking so a rendered table is never trusted as an answer source.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import re
from typing import Any, Literal

import cv2
import numpy as np
import pymupdf

from pv_topology.engineering.access import OrderStatus, Row
from pv_topology.extract.access.raster_table import (
    _Cell,
    _ImageMapping,
    _column_boundaries,
    _column_row_boundaries,
    _line_masks,
    _ocr_frames,
    _pixmap_grayscale,
    _prepare_cell,
    _reference,
    _table_bands,
)
from pv_topology.extract.semantics import compact_text


_CODE_WHITELIST = "ABCDEFGHJKLMNPQRSTUVWXYZ0123456789-_/() "
_STRING_WHITELIST = _CODE_WHITELIST
_MPPT_WHITELIST = "MPT0123456789"
_TERMINAL_WHITELIST = "PV0123456789"
_INTEGER_WHITELIST = "0123456789"
_DIGIT_FOLD = str.maketrans(
    {"O": "0", "Q": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2"}
)
_REQUIRED_FIELDS = ("inverter", "mppt", "terminal", "string", "count")
_DENSE_FIELDS = ("terminal", "string", "count")
_CONFLICT_ISSUES = frozenset(
    {
        "count_ocr_conflict",
        "duplicate_mppt_parent",
        "duplicate_string_code",
        "duplicate_terminal_number",
        "empty_string_positive_count",
        "inverter_ocr_conflict",
        "mppt_ocr_conflict",
        "mppt_row_order_conflict",
        "mppt_terminal_order_conflict",
        "multiple_blocks_same_page",
        "sequence_ocr_conflict",
        "string_count_conflict",
        "string_group_conflict",
        "string_ocr_conflict",
        "terminal_ocr_conflict",
    }
)


@dataclass(frozen=True)
class RasterFieldReading:
    """Original and normalized readings for one printed raster cell."""

    field: str
    raw: tuple[str, ...]
    normalized: tuple[str | None, ...]
    bbox: tuple[float, float, float, float]
    source_ref: dict[str, Any]


@dataclass(frozen=True)
class RasterSlot:
    """One physical input-terminal row and the evidence used to interpret it."""

    page: int
    bbox: tuple[float, float, float, float]
    source_ref: dict[str, Any]
    inverter: str | None
    mppt: str | None
    terminal: str | None
    printed_string: str | None
    candidate_strings: tuple[str, ...]
    count: int | None
    usage_status: Literal["used", "unused", "unknown"]
    order: int | None
    order_status: OrderStatus
    issues: tuple[str, ...]
    readings: tuple[RasterFieldReading, ...]


@dataclass(frozen=True)
class RasterAccessObservation:
    """Rows plus cell-level evidence and unresolved table observations."""

    rows: tuple[Row, ...]
    slots: tuple[RasterSlot, ...]
    unresolved: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class _ParsedString:
    group: str
    suffix: str

    @property
    def code(self) -> str:
        return f"{self.group} {self.suffix}"


@dataclass(frozen=True)
class _CellEvidence:
    field: str
    cell: _Cell
    raw: tuple[str, ...]
    normalized: tuple[str | None, ...]
    value: str | None
    status: Literal["blank", "agreed", "conflict", "unresolved"]

    @property
    def candidates(self) -> tuple[str, ...]:
        values = tuple(dict.fromkeys(value for value in self.normalized if value is not None))
        if self.value is None:
            return values
        selected = _normalized_identity(self.field, self.value)
        return tuple(
            value
            for value in values
            if value == self.value or _normalized_identity(self.field, value) != selected
        )


@dataclass
class _TableLayout:
    index: int
    mapping: _ImageMapping
    gray: np.ndarray
    horizontal: np.ndarray
    vertical: np.ndarray
    band: tuple[int, int, int, int]
    columns: list[int]
    column_cells: list[list[_Cell]]
    header_candidates: dict[int, tuple[str, int]]
    first_row_tall: bool
    has_header: bool = False
    schema: dict[str, int] | None = None
    probe: dict[tuple[int, int], str] | None = None
    aligned: bool = False

    @property
    def start(self) -> int:
        return 1 if self.has_header else 0


@dataclass
class _PhysicalRow:
    index: int
    bbox_px: tuple[int, int, int, int]
    cells: dict[str, _Cell]
    cell_indices: dict[str, int]
    evidence: dict[str, _CellEvidence]


@dataclass
class _Block:
    layout: _TableLayout
    rows: list[_PhysicalRow]
    inverter_cell_index: int | None
    inverter_evidence: _CellEvidence | None
    inverter: str | None
    scope_ref: dict[str, Any]


def _normalize_group(text: str) -> str | None:
    cleaned = [char for char in text.upper() if char.isascii() and char.isalnum()]
    compact = "".join(cleaned)
    if not 2 <= len(compact) <= 13:
        return None
    for split in range(1, min(9, len(compact))):
        prefix, suffix = compact[:split], compact[split:]
        if not prefix.isalpha() or not 1 <= len(suffix) <= 5:
            continue
        folded = suffix.translate(_DIGIT_FOLD)
        if not folded.isdigit():
            continue
        if not any(char.isdigit() for char in suffix) and len(suffix) < 2:
            continue
        if int(folded) == 0:
            continue
        return f"{prefix}{folded}"
    return None


def _numeric_tail(text: str, *, allow_single_terminal_i: bool = False) -> str | None:
    if not text or len(text) > 5:
        return None
    if text.isdigit():
        return text
    folded = text.translate(_DIGIT_FOLD)
    if not folded.isdigit():
        return None
    if any(char.isdigit() for char in text):
        non_digits = {char for char in text if not char.isdigit()}
        single_mixed = (
            allow_single_terminal_i
            and len(text) == 2
            and non_digits <= {"I", "L", "S", "B", "Z"}
            and sum(char.isdigit() for char in text) == 1
        )
        if not non_digits <= {"O", "Q"} and not single_mixed:
            return None
    return folded


def _normalize_mppt(text: str) -> str | None:
    compact = "".join(char for char in text.upper() if char.isascii() and char.isalnum())
    match = re.fullmatch(r"(?:MPPT|MPT|MPP|MP)([A-Z0-9]{1,4})", compact)
    if match is None:
        return None
    digits = _numeric_tail(match.group(1))
    if digits is None:
        return None
    number = int(digits)
    return f"MPPT{number}" if 0 < number <= 999 else None


def _normalize_terminal(text: str, *, pv_style: bool) -> str | None:
    compact = "".join(char for char in text.upper() if char.isascii() and char.isalnum())
    if compact.startswith("PV"):
        digits = _numeric_tail(compact[2:])
        if digits is None:
            return None
        number = int(digits)
        return f"PV{number:02d}" if 0 < number <= 999 else None
    if pv_style:
        return None
    digits = _numeric_tail(compact)
    if digits is None:
        return None
    number = int(digits)
    return str(number) if 0 < number <= 999 else None


def _normalize_suffix(text: str) -> str | None:
    compact = "".join(char for char in text.upper() if char.isascii() and char.isalnum())
    match = re.fullmatch(r"([A-Z]{1,6})([A-Z0-9]{1,5})", compact)
    if match is None:
        return None
    prefix, tail = match.groups()
    digits = _numeric_tail(tail, allow_single_terminal_i=True)
    if digits is None:
        return None
    number = int(digits)
    if number <= 0:
        return None
    return f"{prefix}{number:02d}" if number < 100 else f"{prefix}{number}"


def _parse_string(text: str) -> _ParsedString | None:
    parts = text.split()
    if len(parts) == 2 and (group := _normalize_group(parts[0])):
        if not parts[1][0].isalpha():
            return None
        suffix = _normalize_suffix(parts[1])
        return _ParsedString(group, suffix) if suffix else None
    compact = "".join(char for char in text.upper() if char.isascii() and char.isalnum())
    if len(compact) < 5 or len(compact) > 20:
        return None
    for split in range(2, min(len(compact) - 1, 11)):
        group = _normalize_group(compact[:split])
        if group is None:
            continue
        suffix = _normalize_suffix(compact[split:])
        if suffix is not None:
            return _ParsedString(group, suffix)
    return None


def _normalize_string(text: str) -> str | None:
    parsed = _parse_string(text)
    return parsed.code if parsed is not None else None


def _normalize_integer(text: str) -> str | None:
    stripped = text.strip().strip(" \"'‘’“”,.;:")
    if not stripped or re.search(r"[.,]", stripped):
        return None
    compact = "".join(char for char in stripped.upper() if char.isascii() and char.isalnum())
    if not 1 <= len(compact) <= 6:
        return None
    digits = _numeric_tail(compact)
    return str(int(digits)) if digits is not None else None


def _normalize_field(field: str, text: str) -> str | None:
    if field == "inverter":
        return _normalize_group(text)
    if field == "mppt":
        return _normalize_mppt(text)
    if field == "terminal":
        return _normalize_terminal(text, pv_style=text.upper().find("PV") >= 0)
    if field == "string":
        return _normalize_string(text)
    if field in {"count", "seq"}:
        return _normalize_integer(text)
    return None


def _normalized_identity(field: str, value: str) -> tuple[Any, ...]:
    if field in {"inverter", "string"}:
        first = value.split()[0]
        match = re.fullmatch(r"([A-Z]+)(\d+)", first)
        if match is not None:
            group_identity: tuple[Any, ...] = (match.group(1), int(match.group(2)))
            if field == "inverter":
                return (field, group_identity)
            suffix = value.split()[1] if len(value.split()) > 1 else ""
            suffix_match = re.fullmatch(r"([A-Z]+)(\d+)", suffix)
            suffix_identity = (
                (suffix_match.group(1), int(suffix_match.group(2)))
                if suffix_match is not None
                else suffix
            )
            return (field, group_identity, suffix_identity)
    return (field, value)


def _header_field(text: str) -> tuple[str | None, int]:
    normalized = compact_text(text)
    if not normalized:
        return None, 0

    if "序号" in normalized or normalized in {"seq", "sequence", "no", "number"}:
        return "seq", 80
    if "mppt" in normalized or "mttp" in normalized or "tracker" in normalized:
        return "mppt", 80
    if ("端子" in normalized and ("编号" in normalized or "输入" in normalized)) or (
        "直流" in normalized and "输入" in normalized and "编号" in normalized
    ):
        return "terminal", 85
    excluded_capacity = any(token in normalized for token in ("容量", "kwp", "接入", "总", "配比"))
    if not excluded_capacity:
        if "数量" in normalized and any(token in normalized for token in ("组件", "光伏", "块")):
            return "count", 85
        if ("组串" in normalized or ("组" in normalized and "串" in normalized)) and any(
            token in normalized for token in ("编号", "编", "号")
        ):
            return "string", 80
        if any(token in normalized for token in ("型号", "功率", "kw", "容量")):
            return None, 0
        if ("逆变" in normalized or ("变" in normalized and "器" in normalized)) and (
            "编号" in normalized or "器" in normalized
        ):
            return "inverter", 75
    return None, 0


def _first_row_is_tall(layout: _TableLayout) -> bool:
    ratios = []
    for cells in layout.column_cells:
        heights = [cell.bbox_px[3] - cell.bbox_px[1] for cell in cells]
        if len(heights) >= 3:
            median = sorted(heights[1:])[len(heights[1:]) // 2]
            if median > 0:
                ratios.append(heights[0] / median)
    return bool(ratios) and sorted(ratios)[len(ratios) // 2] >= 1.45


def _build_layouts(page: pymupdf.Page) -> tuple[list[_TableLayout], list[dict[str, Any]]]:
    document = page.parent
    if document is None:
        return [], [{"reason": "raster_page_document_unavailable"}]
    page_number = page.number + 1
    a, b, c, d, e, f = page.rotation_matrix
    layouts: list[_TableLayout] = []
    unresolved: list[dict[str, Any]] = []
    for info in page.get_image_info(xrefs=True):
        gray = _pixmap_grayscale(document, info)
        if gray is None or gray.shape[0] < 120 or gray.shape[1] < 160:
            continue
        mapping = _ImageMapping(
            page=page_number,
            width=gray.shape[1],
            height=gray.shape[0],
            bbox=_bbox(info),
            rotation=(a, b, c, d, e, f),
            xref=info.get("xref"),
        )
        _, horizontal, vertical = _line_masks(gray)
        for band in _table_bands(horizontal, vertical):
            x0, y0, x1, y1 = band
            columns = _column_boundaries(vertical, x0, y0, x1, y1)
            if len(columns) < 2:
                continue
            column_cells: list[list[_Cell]] = []
            for left, right in zip(columns, columns[1:]):
                boundaries = _column_row_boundaries(horizontal, left, right, y0, y1)
                if len(boundaries) < 2:
                    column_cells = []
                    break
                column_cells.append(
                    [
                        _prepare_cell(gray, left, top, right, bottom)
                        for top, bottom in zip(boundaries, boundaries[1:])
                    ]
                )
            if not column_cells:
                continue
            layout = _TableLayout(
                index=len(layouts),
                mapping=mapping,
                gray=gray,
                horizontal=horizontal,
                vertical=vertical,
                band=band,
                columns=columns,
                column_cells=column_cells,
                header_candidates={},
                first_row_tall=False,
            )
            layout.first_row_tall = _first_row_is_tall(layout)
            layouts.append(layout)
    return layouts, unresolved


def _cell_key(layout: _TableLayout, column: int, cell: int) -> tuple[int, int, int]:
    return layout.index, column, cell


def _read_headers(layouts: list[_TableLayout]) -> str | None:
    entries: list[tuple[tuple[int, int, int], np.ndarray]] = []
    entries_by_layout: dict[int, list[tuple[tuple[int, int, int], np.ndarray]]] = defaultdict(list)
    for layout in layouts:
        for column, cells in enumerate(layout.column_cells):
            cell = cells[0] if cells else None
            if cell is not None and not cell.blank and cell.frame is not None:
                entry = (_cell_key(layout, column, 0), cell.frame)
                entries.append(entry)
                entries_by_layout[layout.index].append(entry)
    if not entries:
        return None
    first, error = _ocr_frames(entries, language="chi_sim+eng", psm="6", timeout=45)
    if error is not None:
        return error
    combined: dict[tuple[int, int], tuple[str | None, int]] = {}
    for key, text in first.items():
        layout_index, column, cell_index = key
        if cell_index != 0:
            continue
        combined[(layout_index, column)] = _header_field(text)
    second_entries: list[tuple[tuple[int, int, int], np.ndarray]] = []
    for layout in layouts:
        layout_fields = {
            field
            for column in range(len(layout.column_cells))
            for field, _ in [combined.get((layout.index, column), (None, 0))]
            if field is not None
        }
        if len(layout_fields) < 4 and (layout.first_row_tall or len(layout_fields) >= 2):
            second_entries.extend(entries_by_layout[layout.index])
    if second_entries:
        second, second_error = _ocr_frames(second_entries, language="chi_sim+eng", psm="11", timeout=45)
        if second_error is not None:
            return second_error
        for key, text in second.items():
            layout_index, column, cell_index = key
            if cell_index != 0:
                continue
            field, score = _header_field(text)
            previous_field, previous_score = combined.get((layout_index, column), (None, 0))
            if field is not None and score > previous_score:
                combined[(layout_index, column)] = (field, score)
    for layout in layouts:
        best_by_field: dict[str, tuple[int, int]] = {}
        for column in range(len(layout.column_cells)):
            field, score = combined.get((layout.index, column), (None, 0))
            if field is None:
                continue
            if field not in best_by_field or score > best_by_field[field][0]:
                best_by_field[field] = (score, column)
        layout.header_candidates = {
            column: (field, score)
            for field, (score, column) in best_by_field.items()
        }
    return None


def _probe_layouts(layouts: list[_TableLayout]) -> str | None:
    entries: list[tuple[tuple[int, int, int], np.ndarray]] = []
    for layout in layouts:
        for column, cells in enumerate(layout.column_cells):
            for cell_index, cell in enumerate(cells):
                if not cell.blank and cell.frame is not None:
                    entries.append((_cell_key(layout, column, cell_index), cell.frame))
    if not entries:
        return None
    texts, error = _ocr_frames(entries, language="eng", psm="8", timeout=60)
    if error is not None:
        return error
    for layout in layouts:
        layout.probe = {
            (column, cell_index): texts.get((layout.index, column, cell_index), "")
            for column in range(len(layout.column_cells))
            for cell_index in range(len(layout.column_cells[column]))
        }
    return None


def _column_scores(layout: _TableLayout, start: int) -> dict[str, list[tuple[int, int, int, float]]]:
    physical_rows = max((len(cells) - start for cells in layout.column_cells), default=0)
    scores: dict[str, list[tuple[int, int, int, float]]] = defaultdict(list)
    for column, cells in enumerate(layout.column_cells):
        values = [
            layout.probe.get((column, cell_index), "") if layout.probe is not None else ""
            for cell_index in range(start, len(cells))
            if not cells[cell_index].blank
        ]
        values = [value for value in values if value.strip()]
        if not values:
            continue
        matchers: dict[str, int] = {
            "inverter": sum(_normalize_group(value) is not None for value in values),
            "mppt": sum(_normalize_mppt(value) is not None for value in values),
            "terminal_pv": sum(_normalize_terminal(value, pv_style=True) is not None for value in values),
            "terminal_numeric": sum(_normalize_terminal(value, pv_style=False) is not None for value in values),
            "string": sum(_parse_string(value) is not None for value in values),
            "integer": sum(_normalize_integer(value) is not None for value in values),
        }
        merged_ratio = (len(cells) - start) / max(1, physical_rows)
        for kind, matched in matchers.items():
            ratio = matched / len(values)
            if kind == "inverter" and merged_ratio > 0.8:
                ratio *= 0.5
            scores[kind].append((column, matched, len(values), ratio))
    return scores


def _best_column(
    scores: Sequence[tuple[int, int, int, float]],
    *,
    minimum_ratio: float,
    predicate=lambda column: True,
) -> int | None:
    choices = [
        (ratio, matched, -column, column)
        for column, matched, _, ratio in scores
        if matched and ratio >= minimum_ratio and predicate(column)
    ]
    return max(choices)[3] if choices else None


def _infer_schema(layout: _TableLayout, start: int) -> dict[str, int]:
    scores = _column_scores(layout, start)
    schema: dict[str, int] = {}

    mppt = _best_column(scores["mppt"], minimum_ratio=0.50)
    if mppt is not None:
        schema["mppt"] = mppt
    terminal = _best_column(
        scores["terminal_pv"],
        minimum_ratio=0.60,
        predicate=lambda column: mppt is None or column > mppt,
    )
    if terminal is None:
        terminal = _best_column(
            scores["terminal_numeric"],
            minimum_ratio=0.80,
            predicate=lambda column: (mppt is None or column > mppt)
            and all(column != value for value in schema.values()),
        )
    if terminal is not None:
        schema["terminal"] = terminal
    string_column = _best_column(
        scores["string"],
        minimum_ratio=0.50,
        predicate=lambda column: (terminal is None or column > terminal)
        and all(column != value for value in schema.values()),
    )
    if string_column is not None:
        schema["string"] = string_column

    if terminal is not None:
        count_candidates = [
            (column, ratio, matched)
            for column, matched, _, ratio in scores["integer"]
            if matched
            and ratio >= 0.55
            and column > (string_column if string_column is not None else terminal)
            and column not in schema.values()
        ]
        if count_candidates:
            schema["count"] = min(count_candidates, key=lambda item: item[0])[0]

    inverter = _best_column(
        scores["inverter"],
        minimum_ratio=0.60,
        predicate=lambda column: mppt is None or column < mppt,
    )
    if inverter is not None:
        schema["inverter"] = inverter

    if inverter is not None:
        physical_rows = len(layout.column_cells[terminal]) - start if terminal is not None else 0
        if physical_rows > 0 and layout.probe is not None:
            seq_candidates = []
            for column, matched, values, ratio in scores["integer"]:
                cells = layout.column_cells[column]
                if column >= inverter or matched < 2 or ratio < 0.70:
                    continue
                if len(cells) - start != physical_rows:
                    continue
                if sum(not cell.blank for cell in cells[start:]) != physical_rows:
                    continue
                seq_candidates.append((column, ratio, matched))
            if seq_candidates:
                schema["seq"] = max(seq_candidates, key=lambda item: (item[1], item[2], -item[0]))[0]
    return schema


def _header_mapping(layout: _TableLayout) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for column, (field, _) in layout.header_candidates.items():
        mapping.setdefault(field, column)
    return mapping


def _schema_is_ordered(schema: dict[str, int]) -> bool:
    if not set(_REQUIRED_FIELDS) <= set(schema):
        return False
    if len(set(schema.values())) != len(schema):
        return False
    required = [schema[field] for field in _REQUIRED_FIELDS]
    if required != sorted(required):
        return False
    return "seq" not in schema or schema["seq"] < schema["inverter"]


def _resolve_table_schemas(layouts: list[_TableLayout]) -> dict[int, str]:
    failures: dict[int, str] = {}
    inferred: dict[int, dict[str, int]] = {}
    header_maps: dict[int, dict[str, int]] = {}
    for layout in layouts:
        probe_hits = sum(
            field is not None
            for column in range(len(layout.column_cells))
            for field in [_normalize_field_from_probe(layout, column)]
        )
        header_count = len({field for field, _ in layout.header_candidates.values()})
        header_hint = header_count >= 3 and probe_hits <= 1
        layout.has_header = bool(
            (layout.first_row_tall and header_count >= 1) or header_hint
        )
        header_map = _header_mapping(layout) if layout.has_header else {}
        header_maps[layout.index] = header_map
        start = layout.start
        data = _infer_schema(layout, start)
        board = dict(data)
        for field, column in header_map.items():
            if field not in board or board[field] == column:
                board[field] = column
            else:
                header_score = _column_field_ratio(layout, start, column, field)
                data_score = _column_field_ratio(layout, start, board[field], field)
                if header_score >= data_score:
                    board[field] = column
        inferred[layout.index] = board

    groups: dict[int, list[_TableLayout]] = defaultdict(list)
    for layout in layouts:
        groups[len(layout.columns) - 1].append(layout)
    for candidates in groups.values():
        headed = [layout for layout in candidates if layout.has_header and header_maps[layout.index]]
        for layout in candidates:
            schema = dict(inferred[layout.index])
            if layout.has_header:
                for field, column in header_maps[layout.index].items():
                    score = _column_field_ratio(layout, layout.start, column, field)
                    if field not in schema or score >= 0.40:
                        schema[field] = column
            elif len(headed) == 1:
                inherited = dict(inferred[headed[0].index])
                for field, column in header_maps[headed[0].index].items():
                    inherited.setdefault(field, column)
                for field, column in inherited.items():
                    inferred_column = schema.get(field)
                    if inferred_column is None:
                        schema[field] = column
                    elif inferred_column != column:
                        layout_score = _column_field_ratio(layout, layout.start, inferred_column, field)
                        header_score = _column_field_ratio(layout, layout.start, column, field)
                        if header_score >= layout_score:
                            schema[field] = column
            else:
                for field in (*_REQUIRED_FIELDS, "seq"):
                    values = {inferred[item.index][field] for item in candidates if field in inferred[item.index]}
                    if len(values) == 1 and field not in schema:
                        schema[field] = next(iter(values))
            if _schema_is_ordered(schema):
                layout.schema = schema
            else:
                failures[layout.index] = "raster_table_schema_unresolved"
    return failures


def _normalize_field_from_probe(layout: _TableLayout, column: int) -> str | None:
    if layout.probe is None:
        return None
    for cell_index, cell in enumerate(layout.column_cells[column]):
        if cell.blank:
            continue
        text = layout.probe.get((column, cell_index), "")
        if _normalize_mppt(text) is not None:
            return "mppt"
        if _normalize_terminal(text, pv_style=True) is not None:
            return "terminal"
        if _parse_string(text) is not None:
            return "string"
        if _normalize_group(text) is not None:
            return "inverter"
        if _normalize_integer(text) is not None:
            return "count"
    return None


def _column_field_ratio(layout: _TableLayout, start: int, column: int, field: str) -> float:
    if layout.probe is None or not 0 <= column < len(layout.column_cells):
        return 0.0
    values = [
        layout.probe.get((column, cell_index), "")
        for cell_index in range(start, len(layout.column_cells[column]))
        if not layout.column_cells[column][cell_index].blank
    ]
    values = [value for value in values if value.strip()]
    if not values:
        return 0.0
    if field == "terminal":
        matched = sum(_normalize_terminal(value, pv_style=True) is not None for value in values)
    else:
        matched = sum(_normalize_field(field, value) is not None for value in values)
    return matched / len(values)


def _read_fields_pass(
    layouts: Sequence[_TableLayout],
    fields: Sequence[str],
    *,
    whitelist: str,
    psm: str,
    keys: set[tuple[int, str, int]] | None = None,
    extra_pad: int = 0,
) -> tuple[dict[tuple[int, str, int], str], str | None]:
    entries: list[tuple[tuple[int, str, int], np.ndarray]] = []
    for layout in layouts:
        if layout.schema is None:
            continue
        for field in fields:
            column = layout.schema.get(field)
            if column is None:
                continue
            for cell_index in range(layout.start, len(layout.column_cells[column])):
                key = (layout.index, field, cell_index)
                if keys is not None and key not in keys:
                    continue
                cell = layout.column_cells[column][cell_index]
                if cell.blank or cell.frame is None:
                    continue
                frame = cell.frame
                if extra_pad:
                    frame = cv2.copyMakeBorder(
                        frame,
                        extra_pad,
                        extra_pad,
                        extra_pad,
                        extra_pad,
                        cv2.BORDER_CONSTANT,
                        value=255,
                    )
                entries.append((key, frame))
    if not entries:
        return {}, None
    texts, error = _ocr_frames(
        entries,
        language="eng",
        whitelist=whitelist,
        psm=psm,
        timeout=60,
    )
    if error is not None:
        return {}, error
    return {key: texts.get(key, "") for key, _ in entries}, None


def _normalize_cell_text(field: str, text: str, *, terminal_pv_style: bool = False) -> str | None:
    if field == "terminal":
        pv_style = terminal_pv_style or "PV" in text.upper()
        return _normalize_terminal(text, pv_style=pv_style)
    return _normalize_field(field, text)


def _read_table_evidence(layouts: Sequence[_TableLayout]) -> tuple[str | None, dict[tuple[int, str, int], _CellEvidence]]:
    raw: dict[tuple[int, str, int], list[str]] = defaultdict(list)
    specs: tuple[tuple[tuple[str, ...], str, tuple[str, ...]], ...] = (
        (("inverter", "string"), _STRING_WHITELIST, ("7", "8")),
        (("mppt",), _MPPT_WHITELIST, ("7", "8")),
        (("terminal",), _TERMINAL_WHITELIST, ("7", "8")),
        (("count",), _INTEGER_WHITELIST, ("6", "7")),
        (("seq",), _INTEGER_WHITELIST, ("7", "8")),
    )
    for fields, whitelist, modes in specs:
        for psm in modes:
            texts, error = _read_fields_pass(layouts, fields, whitelist=whitelist, psm=psm)
            if error is not None:
                return error, {}
            for layout in layouts:
                if layout.schema is None:
                    continue
                for field in fields:
                    column = layout.schema.get(field)
                    if column is None:
                        continue
                    for cell_index in range(layout.start, len(layout.column_cells[column])):
                        cell = layout.column_cells[column][cell_index]
                        key = (layout.index, field, cell_index)
                        if not cell.blank and cell.frame is not None:
                            raw[key].append(texts.get(key, ""))

    terminal_pv_style: dict[int, bool] = {}
    for layout in layouts:
        if layout.schema is None or "terminal" not in layout.schema:
            continue
        terminal_pv_style[layout.index] = any(
            "PV" in text.upper()
            for (layout_index, field, _), values in raw.items()
            if layout_index == layout.index and field == "terminal"
            for text in values
        )

    fallback_keys: dict[tuple[str, ...], set[tuple[int, str, int]]] = defaultdict(set)
    for key, values in raw.items():
        layout_index, field, _ = key
        if field == "seq":
            # Narrow digits can be clipped in both unpadded reads. Re-read the
            # complete sequence together before checking its physical row order.
            fallback_keys[("seq",)].add(key)
            continue
        normalized = tuple(
            _normalize_cell_text(
                field,
                text,
                terminal_pv_style=terminal_pv_style.get(layout_index, False),
            )
            for text in values
        )
        identities = {
            _normalized_identity(field, value)
            for value in normalized
            if value is not None
        }
        if len(identities) != 1 or any(value is None for value in normalized):
            fields = ("inverter", "string") if field in {"inverter", "string"} else (field,)
            fallback_keys[fields].add(key)

    fallback_specs = {
        ("inverter", "string"): (_STRING_WHITELIST, "7"),
        ("mppt",): (_MPPT_WHITELIST, "7"),
        ("terminal",): (_TERMINAL_WHITELIST, "7"),
        ("count",): (_INTEGER_WHITELIST, "7"),
        ("seq",): (_INTEGER_WHITELIST, "8"),
    }
    for fields, keys in fallback_keys.items():
        whitelist, psm = fallback_specs[fields]
        texts, error = _read_fields_pass(
            layouts,
            fields,
            whitelist=whitelist,
            psm=psm,
            keys=keys,
            extra_pad=4 if fields == ("seq",) else 10,
        )
        if error is not None:
            return error, {}
        for key in keys:
            raw[key].append(texts.get(key, ""))
        if fields not in (("inverter", "string"), ("terminal",)):
            continue
        # Tight crops can clip the final glyph in both original reads. A second
        # margin can corroborate a single reading, never break an existing tie.
        single = {key for key in keys if sum(
            _normalize_cell_text(key[1], text, terminal_pv_style=terminal_pv_style[key[0]]) is not None
            for text in raw[key]
        ) == 1}
        if single:
            texts, error = _read_fields_pass(layouts, fields, whitelist=whitelist, psm="6",
                                              keys=single, extra_pad=4)
            if error is not None:
                return error, {}
            for key in single:
                raw[key].append(texts.get(key, ""))

    evidence: dict[tuple[int, str, int], _CellEvidence] = {}
    for layout in layouts:
        if layout.schema is None:
            continue
        for field, column in layout.schema.items():
            for cell_index in range(layout.start, len(layout.column_cells[column])):
                cell = layout.column_cells[column][cell_index]
                key = (layout.index, field, cell_index)
                if cell.blank:
                    evidence[key] = _CellEvidence(field, cell, ("",), (None,), None, "blank")
                    continue
                values = raw.get(key, [])
                normalized = tuple(
                    _normalize_cell_text(
                        field,
                        value,
                        terminal_pv_style=terminal_pv_style.get(layout.index, False),
                    )
                    for value in values
                )
                valid = [value for value in normalized if value is not None]
                counts = Counter(_normalized_identity(field, value) for value in valid)
                value: str | None = None
                status: Literal["blank", "agreed", "conflict", "unresolved"]
                if counts:
                    top_identity, top_count = counts.most_common(1)[0]
                    if top_count >= 2 and top_count > len(valid) - top_count:
                        matching = [
                            item
                            for item in valid
                            if _normalized_identity(field, item) == top_identity
                        ]
                        value = max(matching, key=lambda item: (len(item), item))
                        status = "agreed"
                    elif len(counts) > 1:
                        status = "conflict"
                    else:
                        status = "unresolved"
                else:
                    status = "unresolved"
                evidence[key] = _CellEvidence(field, cell, tuple(values), normalized, value, status)
    return None, evidence


def _cell_at(cells: Sequence[_Cell], start: int, y0: int, y1: int) -> tuple[int, _Cell] | None:
    middle = (y0 + y1) / 2
    for index in range(start, len(cells)):
        cell = cells[index]
        if cell.bbox_px[1] <= middle < cell.bbox_px[3]:
            return index, cell
    return None


def _build_physical_rows(
    layout: _TableLayout,
    evidence: dict[tuple[int, str, int], _CellEvidence],
) -> list[_PhysicalRow]:
    if layout.schema is None:
        return []
    terminal_column = layout.schema["terminal"]
    terminal_cells = layout.column_cells[terminal_column][layout.start:]
    if not terminal_cells:
        return []
    heights = sorted(cell.bbox_px[3] - cell.bbox_px[1] for cell in terminal_cells)
    tolerance = max(8, round(heights[len(heights) // 2] * 0.25))
    aligned = True
    dense_fields = [field for field in (*_DENSE_FIELDS, "seq") if field in layout.schema]
    for field in dense_fields:
        column_rows = layout.column_cells[layout.schema[field]][layout.start:]
        if len(column_rows) != len(terminal_cells):
            aligned = False
            continue
        if any(
            abs(left.bbox_px[1] - right.bbox_px[1]) > tolerance
            or abs(left.bbox_px[3] - right.bbox_px[3]) > tolerance
            for left, right in zip(column_rows, terminal_cells)
        ):
            aligned = False
    layout.aligned = aligned

    rows: list[_PhysicalRow] = []
    for row_index, terminal_cell in enumerate(terminal_cells):
        y0, y1 = terminal_cell.bbox_px[1], terminal_cell.bbox_px[3]
        cells: dict[str, _Cell] = {}
        indices: dict[str, int] = {}
        row_evidence: dict[str, _CellEvidence] = {}
        for field, column in layout.schema.items():
            col_cells = layout.column_cells[column]
            if field in dense_fields:
                actual_index = layout.start + row_index
                found = (actual_index, col_cells[actual_index]) if actual_index < len(col_cells) else None
            else:
                found = _cell_at(col_cells, layout.start, y0, y1)
            if found is None:
                continue
            actual_index, cell = found
            if abs((cell.bbox_px[1] + cell.bbox_px[3]) / 2 - (y0 + y1) / 2) > max(
                tolerance, (cell.bbox_px[3] - cell.bbox_px[1]) / 2
            ):
                continue
            cells[field] = cell
            indices[field] = actual_index
            row_evidence[field] = evidence[(layout.index, field, actual_index)]
        rows.append(
            _PhysicalRow(
                index=row_index,
                bbox_px=terminal_cell.bbox_px,
                cells=cells,
                cell_indices=indices,
                evidence=row_evidence,
            )
        )
    return rows


def _union_bbox(boxes: Iterable[tuple[int, int, int, int]]) -> tuple[int, int, int, int] | None:
    values = list(boxes)
    if not values:
        return None
    return (
        min(box[0] for box in values),
        min(box[1] for box in values),
        max(box[2] for box in values),
        max(box[3] for box in values),
    )


def _bbox(reference: dict) -> tuple[float, float, float, float]:
    left, top, right, bottom = reference["bbox"]
    return left, top, right, bottom


def _block_scope_ref(layout: _TableLayout, rows: Sequence[_PhysicalRow]) -> dict[str, Any]:
    x0, _, x1, _ = layout.band
    y0 = min(row.bbox_px[1] for row in rows)
    y1 = max(row.bbox_px[3] for row in rows)
    return _reference(layout.mapping, (x0, y0, x1, y1))


def _make_blocks(layout: _TableLayout, rows: Sequence[_PhysicalRow]) -> list[_Block]:
    blocks: list[_Block] = []
    current: list[_PhysicalRow] = []
    current_index: int | None = None
    started = False
    for row in rows:
        group_index = row.cell_indices.get("inverter")
        if not started or group_index == current_index:
            current.append(row)
            current_index = group_index
            started = True
            continue
        first = current[0]
        evidence = first.evidence.get("inverter")
        blocks.append(
            _Block(
                layout=layout,
                rows=current,
                inverter_cell_index=current_index,
                inverter_evidence=evidence,
                inverter=evidence.value if evidence is not None and evidence.status == "agreed" else None,
                scope_ref=_block_scope_ref(layout, current),
            )
        )
        current = [row]
        current_index = group_index
    if current:
        evidence = current[0].evidence.get("inverter")
        blocks.append(
            _Block(
                layout=layout,
                rows=current,
                inverter_cell_index=current_index,
                inverter_evidence=evidence,
                inverter=evidence.value if evidence is not None and evidence.status == "agreed" else None,
                scope_ref=_block_scope_ref(layout, current),
            )
        )
    return blocks


def _primary_value(evidence: _CellEvidence | None) -> str | None:
    if evidence is None:
        return None
    if evidence.value is not None:
        return evidence.value
    candidates = evidence.candidates
    return candidates[0] if candidates else None


def _integer_from_evidence(evidence: _CellEvidence | None) -> int | None:
    if evidence is not None and evidence.status == "agreed" and evidence.value is not None:
        return int(evidence.value)
    return None


def _terminal_number(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.search(r"(\d+)$", value)
    return int(match.group(1)) if match is not None else None


def _mppt_number(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.fullmatch(r"MPPT(\d+)", value)
    return int(match.group(1)) if match is not None else None


def _field_reading(layout: _TableLayout, field: str, evidence: _CellEvidence) -> RasterFieldReading:
    source_ref = _reference(layout.mapping, evidence.cell.ink_bbox_px or evidence.cell.bbox_px)
    return RasterFieldReading(
        field=field,
        raw=evidence.raw,
        normalized=evidence.normalized,
        bbox=_bbox(source_ref),
        source_ref=source_ref,
    )


def _row_bbox_px(row: _PhysicalRow) -> tuple[int, int, int, int]:
    boxes = [cell.bbox_px for cell in row.cells.values()]
    bbox = _union_bbox(boxes)
    return bbox if bbox is not None else row.bbox_px


def _evaluate_block(
    block: _Block,
    *,
    unit_id: str,
    page_number: int,
    duplicate_scopes: Sequence[dict[str, Any]],
) -> tuple[list[Row], list[RasterSlot], list[dict[str, Any]]]:
    layout = block.layout
    if layout.schema is None:
        return [], [], []
    issues: list[str] = []

    def add_issue(name: str) -> None:
        if name not in issues:
            issues.append(name)

    if not layout.aligned:
        add_issue("table_row_alignment_incomplete")
    if len(duplicate_scopes) > 1:
        add_issue("multiple_blocks_same_page")

    inverter_evidence = block.inverter_evidence
    if inverter_evidence is None or inverter_evidence.status == "blank":
        add_issue("inverter_unresolved")
    elif inverter_evidence.status == "conflict":
        add_issue("inverter_ocr_conflict")
    elif inverter_evidence.status == "unresolved":
        add_issue("inverter_unresolved")
    inverter = _primary_value(inverter_evidence)

    mppt_spans: dict[int, list[int]] = defaultdict(list)
    mppt_cell_values: dict[int, _CellEvidence] = {}
    for row in block.rows:
        evidence = row.evidence.get("mppt")
        cell_index = row.cell_indices.get("mppt")
        if evidence is None or cell_index is None:
            add_issue("row_mppt_unmapped")
            continue
        mppt_spans[cell_index].append(row.index)
        mppt_cell_values[cell_index] = evidence
        if evidence.status == "conflict":
            add_issue("mppt_ocr_conflict")
        elif evidence.status != "agreed":
            add_issue("mppt_unresolved")
    if not mppt_cell_values:
        add_issue("missing_mppt_inventory")
    for indices in mppt_spans.values():
        if indices[-1] - indices[0] + 1 != len(indices):
            add_issue("mppt_row_order_conflict")
    if mppt_spans:
        spans = list(mppt_spans.values())
        span_lengths = {len(indices) for indices in spans}
        if len(span_lengths) != 1:
            add_issue("mppt_span_mismatch")
        elif min(span_lengths) < 2:
            add_issue("incomplete_mppt_span")
    agreed_mppts = [evidence.value for evidence in mppt_cell_values.values() if evidence.value is not None]
    if len(agreed_mppts) == len(mppt_cell_values):
        if len(set(agreed_mppts)) != len(agreed_mppts):
            add_issue("duplicate_mppt_parent")
        numbers = [_mppt_number(value) for value in agreed_mppts]
        if any(number is None for number in numbers) or set(numbers) != set(range(1, len(numbers) + 1)):
            add_issue("mppt_gap")

    terminal_numbers: dict[int, int] = {}
    terminal_values: list[str] = []
    for row in block.rows:
        evidence = row.evidence.get("terminal")
        if evidence is None or evidence.status == "blank":
            add_issue("terminal_unresolved")
            continue
        if evidence.status == "conflict":
            add_issue("terminal_ocr_conflict")
            continue
        if evidence.status == "unresolved" or evidence.value is None:
            add_issue("terminal_unresolved")
            continue
        number = _terminal_number(evidence.value)
        if number is None:
            add_issue("terminal_unresolved")
            continue
        terminal_numbers[row.index] = number
        terminal_values.append(evidence.value)
    if len(terminal_values) != len(block.rows):
        add_issue("incomplete_terminal_grid")
    elif len(set(terminal_values)) != len(terminal_values):
        add_issue("duplicate_terminal_number")
    elif set(terminal_numbers.values()) != set(range(1, len(block.rows) + 1)):
        add_issue("terminal_gap")

    if "seq" in layout.schema:
        start_support: Counter[int] = Counter()
        row_candidates: list[set[int]] = []
        for row_position, row in enumerate(block.rows):
            evidence = row.evidence.get("seq")
            candidates = {
                int(value)
                for value in (evidence.normalized if evidence is not None else ())
                if value is not None and value.isdigit()
            }
            row_candidates.append(candidates)
            for value in candidates:
                start_support[value - row_position] += 1
        if any(not candidates for candidates in row_candidates):
            add_issue("sequence_unresolved")
        elif not start_support:
            add_issue("sequence_gap")
        else:
            best_support = max(start_support.values())
            best_starts = [start for start, count in start_support.items() if count == best_support]
            if best_support < max(2, (3 * len(block.rows) + 3) // 4):
                add_issue("sequence_gap")
            elif len(best_starts) > 1:
                add_issue("sequence_unresolved")
            else:
                start = best_starts[0]
                for row_position, candidates in enumerate(row_candidates):
                    expected = str(start + row_position)
                    if any(candidate == expected for candidate in map(str, candidates)):
                        continue
                    plausible = len(expected) >= 2 and any(
                        (len(value) == 1 and (expected.startswith(value) or expected.endswith(value)))
                        or (
                            len(value) == len(expected)
                            and value[-1] == expected[-1]
                            and sum(left != right for left, right in zip(value, expected)) <= 1
                        )
                        for value in map(str, candidates)
                    )
                    if not plausible:
                        add_issue("sequence_gap")
                        break

    if len(terminal_numbers) == len(block.rows):
        ordered_rows = sorted(block.rows, key=lambda row: terminal_numbers[row.index])
        ordered_mppts: list[int] = []
        for row in ordered_rows:
            evidence = row.evidence.get("mppt")
            number = _mppt_number(evidence.value if evidence is not None else None)
            if number is not None:
                ordered_mppts.append(number)
        if len(ordered_mppts) == len(block.rows) and any(
            right < left for left, right in zip(ordered_mppts, ordered_mppts[1:])
        ):
            add_issue("mppt_terminal_order_conflict")

    row_usage: dict[int, Literal["used", "unused", "unknown"]] = {}
    row_parsed_string: dict[int, _ParsedString | None] = {}
    row_printed_string: dict[int, str | None] = {}
    row_count: dict[int, int | None] = {}
    used_codes: list[str] = []
    for row in block.rows:
        string_evidence = row.evidence.get("string")
        count_evidence = row.evidence.get("count")
        count: int | None = None
        count_settled = False
        if count_evidence is None:
            add_issue("count_unresolved")
        elif count_evidence.status == "blank":
            count_settled = True
        elif count_evidence.status == "conflict":
            add_issue("count_ocr_conflict")
        elif count_evidence.status == "unresolved":
            add_issue("count_unresolved")
        elif count_evidence.value is not None:
            count = int(count_evidence.value)
            count_settled = True
        row_count[row.index] = count

        string_blank = string_evidence is None or string_evidence.status == "blank"
        string_agreed = string_evidence is not None and string_evidence.status == "agreed"
        printed = string_evidence.value if string_evidence and string_evidence.status == "agreed" else None
        parsed_string = _parse_string(printed) if printed else None
        row_parsed_string[row.index] = parsed_string
        printed_string = parsed_string.code if parsed_string is not None else None
        if string_agreed and printed_string is None:
            add_issue("string_unresolved")
        row_printed_string[row.index] = printed_string
        if string_evidence is not None:
            if string_evidence.status == "conflict":
                add_issue("string_ocr_conflict")
            elif string_evidence.status == "unresolved" and not string_blank:
                add_issue("string_unresolved")

        if string_blank:
            if count_settled and count is not None and count > 0:
                add_issue("empty_string_positive_count")
                row_usage[row.index] = "unknown"
            elif count_settled:
                row_usage[row.index] = "unused"
            else:
                row_usage[row.index] = "unknown"
            continue

        if parsed_string is None:
            row_usage[row.index] = "unknown"
            continue
        if inverter is not None and (
            _normalized_identity("inverter", parsed_string.group)
            != _normalized_identity("inverter", inverter)
        ):
            add_issue("string_group_conflict")
        if not count_settled:
            row_usage[row.index] = "unknown"
            continue
        if count is None:
            if count_evidence is not None and count_evidence.status == "blank":
                add_issue("string_count_missing")
            row_usage[row.index] = "unknown"
            continue
        if count <= 0:
            add_issue("string_count_conflict")
            row_usage[row.index] = "unknown"
            continue
        row_usage[row.index] = "used"
        used_codes.append(parsed_string.code)

    if len(set(used_codes)) != len(used_codes):
        add_issue("duplicate_string_code")

    status: OrderStatus
    if any(issue in _CONFLICT_ISSUES for issue in issues):
        status = "conflict"
    elif issues:
        status = "not_checked"
    else:
        status = "supported"

    orders: dict[int, int] = {}
    if status == "supported":
        used_rows = sorted(
            (row for row in block.rows if row_usage.get(row.index) == "used"),
            key=lambda row: terminal_numbers[row.index],
        )
        orders = {row.index: rank for rank, row in enumerate(used_rows, start=1)}

    scopes = duplicate_scopes if len(duplicate_scopes) > 1 else (block.scope_ref,)
    order_scope = tuple((unit_id, page_number, _bbox(scope)) for scope in scopes)
    block_issue_tuple = tuple(issues)

    rows_out: list[Row] = []
    slots_out: list[RasterSlot] = []
    unresolved: list[dict[str, Any]] = []
    for row in block.rows:
        row_bbox_px = _row_bbox_px(row)
        row_source_ref = _reference(layout.mapping, row_bbox_px)
        row_bbox = _bbox(row_source_ref)

        mppt_evidence = row.evidence.get("mppt")
        terminal_evidence = row.evidence.get("terminal")
        string_evidence = row.evidence.get("string")
        count_evidence = row.evidence.get("count")
        mppt = _primary_value(mppt_evidence)
        terminal = _primary_value(terminal_evidence)
        parsed = row_parsed_string.get(row.index)
        printed_string = row_printed_string.get(row.index)
        if printed_string is None and string_evidence is not None and string_evidence.status == "conflict":
            conflict_candidates = [
                candidate
                for candidate in (_normalize_string(value) for value in string_evidence.raw)
                if candidate is not None
            ]
            printed_string = conflict_candidates[0] if conflict_candidates else None

        candidate_strings: list[str] = []
        if string_evidence is not None:
            for candidate in string_evidence.candidates:
                candidate_strings.append(candidate)
            if string_evidence.status == "conflict":
                candidate_strings.extend(
                    candidate
                    for candidate in (_normalize_string(value) for value in string_evidence.raw)
                    if candidate is not None
                )
        if printed_string is not None:
            candidate_strings.append(printed_string)
        if parsed is not None and inverter is not None and (
            _normalized_identity("inverter", parsed.group)
            != _normalized_identity("inverter", inverter)
        ):
            candidate_strings.append(f"{inverter} {parsed.suffix}")
        candidate_strings = list(dict.fromkeys(candidate_strings))

        readings: list[RasterFieldReading] = []
        for field in ("seq", "inverter", "mppt", "terminal", "string", "count"):
            evidence = row.evidence.get(field)
            if evidence is not None:
                readings.append(_field_reading(layout, field, evidence))
        if block.inverter_evidence is not None and not any(
            reading.field == "inverter" for reading in readings
        ):
            readings.append(_field_reading(layout, "inverter", block.inverter_evidence))

        usage = row_usage.get(row.index, "unknown")
        order = orders.get(row.index)
        slot = RasterSlot(
            page=page_number,
            bbox=row_bbox,
            source_ref=row_source_ref,
            inverter=inverter,
            mppt=mppt,
            terminal=terminal,
            printed_string=printed_string,
            candidate_strings=tuple(candidate_strings),
            count=row_count.get(row.index),
            usage_status=usage,
            order=order,
            order_status=status,
            issues=block_issue_tuple,
            readings=tuple(readings),
        )
        slots_out.append(slot)

        if (usage == "used" and parsed is not None and printed_string is not None
                and inverter is not None and mppt is not None and terminal is not None):
            rows_out.append(
                Row(
                    inverter=inverter,
                    code=printed_string,
                    mppt=mppt,
                    terminal=terminal,
                    count=row_count.get(row.index),
                    order=order,
                    bbox=row_bbox,
                    unit_id=unit_id,
                    page=page_number,
                    order_status=status,
                    order_scope=order_scope,
                    order_issues=block_issue_tuple,
                )
            )
            if _normalized_identity("inverter", parsed.group) != _normalized_identity("inverter", inverter):
                unresolved.append(
                    {
                        "reason": "string_group_conflict",
                        "source_ref": row_source_ref,
                        "inverter": inverter,
                        "printed_string": printed_string,
                        "candidate_strings": candidate_strings,
                    }
                )

    if issues:
        unresolved.append(
            {
                "reason": "raster_block_order_unresolved",
                "source_ref": block.scope_ref,
                "inverter": inverter,
                "issues": list(block_issue_tuple),
            }
        )
    return rows_out, slots_out, unresolved


def _evidence_unresolved(
    layouts: Sequence[_TableLayout],
    evidence: dict[tuple[int, str, int], _CellEvidence],
) -> list[dict[str, Any]]:
    unresolved: list[dict[str, Any]] = []
    for layout in layouts:
        if layout.schema is None:
            continue
        for field, column in layout.schema.items():
            if field == "seq":
                continue
            for cell_index in range(layout.start, len(layout.column_cells[column])):
                item = evidence[(layout.index, field, cell_index)]
                if item.status not in {"conflict", "unresolved"}:
                    continue
                source_ref = _reference(layout.mapping, item.cell.ink_bbox_px or item.cell.bbox_px)
                unresolved.append(
                    {
                        "reason": f"raster_{field}_{item.status}",
                        "field": field,
                        "source_ref": source_ref,
                        "raw": list(item.raw),
                        "candidates": list(item.candidates),
                    }
                )
    return unresolved


def inspect_raster(page: pymupdf.Page, unit_id: str) -> RasterAccessObservation:
    """Inspect raster access tables on one page and retain cell-level provenance.

    The result is page-local.  Cross-page continuation, duplicate identities and
    final confirmation remain the workflow layer's responsibility.
    """
    layouts, unresolved = _build_layouts(page)
    if not layouts:
        return RasterAccessObservation((), (), tuple(unresolved))

    header_error = _read_headers(layouts)
    probe_error = _probe_layouts(layouts) if header_error is None else None
    if header_error is not None or probe_error is not None:
        unresolved.append(
            {
                "reason": "raster_ocr_unavailable",
                "detail": header_error or probe_error,
            }
        )
        return RasterAccessObservation((), (), tuple(unresolved))

    schema_failures = _resolve_table_schemas(layouts)
    for layout in layouts:
        if layout.index in schema_failures:
            unresolved.append(
                {
                    "reason": schema_failures[layout.index],
                    "source_ref": _reference(layout.mapping, layout.band),
                }
            )
    active = [layout for layout in layouts if layout.schema is not None]
    if not active:
        return RasterAccessObservation((), (), tuple(unresolved))

    ocr_error, evidence = _read_table_evidence(active)
    if ocr_error is not None:
        unresolved.append({"reason": "raster_ocr_unavailable", "detail": ocr_error})
        return RasterAccessObservation((), (), tuple(unresolved))
    unresolved.extend(_evidence_unresolved(active, evidence))

    blocks: list[_Block] = []
    for layout in active:
        rows = _build_physical_rows(layout, evidence)
        if not rows:
            unresolved.append(
                {
                    "reason": "raster_table_no_terminal_rows",
                    "source_ref": _reference(layout.mapping, layout.band),
                }
            )
            continue
        blocks.extend(_make_blocks(layout, rows))

    scopes_by_inverter: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for block in blocks:
        if block.inverter is not None:
            scopes_by_inverter[block.inverter].append(block.scope_ref)

    rows_out: list[Row] = []
    slots_out: list[RasterSlot] = []
    page_number = page.number + 1
    for block in blocks:
        ranked, slots, block_unresolved = _evaluate_block(
            block,
            unit_id=unit_id,
            page_number=page_number,
            duplicate_scopes=scopes_by_inverter.get(block.inverter or "", ()),
        )
        rows_out.extend(ranked)
        slots_out.extend(slots)
        unresolved.extend(block_unresolved)

    rows_out.sort(key=lambda row: (row.bbox[1], row.bbox[0], _terminal_number(row.terminal) or 0, row.code))
    slots_out.sort(
        key=lambda slot: (
            slot.bbox[1],
            slot.bbox[0],
            _terminal_number(slot.terminal) or 0,
            slot.printed_string or "",
        )
    )
    # Keep the full dictionaries while removing exact duplicate observations.
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in unresolved:
        marker = repr(sorted(item.items()))
        if marker not in seen:
            seen.add(marker)
            deduped.append(item)
    return RasterAccessObservation(
        rows=tuple(rows_out),
        slots=tuple(slots_out),
        unresolved=tuple(deduped),
    )


def observe_raster(page: pymupdf.Page, unit_id: str) -> list[Row]:
    """Return independently verified access rows for embedded raster tables."""

    return list(inspect_raster(page, unit_id).rows)
