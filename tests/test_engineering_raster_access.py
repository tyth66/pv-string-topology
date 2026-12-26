from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
import pymupdf
import pytest

from pv_topology.engineering import raster_access as ra


_HEADERS = (
    "序号",
    "逆变器编号",
    "MPPT编号",
    "直流输入端子编号",
    "组串编号",
    "光伏组件数量",
    "备注",
)
_COLS = (30, 150, 310, 450, 600, 780, 930, 1130)


@dataclass(frozen=True)
class _RowSpec:
    inverter: str
    mppt: str
    terminal: str
    code: str = ""
    count: str = ""
    seq: str = ""


@dataclass
class _TableSpec:
    rows: list[_RowSpec]
    has_header: bool = True
    omit_terminal_boundary: int | None = None
    values: dict[tuple[int, int], str] = field(default_factory=dict, init=False)


@dataclass
class _Harness:
    document: pymupdf.Document
    page: pymupdf.Page
    tables: list[_TableSpec]
    calls: Counter[tuple[Any, ...]]


def _render_table(spec: _TableSpec) -> np.ndarray:
    row_height = 60
    header_height = 100 if spec.has_header else 0
    top = 30
    right = _COLS[-1]
    bottom = top + header_height + row_height * len(spec.rows)
    height = bottom + 30
    gray = np.full((height, right + 30), 255, dtype=np.uint8)

    dense = [top, bottom]
    if spec.has_header:
        dense.insert(1, top + header_height)
    dense[-1:-1] = [
        top + header_height + row_height * index
        for index in range(1, len(spec.rows))
    ]

    group_boundaries = [top]
    mppt_boundaries = [top]
    if spec.has_header:
        group_boundaries.append(top + header_height)
        mppt_boundaries.append(top + header_height)
    for index, row in enumerate(spec.rows):
        y = top + header_height + row_height * index
        if index == 0 or row.inverter != spec.rows[index - 1].inverter:
            if y != group_boundaries[-1]:
                group_boundaries.append(y)
        if index == 0 or (row.inverter, row.mppt) != (
            spec.rows[index - 1].inverter,
            spec.rows[index - 1].mppt,
        ):
            if y != mppt_boundaries[-1]:
                mppt_boundaries.append(y)
    group_boundaries.append(bottom)
    mppt_boundaries.append(bottom)

    terminal_boundaries = list(dense)
    if spec.omit_terminal_boundary is not None:
        omitted = top + header_height + row_height * spec.omit_terminal_boundary
        terminal_boundaries.remove(omitted)
    column_boundaries = [
        dense,
        group_boundaries,
        mppt_boundaries,
        terminal_boundaries,
        dense,
        dense,
        dense,
    ]

    for x in _COLS:
        cv2.line(gray, (x, top), (x, bottom), 0, 2)
    for column, boundaries in enumerate(column_boundaries):
        for y in boundaries:
            cv2.line(gray, (_COLS[column], y), (_COLS[column + 1], y), 0, 2)

    def draw_ink(x0: int, y0: int, x1: int, y1: int) -> None:
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        cv2.rectangle(gray, (cx - 14, cy - 7), (cx + 14, cy + 7), 0, -1)

    if spec.has_header:
        for column in range(7):
            draw_ink(_COLS[column], top, _COLS[column + 1], top + header_height)

    for row_index, row in enumerate(spec.rows):
        y0 = top + header_height + row_height * row_index
        values = (row.seq, row.inverter, row.mppt, row.terminal, row.code, row.count, "")
        for column, value in enumerate(values):
            if not value:
                continue
            boundaries = column_boundaries[column]
            cell_index = next(
                index
                for index, (top_boundary, bottom_boundary) in enumerate(
                    zip(boundaries, boundaries[1:])
                )
                if top_boundary <= y0 < bottom_boundary
            )
            spec.values.setdefault((column, cell_index), value)

    occupied: set[tuple[int, int]] = set()
    for (column, cell_index), _ in sorted(spec.values.items()):
        boundaries = column_boundaries[column]
        top_boundary, bottom_boundary = boundaries[cell_index], boundaries[cell_index + 1]
        marker = (column, cell_index)
        if marker in occupied:
            continue
        occupied.add(marker)
        draw_ink(_COLS[column], top_boundary, _COLS[column + 1], bottom_boundary)
    if spec.has_header:
        for column in range(7):
            draw_ink(_COLS[column], top, _COLS[column + 1], top + header_height)
    return gray


def _install_harness(
    monkeypatch: pytest.MonkeyPatch,
    specs: list[_TableSpec],
    *,
    probe_blank_tables: set[int] | None = None,
    override: Callable[..., str] | None = None,
) -> _Harness:
    document = pymupdf.open()
    rendered = [_render_table(spec) for spec in specs]
    gap = 30
    page_width = sum(image.shape[1] for image in rendered) + gap * (len(rendered) + 1)
    page_height = max(image.shape[0] for image in rendered) + 60
    page = document.new_page(width=page_width, height=page_height)
    x = gap
    for image in rendered:
        encoded = cv2.imencode(".png", image)[1].tobytes()
        rect = pymupdf.Rect(x, 20, x + image.shape[1], 20 + image.shape[0])
        page.insert_image(rect, stream=encoded)
        x += image.shape[1] + gap

    calls: Counter[tuple[Any, ...]] = Counter()

    def fake_ocr(
        frames: list[tuple[Any, np.ndarray]],
        *,
        language: str,
        whitelist: str | None = None,
        psm: str = "7",
        timeout: int = 45,
    ) -> tuple[dict[Any, str], None]:
        del timeout
        result: dict[Any, str] = {}
        for key, image in frames:
            table_index, column, cell_index = key
            if isinstance(column, str):
                column = ["seq", "inverter", "mppt", "terminal", "string", "count"].index(column)
            spec = specs[table_index]
            if language == "chi_sim+eng" and spec.has_header and cell_index == 0:
                text = _HEADERS[column]
            elif whitelist is None and table_index in (probe_blank_tables or set()):
                text = ""
            else:
                text = spec.values.get((column, cell_index), "")
            call_key = (table_index, column, cell_index, whitelist, psm, language)
            call_index = calls[call_key]
            calls[call_key] += 1
            if override is not None:
                text = override(
                    table_index=table_index,
                    column=column,
                    cell_index=cell_index,
                    base=text,
                    language=language,
                    whitelist=whitelist,
                    psm=psm,
                    image=image,
                    call_index=call_index,
                )
            result[key] = text
        return result, None

    monkeypatch.setattr(ra, "_ocr_frames", fake_ocr)
    return _Harness(document, page, specs, calls)


def _rows(
    inverter: str,
    used: list[tuple[str, str, str]],
    *,
    terminal_count: int = 6,
    seq_start: int = 1,
) -> list[_RowSpec]:
    result = []
    for index in range(terminal_count):
        terminal = f"PV{index + 1:02d}"
        code, count = "", "0"
        for used_terminal, used_code, used_count in used:
            if used_terminal == terminal:
                code, count = used_code, used_count
                break
        result.append(
            _RowSpec(
                inverter=inverter,
                mppt=f"MPPT{index * 2 // terminal_count + 1}",
                terminal=terminal,
                code=code,
                count=count,
                seq=str(seq_start + index),
            )
        )
    return result


def test_normalizers_keep_printed_forms_and_reject_mixed_suffixes() -> None:
    assert ra._normalize_group("N09") == "N09"
    assert ra._normalized_identity("inverter", "N9") == ra._normalized_identity("inverter", "N09")
    assert ra._normalize_mppt("MPPTI") == "MPPT1"
    assert ra._normalize_terminal("PVO1", pv_style=True) == "PV01"
    assert ra._normalize_string("N05 ZC0S") == "N05 ZC05"
    assert ra._normalize_string("N06 ZC0L") == "N06 ZC01"
    assert ra._normalize_string("N218 ZC01L") is None
    assert ra._normalize_string("N218 Z7C04") is None
    assert ra._normalize_integer("17") == "17"
    assert ra._normalize_integer("1.25") is None


def test_complete_grid_ranks_only_used_terminals_and_skips_unused(monkeypatch) -> None:
    spec = _TableSpec(
        _rows(
            "N01",
            [("PV01", "N01 ZC01", "18"), ("PV03", "N01 ZC02", "16"), ("PV05", "N01 ZC03", "18")],
        )
    )
    harness = _install_harness(monkeypatch, [spec])

    observation = ra.inspect_raster(harness.page, "unit-a")
    rows = ra.observe_raster(harness.page, "unit-a")

    assert rows == list(observation.rows)
    assert [(row.inverter, row.code, row.terminal, row.count, row.order) for row in rows] == [
        ("N01", "N01 ZC01", "PV01", 18, 1),
        ("N01", "N01 ZC02", "PV03", 16, 2),
        ("N01", "N01 ZC03", "PV05", 18, 3),
    ]
    assert all(row.order_status == "supported" and row.order_issues == () for row in rows)
    assert all(row.unit_id == "unit-a" and row.page == 1 for row in rows)
    assert all(len(row.order_scope) == 1 for row in rows)
    assert [slot.usage_status for slot in observation.slots] == [
        "used",
        "unused",
        "used",
        "unused",
        "used",
        "unused",
    ]
    assert [slot.order for slot in observation.slots] == [1, None, 2, None, 3, None]
    assert observation.unresolved == ()


def test_printed_string_group_conflict_keeps_source_value_and_candidates(monkeypatch) -> None:
    rows = _rows(
        "N218",
        [("PV01", "N218 ZC01", "19"), ("PV03", "N218 ZC02", "19")],
        terminal_count=4,
    )
    rows += _rows(
        "N219",
        [("PV01", "N218 ZC01", "19"), ("PV03", "N218 ZC02", "19")],
        terminal_count=4,
    )
    harness = _install_harness(monkeypatch, [_TableSpec(rows)])

    observation = ra.inspect_raster(harness.page, "unit-a")
    by_inverter: dict[str, list[ra.Row]] = {}
    for row in observation.rows:
        by_inverter.setdefault(row.inverter, []).append(row)

    assert [(row.code, row.order, row.order_status) for row in by_inverter["N218"]] == [
        ("N218 ZC01", 1, "supported"),
        ("N218 ZC02", 2, "supported"),
    ]
    assert [(row.code, row.count, row.order, row.order_status, row.order_issues)
            for row in by_inverter["N219"]] == [
        ("N218 ZC01", 19, None, "conflict", ("string_group_conflict",)),
        ("N218 ZC02", 19, None, "conflict", ("string_group_conflict",)),
    ]
    conflicted = [
        slot
        for slot in observation.slots
        if slot.inverter == "N219" and slot.usage_status == "used"
    ]
    assert [slot.printed_string for slot in conflicted] == ["N218 ZC01", "N218 ZC02"]
    assert [slot.candidate_strings for slot in conflicted] == [
        ("N218 ZC01", "N219 ZC01"),
        ("N218 ZC02", "N219 ZC02"),
    ]
    assert all(slot.source_ref["raster_xref"] for slot in conflicted)
    assert all(slot.readings for slot in conflicted)


def test_terminal_gap_prevents_order(monkeypatch) -> None:
    rows = _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV04", "N01 ZC02", "18")])
    rows[2] = _RowSpec("N01", rows[2].mppt, "PV04", rows[2].code, rows[2].count, rows[2].seq)
    rows[3] = _RowSpec("N01", rows[3].mppt, "PV05", rows[3].code, rows[3].count, rows[3].seq)
    rows[4] = _RowSpec("N01", rows[4].mppt, "PV06", rows[4].code, rows[4].count, rows[4].seq)
    rows[5] = _RowSpec("N01", rows[5].mppt, "PV07", "", "0", rows[5].seq)
    harness = _install_harness(monkeypatch, [_TableSpec(rows)])

    observed = ra.observe_raster(harness.page, "unit-a")

    assert observed
    assert all(row.order is None and row.order_status == "not_checked" for row in observed)
    assert all("terminal_gap" in row.order_issues for row in observed)


def test_unbalanced_mppt_spans_prevent_order(monkeypatch) -> None:
    rows = _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV04", "N01 ZC02", "18")])
    rows[2] = replace(rows[2], mppt="MPPT2")
    harness = _install_harness(monkeypatch, [_TableSpec(rows)])

    observed = ra.observe_raster(harness.page, "unit-a")

    assert observed
    assert all(row.order is None for row in observed)
    assert all("mppt_span_mismatch" in row.order_issues for row in observed)


def test_sequence_gap_prevents_order(monkeypatch) -> None:
    rows = _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV05", "N01 ZC02", "18")])
    for index, row in enumerate(rows):
        rows[index] = _RowSpec(
            row.inverter,
            row.mppt,
            row.terminal,
            row.code,
            row.count,
            str(41 + index + (1 if index >= 5 else 0)),
        )
    harness = _install_harness(monkeypatch, [_TableSpec(rows)])

    observed = ra.observe_raster(harness.page, "unit-a")

    assert observed
    assert all(row.order is None and row.order_status == "not_checked" for row in observed)
    assert all("sequence_gap" in row.order_issues for row in observed)


def test_empty_string_with_positive_count_is_conflict(monkeypatch) -> None:
    rows = [
        _RowSpec("N01", "MPPT1", "PV01", "N01 ZC01", "18", "1"),
        _RowSpec("N01", "MPPT1", "PV02", "", "18", "2"),
        _RowSpec("N01", "MPPT2", "PV03", "", "0", "3"),
        _RowSpec("N01", "MPPT2", "PV04", "", "0", "4"),
    ]
    harness = _install_harness(monkeypatch, [_TableSpec(rows)])

    observed = ra.observe_raster(harness.page, "unit-a")

    assert observed
    assert all(row.order is None and row.order_status == "conflict" for row in observed)
    assert all("empty_string_positive_count" in row.order_issues for row in observed)


def test_unresolved_dual_read_conflict_does_not_confirm_order(monkeypatch) -> None:
    rows = [
        _RowSpec("N01", "MPPT1", "PV01", "N01 ZC01", "18", "1"),
        _RowSpec("N01", "MPPT1", "PV02", "", "0", "2"),
        _RowSpec("N01", "MPPT2", "PV03", "N01 ZC02", "18", "3"),
        _RowSpec("N01", "MPPT2", "PV04", "", "0", "4"),
    ]

    def override(**context: Any) -> str:
        if (
            context["table_index"] == 0
            and context["column"] == 3
            and context["cell_index"] == 3
            and context["whitelist"] == ra._TERMINAL_WHITELIST
        ):
            if context["psm"] == "8":
                return "PV04"
            return "PV03" if context["call_index"] == 0 else "PV05"
        return context["base"]

    harness = _install_harness(monkeypatch, [_TableSpec(rows)], override=override)
    observation = ra.inspect_raster(harness.page, "unit-a")

    assert observation.rows
    assert all(row.order is None and row.order_status == "conflict" for row in observation.rows)
    assert all("terminal_ocr_conflict" in row.order_issues for row in observation.rows)
    unresolved = [
        item for item in observation.unresolved
        if item.get("reason") == "raster_terminal_conflict"
    ]
    assert unresolved
    assert unresolved[0]["candidates"] == ["PV03", "PV04", "PV05"]


def test_headerless_table_inherits_header_schema_from_same_page(monkeypatch) -> None:
    left = _TableSpec(
        _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV03", "N01 ZC02", "18")], terminal_count=4)
    )
    right = _TableSpec(
        _rows("N02", [("PV01", "N02 ZC01", "18"), ("PV03", "N02 ZC02", "18")], terminal_count=4),
        has_header=False,
    )
    harness = _install_harness(
        monkeypatch,
        [left, right],
        probe_blank_tables={1},
    )

    observed = ra.observe_raster(harness.page, "unit-a")
    by_inverter = {row.inverter: row for row in observed}

    assert set(by_inverter) == {"N01", "N02"}
    assert all(row.order_status == "supported" for row in observed)
    assert [(row.code, row.order) for row in observed if row.inverter == "N02"] == [
        ("N02 ZC01", 1), ("N02 ZC02", 2),
    ]


def test_missing_row_boundary_and_duplicate_page_block_never_rank(monkeypatch) -> None:
    misaligned = _TableSpec(
        _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV03", "N01 ZC02", "18")], terminal_count=4),
        omit_terminal_boundary=1,
    )
    harness = _install_harness(monkeypatch, [misaligned])
    observation = ra.inspect_raster(harness.page, "unit-a")
    used = [slot for slot in observation.slots if slot.usage_status == "used"]
    assert used
    assert all(slot.order is None and slot.order_status != "supported" for slot in used)
    assert any("table_row_alignment_incomplete" in slot.issues for slot in used)
    harness.document.close()

    duplicate_left = _TableSpec(
        _rows("N01", [("PV01", "N01 ZC01", "18"), ("PV03", "N01 ZC02", "18")], terminal_count=4)
    )
    duplicate_right = _TableSpec(
        _rows("N01", [("PV01", "N01 ZC03", "18"), ("PV03", "N01 ZC04", "18")], terminal_count=4),
        has_header=False,
    )
    harness = _install_harness(monkeypatch, [duplicate_left, duplicate_right])
    observed = ra.observe_raster(harness.page, "unit-a")
    assert observed
    assert all(row.order is None and row.order_status == "conflict" for row in observed)
    assert all("multiple_blocks_same_page" in row.order_issues for row in observed)
    assert all(len(row.order_scope) == 2 for row in observed)


def test_engineering_raster_module_has_no_workflow_or_service_imports() -> None:
    source = Path(ra.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    assert not any(
        name.startswith(("pv_topology.workflow", "pv_service"))
        or name == "pydantic"
        or name.startswith("pydantic.")
        for name in imported
    )
