"""Recover access tables printed as embedded raster images in PDF pages."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any

import cv2
import numpy as np
from PIL import Image

from pv_topology.extract.semantics import compact_text, header_field, resolve_profile


_TERMINAL_WHITELIST = "PV0123456789"
_MPPT_WHITELIST = "MPT0123456789"
_COUNT_WHITELIST = "0123456789"
# I/O are omitted so the numeric part of codes is less ambiguous.
_CODE_WHITELIST = "ABCDEFGHJKLMNPQRSTUVWXYZ0123456789"
_STRING_WHITELIST = "ABCDEFGHJKLMNPQRSTUVWXYZ0123456789-_/ ()"
_DIGIT_FOLD = str.maketrans({"O": "0", "Q": "0", "I": "1", "L": "1",
                              "S": "5", "B": "8", "Z": "2"})


@dataclass(frozen=True)
class _ImageMapping:
    page: int
    width: int
    height: int
    bbox: tuple[float, float, float, float]
    rotation: tuple[float, float, float, float, float, float]
    xref: int | None


@dataclass
class _Cell:
    bbox_px: tuple[int, int, int, int]
    ink_bbox_px: tuple[int, int, int, int] | None
    blank: bool
    frame: np.ndarray | None


def _cluster(values: list[int], gap: int) -> list[float]:
    if not values:
        return []
    groups = [[values[0]]]
    for value in values[1:]:
        if value - groups[-1][-1] <= gap:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def _line_thresholds(width: int, height: int) -> tuple[int, int]:
    short = min(width, height)
    return max(18, min(72, round(short * 0.012))), max(18, min(72, round(short * 0.012)))


def _line_masks(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    height, width = gray.shape
    ink = np.where(gray < 180, 255, 0).astype(np.uint8)
    horizontal_length, vertical_length = _line_thresholds(width, height)
    horizontal = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (horizontal_length, 1)))
    vertical = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, vertical_length)))
    return ink, horizontal, vertical


def _table_bands(horizontal: np.ndarray, vertical: np.ndarray) -> list[tuple[int, int, int, int]]:
    grid = cv2.bitwise_or(
        cv2.dilate(horizontal, np.ones((3, 3), np.uint8)),
        cv2.dilate(vertical, np.ones((3, 3), np.uint8)),
    )
    height, width = grid.shape
    count, _, stats, _ = cv2.connectedComponentsWithStats(grid)
    bands = []
    for x, y, component_width, component_height, _ in stats[1:count]:
        if component_width >= width * 0.20 and component_height >= height * 0.05:
            bands.append((int(x), int(y), int(x + component_width), int(y + component_height)))
    return sorted(bands, key=lambda box: (box[1], box[0]))


def _column_boundaries(vertical: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> list[int]:
    region = vertical[y0:y1, x0:x1]
    height, width = region.shape
    count, _, stats, _ = cv2.connectedComponentsWithStats(region)
    minimum_height = max(round(height * 0.15), 100)
    gap = max(4, round(width * 0.003))
    positions = []
    for x, _, component_width, component_height, _ in stats[1:count]:
        if component_height >= minimum_height and component_width <= max(24, round(width * 0.008)):
            positions.extend([x0 + round(x + component_width / 2)] * 2)
    boundaries = [round(value) for value in _cluster(sorted(positions), gap)]
    if not boundaries:
        return []
    tolerance = max(8, round(width * 0.008))
    if boundaries[0] - x0 > tolerance:
        boundaries.insert(0, x0)
    else:
        boundaries[0] = x0
    if x1 - boundaries[-1] > tolerance:
        boundaries.append(x1)
    else:
        boundaries[-1] = x1
    deduped: list[int] = []
    for boundary in boundaries:
        if not deduped or boundary - deduped[-1] > gap:
            deduped.append(boundary)
    if not 4 <= len(deduped) <= 16:
        return []
    return deduped


def _column_row_boundaries(
    horizontal: np.ndarray,
    x0: int,
    x1: int,
    y_top: int,
    y_bottom: int,
) -> list[int]:
    width = x1 - x0
    margin = max(3, round(width * 0.04))
    left, right = min(x0 + margin, x1), max(x1 - margin, x0)
    if right <= left:
        return [y_top, y_bottom]
    strip = horizontal[y_top:y_bottom, left:right]
    coverage = np.count_nonzero(strip, axis=1) / max(1, right - left)
    gap = max(4, round((y_bottom - y_top) * 0.003))
    found = [y_top + round(value) for value in _cluster(np.where(coverage >= 0.50)[0].tolist(), gap)]
    tolerance = max(8, round((y_bottom - y_top) * 0.008))
    if not found or found[0] - y_top > tolerance:
        found.insert(0, y_top)
    else:
        found[0] = y_top
    if y_bottom - found[-1] > tolerance:
        found.append(y_bottom)
    else:
        found[-1] = y_bottom
    deduped: list[int] = []
    for value in found:
        if not deduped or value - deduped[-1] > gap:
            deduped.append(value)
    return deduped


def _prepare_cell(gray: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> _Cell:
    margin = max(6, min(12, min(x1 - x0, y1 - y0) // 20))
    left, top = min(x0 + margin, x1), min(y0 + margin, y1)
    right, bottom = max(x1 - margin, left), max(y1 - margin, top)
    crop = gray[top:bottom, left:right]
    bbox_px = (x0, y0, x1, y1)
    if crop.size == 0:
        return _Cell(bbox_px, None, True, None)
    dark = np.where(crop < 180, 255, 0).astype(np.uint8)
    ys, xs = np.where(dark > 0)
    if len(xs) < 36:
        return _Cell(bbox_px, None, True, None)
    ink_bbox = (left + int(xs.min()), top + int(ys.min()), left + int(xs.max()) + 1, top + int(ys.max()) + 1)
    text = crop[max(0, ys.min() - 3):min(crop.shape[0], ys.max() + 4),
                max(0, xs.min() - 3):min(crop.shape[1], xs.max() + 4)]
    _, binary = cv2.threshold(text, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    scale = max(1.0, min(2.0, 52.0 / max(1, text.shape[0])))
    binary = cv2.resize(binary, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if binary.shape[1] > 1200:
        ratio = 1200 / binary.shape[1]
        binary = cv2.resize(binary, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
    pad = 10
    frame = cv2.copyMakeBorder(binary, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
    return _Cell(bbox_px, ink_bbox, False, frame)


def _ocr_frames(
    frames: list[tuple[Any, np.ndarray]],
    *,
    language: str,
    whitelist: str | None = None,
    psm: str = "7",
    timeout: int = 45,
) -> tuple[dict[Any, str], str | None]:
    if not frames:
        return {}, None
    executable = shutil.which("tesseract")
    if executable is None:
        return {}, "tesseract executable is unavailable"
    target = tempfile.NamedTemporaryFile(suffix=".tiff", delete=False)
    filename = target.name
    target.close()
    try:
        images = [Image.fromarray(frame) for _, frame in frames]
        images[0].save(filename, save_all=True, append_images=images[1:], format="TIFF", compression="raw")
        command = [executable, filename, "stdout", "-l", language, "--psm", psm, "tsv"]
        if whitelist is not None:
            command.extend(["-c", f"tessedit_char_whitelist={whitelist}"])
        child_env = os.environ.copy()
        child_env.setdefault("OMP_THREAD_LIMIT", "2")
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=child_env,
        )
        if completed.returncode != 0:
            return {}, completed.stderr.strip() or f"tesseract exited {completed.returncode}"
        words: dict[int, list[tuple[int, str]]] = defaultdict(list)
        for line in completed.stdout.splitlines()[1:]:
            fields = line.split("\t", 11)
            if len(fields) != 12 or fields[0] != "5":
                continue
            text = fields[11].strip()
            if not text:
                continue
            try:
                confidence = float(fields[10])
                page_number = int(fields[1]) - 1
                left = int(fields[6])
            except ValueError:
                continue
            if confidence >= 0:
                words[page_number].append((left, text))
        result = {
            key: " ".join(text for _, text in sorted(words.get(index, [])))
            for index, (key, _) in enumerate(frames)
        }
        return result, None
    except (OSError, subprocess.TimeoutExpired) as error:
        return {}, str(error)
    finally:
        Path(filename).unlink(missing_ok=True)


def _header_hits(text: str, semantics: Any) -> tuple[str | None, int]:
    if not text.strip():
        return None, 0
    exact = header_field(text, semantics)
    if exact is not None:
        return exact, 100
    normalized = compact_text(text)
    best: tuple[str | None, int] = (None, 0)
    for field, aliases in (semantics.headers or {}).items():
        for alias in aliases:
            candidate = compact_text(alias)
            if len(candidate) >= 3 and candidate in normalized:
                score = 50 + len(candidate)
                if score > best[1]:
                    best = (field, score)
    if best[0] is None:
        for alias in semantics.sequence_headers:
            if compact_text(alias) and compact_text(alias) in normalized:
                return "seq", 40 + len(compact_text(alias))
    return best


def _normalize_group(text: str) -> str | None:
    compact = re.sub(r"[^A-Z0-9]+", "", text.upper())
    match = re.fullmatch(r"([A-Z]{1,8})([A-Z0-9]{1,5})", compact)
    if match is None:
        return None
    prefix, suffix = match.groups()
    if not re.search(r"\d", suffix) and len(suffix) < 2:
        return None
    digits = suffix.translate(_DIGIT_FOLD)
    if not digits.isdigit():
        return None
    return f"{prefix}{digits}"


def _normalize_mppt(text: str) -> str | None:
    compact = re.sub(r"[^A-Z0-9]+", "", text.upper())
    match = re.fullmatch(r"(?:MPPT|MPT|MPP|MP)([A-Z0-9]{1,4})", compact)
    if match is None:
        return None
    digits = match.group(1).translate(_DIGIT_FOLD)
    if not re.fullmatch(r"\d{1,4}", digits):
        return None
    number = int(digits)
    return f"MPPT{number}" if 0 < number <= 999 else None


def _normalize_terminal(text: str, *, pv_style: bool) -> str | None:
    compact = re.sub(r"[^A-Z0-9]+", "", text.upper()).translate(_DIGIT_FOLD)
    match = re.fullmatch(r"PV0*(\d{1,3})", compact)
    if match is not None:
        number = int(match.group(1))
        return f"PV{number:02d}" if number > 0 else None
    if not pv_style and compact.isdigit() and int(compact) > 0:
        return str(int(compact))
    return None


def _normalize_string(text: str, group: str) -> str | None:
    cleaned = re.sub(r"[^A-Z0-9\s\-_/()]+", " ", text.upper())
    tokens = [token for token in cleaned.split() if token]
    if len(tokens) == 1:
        token = tokens[0]
        if token.startswith(group) and len(token) > len(group):
            tokens = [group, token[len(group):]]
        match = re.fullmatch(r"([A-Z]+\d+[A-Z]+\d+)", token)
        if len(tokens) == 1 and match is not None:
            first = re.match(r"[A-Z]+\d+", token)
            if first is None:
                return None
            prefix_text = first.group(0)
            rest = token[len(prefix_text):]
            tokens = [prefix_text, rest]
    if len(tokens) == 2:
        prefix = _normalize_group(tokens[0])
        suffix_raw = re.sub(r"[^A-Z0-9]+", "", tokens[1].upper())
        suffix_match = re.fullmatch(r"([A-Z]{1,8})([A-Z0-9]{1,5})", suffix_raw)
        if suffix_match is None:
            return None
        suffix_prefix, suffix_tail = suffix_match.groups()
        if suffix_tail.isdigit():
            suffix_digits = suffix_tail
        elif re.search(r"\d", suffix_tail):
            return None
        else:
            suffix_digits = suffix_tail.translate(_DIGIT_FOLD)
            if not suffix_digits.isdigit():
                return None
        suffix = f"{suffix_prefix}{suffix_digits}"
        if prefix == group and suffix is not None and re.search(r"\d", suffix):
            return f"{prefix} {suffix}"
    if len(tokens) == 1 and tokens[0].isdigit():
        return f"{group}-{int(tokens[0]):02d}"
    return None


def _cell_index_for_row(cells: list[_Cell], row_top: int, row_bottom: int) -> int | None:
    middle = (row_top + row_bottom) / 2
    for index, cell in enumerate(cells):
        if cell.bbox_px[1] <= middle < cell.bbox_px[3]:
            return index
    return None


def _column_score(texts: list[str], kind: str, physical_rows: int) -> tuple[float, int]:
    values = [text.strip() for text in texts if text.strip()]
    if not values:
        return 0.0, 0
    if kind == "terminal":
        matched = sum(_normalize_terminal(value, pv_style=True) is not None for value in values)
    elif kind == "mppt":
        matched = sum(_normalize_mppt(value) is not None for value in values)
    elif kind == "string":
        matched = sum(len(re.findall(r"[A-Z]{1,8}\d{1,4}", value.upper())) >= 2 for value in values)
    elif kind == "group":
        # Locate merged inverter columns even when the unrestricted probe saw O or I for digits.
        matched = sum(_normalize_group(value) is not None or
                      bool(re.fullmatch(r"[A-Z]+[0-9OQIL]{2,5}", value.upper())) for value in values)
    elif kind == "integer":
        matched = sum(bool(re.fullmatch(r"\d{1,5}", value.strip(" \"'‘’“”,.;:"))) for value in values)
    else:
        return 0.0, 0
    score = matched / len(values)
    if kind == "group" and physical_rows >= 4 and len(values) > physical_rows * 0.45:
        score *= 0.5
    return score, matched


def _pixel_bbox(mapping: _ImageMapping, bbox: tuple[int, int, int, int]) -> list[float]:
    scale_x = mapping.bbox[2] - mapping.bbox[0]
    scale_y = mapping.bbox[3] - mapping.bbox[1]
    a, b, c, d, e, f = mapping.rotation
    x0, y0, x1, y1 = bbox
    points = []
    for px, py in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        source_x = mapping.bbox[0] + (px / max(1, mapping.width)) * scale_x
        source_y = mapping.bbox[1] + (py / max(1, mapping.height)) * scale_y
        display_x = a * source_x + c * source_y + e
        display_y = b * source_x + d * source_y + f
        points.append((display_x, display_y))
    xs, ys = zip(*points)
    return [min(xs), min(ys), max(xs), max(ys)]


def _reference(mapping: _ImageMapping, bbox: tuple[int, int, int, int]) -> dict[str, Any]:
    return {
        "page": mapping.page,
        "coordinate_frame": "pdf_display_pt",
        "bbox": _pixel_bbox(mapping, bbox),
        "raster_xref": mapping.xref,
        "raster_bbox_px": list(bbox),
    }


def _cell_reference(mapping: _ImageMapping, cell: _Cell) -> dict[str, Any]:
    return _reference(mapping, cell.ink_bbox_px or cell.bbox_px)


def _parse_header(cells: dict[int, _Cell], semantics: Any) -> tuple[dict[int, str], bool]:
    first_cells = [(index, cell) for index, cell in sorted(cells.items()) if not cell.blank]
    frames = [(index, cell.frame) for index, cell in first_cells if cell.frame is not None]
    texts, error = _ocr_frames(frames, language="chi_sim+eng", psm="6", timeout=30)
    if error is not None:
        return {}, False
    mapped: dict[int, str] = {}
    for index, text in texts.items():
        field, _ = _header_hits(text, semantics)
        if field in {"inverter", "mppt", "terminal", "string", "count"} and field not in mapped.values():
            mapped[index] = field
    # Multi-line headers often keep only the short labels intact. Data rows
    # have vertically merged inverter and MPPT cells, unlike the header.
    labels = {compact_text(text) for text in texts.values()}
    aligned = len({cell.bbox_px[3] for cell in cells.values()}) == 1
    header = aligned and "mppt" in mapped.values() and len(labels & {"位置", "序号", "容配比", "备注"}) >= 2
    return mapped, len(mapped) >= 2 or header


def _read_table_region(
    gray: np.ndarray,
    horizontal: np.ndarray,
    vertical: np.ndarray,
    region: tuple[int, int, int, int],
    mapping: _ImageMapping,
    semantics: Any,
) -> dict[str, Any] | None:
    x0, y0, x1, y1 = region
    columns = _column_boundaries(vertical, x0, y0, x1, y1)
    if not columns:
        return None
    column_ranges = list(zip(columns, columns[1:]))
    row_boundaries = [
        _column_row_boundaries(horizontal, left, right, y0, y1)
        for left, right in column_ranges
    ]
    if any(len(values) < 2 for values in row_boundaries):
        return None

    column_cells: list[list[_Cell]] = []
    for (left, right), boundaries in zip(column_ranges, row_boundaries):
        column_cells.append([
            _prepare_cell(gray, left, top, right, bottom)
            for top, bottom in zip(boundaries, boundaries[1:])
        ])

    first_cells = {index: cells[0] for index, cells in enumerate(column_cells)}
    header_columns, has_header = _parse_header(first_cells, semantics)
    if has_header:
        for cells in column_cells:
            cells.pop(0)

    physical_rows = max(len(cells) for cells in column_cells)
    if physical_rows < 1:
        return None

    frame_entries: list[tuple[tuple[int, int], np.ndarray]] = []
    for column_index, cells in enumerate(column_cells):
        for cell_index, cell in enumerate(cells):
            if not cell.blank and cell.frame is not None:
                frame_entries.append(((column_index, cell_index), cell.frame))
    probe_text, probe_error = _ocr_frames(frame_entries, language="eng", psm="8", timeout=45)
    if probe_error is not None:
        return None

    column_texts = [
        [probe_text.get((column_index, cell_index), "") for cell_index in range(len(cells))]
        for column_index, cells in enumerate(column_cells)
    ]
    header_inverse = (
        {field: column_index for column_index, field in header_columns.items()}
        if has_header else {}
    )

    def best_column(kind: str, exclude: set[int]) -> tuple[int | None, float]:
        choices: list[tuple[float, int, int]] = []
        for column_index, texts in enumerate(column_texts):
            if column_index in exclude:
                continue
            score, matched = _column_score(texts, kind, physical_rows)
            if matched:
                choices.append((score, matched, column_index))
        if not choices:
            return None, 0.0
        score, _, index = max(choices)
        return index, score

    def reread_codes(indices, whitelist):
        # A free-text probe can turn digit glyphs into punctuation. Retry
        # just the candidate columns with the same alphabet as the final read.
        frames = [(key, image) for key, image in frame_entries if key[0] in indices]
        text, error = _ocr_frames(frames, language="eng", whitelist=whitelist, psm="7", timeout=30)
        if not error:
            for index in indices:
                column_texts[index] = [text.get((index, i), "") for i in range(len(column_cells[index]))]

    terminal_column = header_inverse.get("terminal")
    terminal_pv_style = True
    if terminal_column is None:
        terminal_column, terminal_score = best_column("terminal", set())
    else:
        terminal_score, _ = _column_score(column_texts[terminal_column], "terminal", physical_rows)
    if terminal_column is not None and terminal_score < 0.65:
        values = [text for text in column_texts[terminal_column] if text.strip()]
        numeric = sum(_normalize_terminal(value, pv_style=False) is not None for value in values)
        numeric_score = numeric / len(values) if values else 0.0
        if numeric_score >= 0.65:
            terminal_pv_style = False
            terminal_score = numeric_score
    if terminal_column is None or terminal_score < 0.65:
        return None

    mppt_column = header_inverse.get("mppt")
    if mppt_column is None:
        mppt_column, mppt_score = best_column("mppt", {terminal_column})
    else:
        mppt_score, _ = _column_score(column_texts[mppt_column], "mppt", physical_rows)
    if mppt_column is None or mppt_score < 0.65:
        return None

    string_column = header_inverse.get("string")
    if string_column is None:
        string_column, string_score = best_column("string", {terminal_column, mppt_column})
        if string_score < 0.60:
            reread_codes({i for i, cells in enumerate(column_cells)
                          if i not in (terminal_column, mppt_column) and len(cells) == physical_rows},
                         _STRING_WHITELIST)
            string_column, string_score = best_column("string", {terminal_column, mppt_column})
    else:
        string_score, _ = _column_score(column_texts[string_column], "string", physical_rows)
    if string_column is None or string_score < 0.60:
        return None

    count_column = header_inverse.get("count")
    if count_column is None:
        count_candidates: list[tuple[int, float, int]] = []
        for column_index in range(string_column + 1, len(column_cells)):
            score, matched = _column_score(column_texts[column_index], "integer", physical_rows)
            if matched >= 2:
                count_candidates.append((column_index - string_column, -score, column_index))
        count_column = min(count_candidates)[2] if count_candidates else None
    if count_column is None or count_column in {terminal_column, mppt_column, string_column}:
        return None

    group_column = header_inverse.get("inverter")
    if group_column is None:
        if not any(_column_score(texts, "group", physical_rows)[0] >= 0.65
                   for texts in column_texts[:mppt_column]):
            reread_codes({i for i in range(mppt_column) if len(column_cells[i]) <= max(3, physical_rows // 2)},
                         _CODE_WHITELIST)
        group_candidates: list[tuple[int, int, float, int]] = []
        for column_index in range(0, mppt_column):
            score, matched = _column_score(column_texts[column_index], "group", physical_rows)
            if score >= 0.65 and matched:
                nonblank = sum(bool(text.strip()) for text in column_texts[column_index])
                # Inverter blocks are merged, so their column normally has far fewer cells than physical rows.
                relation_penalty = 0 if nonblank <= max(3, physical_rows // 2) else physical_rows
                group_candidates.append((relation_penalty, mppt_column - column_index, -score, column_index))
        group_column = min(group_candidates)[3] if group_candidates else None
    if group_column is None or group_column in {terminal_column, mppt_column, string_column, count_column}:
        return None

    capacity_column: int | None = None
    for column_index in range(group_column + 1, mppt_column):
        texts = [text.strip(" \"'‘’“”,.") for text in column_texts[column_index] if text.strip()]
        if texts and sum(bool(re.fullmatch(r"\d+(?:\.\d+)?", text)) for text in texts) / len(texts) >= 0.75:
            capacity_column = column_index

    def read_column(
        column_index: int,
        whitelist: str | None,
        *,
        psm: str,
        indices: list[int] | None = None,
        extra_pad: int = 0,
    ) -> list[str] | None:
        cells = column_cells[column_index]
        selected = list(range(len(cells))) if indices is None else indices
        entries = [
            ((column_index, cell_index), frame)
            for cell_index in selected
            if (frame := cells[cell_index].frame) is not None
        ]
        if not entries:
            return [""] * len(cells)
        if extra_pad:
            entries = [(key, cv2.copyMakeBorder(frame, extra_pad, extra_pad, extra_pad, extra_pad,
                                                cv2.BORDER_CONSTANT, value=255))
                       for key, frame in entries]
        texts, error = _ocr_frames(
            entries, language="eng", whitelist=whitelist, psm=psm, timeout=30)
        if error is not None:
            return None
        return [texts.get((column_index, cell_index), "") for cell_index in range(len(cells))]

    def fill_invalid(
        column_index: int,
        texts: list[str],
        whitelist: str,
        valid: Callable[[str], bool],
        psm: str = "7",
    ) -> bool:
        invalid = [
            cell_index for cell_index, cell in enumerate(column_cells[column_index])
            if not cell.blank and cell.frame is not None and not valid(texts[cell_index])
        ]
        if not invalid:
            return True
        fallback = read_column(column_index, whitelist, psm=psm, indices=invalid)
        if fallback is None:
            return False
        for cell_index in invalid:
            if valid(fallback[cell_index]):
                texts[cell_index] = fallback[cell_index]
        return True

    terminal_psm8 = read_column(terminal_column, _TERMINAL_WHITELIST, psm="8")
    terminal_psm7 = read_column(terminal_column, _TERMINAL_WHITELIST, psm="7")
    if terminal_psm8 is None or terminal_psm7 is None:
        return None
    pv_votes = sum(
        "PV" in text.upper()
        for first, second in zip(terminal_psm8, terminal_psm7)
        for text in (first, second)
    )
    if pv_votes:
        terminal_pv_style = True

    mppt_texts = read_column(mppt_column, _MPPT_WHITELIST, psm="8")
    group_texts = read_column(group_column, _CODE_WHITELIST, psm="7")
    count_texts = read_column(count_column, _COUNT_WHITELIST, psm="7")
    if mppt_texts is None or group_texts is None or count_texts is None:
        return None
    if not fill_invalid(mppt_column, mppt_texts, _MPPT_WHITELIST,
                       lambda text: _normalize_mppt(text) is not None):
        return None
    if not fill_invalid(group_column, group_texts, _CODE_WHITELIST,
                       lambda text: _normalize_group(text) is not None, psm="8"):
        return None
    if not fill_invalid(count_column, count_texts, _COUNT_WHITELIST,
                       lambda text: bool(re.fullmatch(r"\d{1,5}", text.strip())), psm="8"):
        return None

    string_psm8 = read_column(string_column, _STRING_WHITELIST, psm="8")
    string_psm7 = read_column(string_column, _STRING_WHITELIST, psm="7")
    if string_psm8 is None or string_psm7 is None:
        return None

    seq_column = header_inverse.get("seq")
    if seq_column is None:
        seq_candidates: list[tuple[float, int, int]] = []
        for column_index in range(0, group_column):
            score, matched = _column_score(column_texts[column_index], "integer", physical_rows)
            nonblank = sum(bool(text.strip()) for text in column_texts[column_index])
            if matched >= max(2, round(physical_rows * 0.6)) and nonblank >= physical_rows * 0.7:
                seq_candidates.append((score, matched, column_index))
        seq_column = max(seq_candidates)[2] if seq_candidates else None
    seq_texts: list[str] | None = None
    if seq_column is not None:
        seq_texts = read_column(seq_column, _COUNT_WHITELIST, psm="8")
        if seq_texts is None:
            return None
        if not fill_invalid(seq_column, seq_texts, _COUNT_WHITELIST,
                           lambda text: bool(re.fullmatch(r"\d{1,6}", text.strip()))):
            return None

    capacity_texts: list[str] | None = None
    if capacity_column is not None:
        capacity_texts = read_column(capacity_column, "0123456789.", psm="8")
        if capacity_texts is None:
            return None

    physical_boundaries = row_boundaries[terminal_column]
    if has_header:
        physical_boundaries = physical_boundaries[1:]
    physical_intervals = list(zip(physical_boundaries, physical_boundaries[1:]))

    rows: list[dict[str, Any]] = []
    terminals: list[dict[str, Any]] = []
    mppt_inventory: list[dict[str, Any]] = []
    inverters: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, Any]] = []
    seen_mppts: set[tuple[str, str]] = set()
    for row_top, row_bottom in physical_intervals:
        terminal_index = _cell_index_for_row(column_cells[terminal_column], row_top, row_bottom)
        mppt_index = _cell_index_for_row(column_cells[mppt_column], row_top, row_bottom)
        group_index = _cell_index_for_row(column_cells[group_column], row_top, row_bottom)
        string_index = _cell_index_for_row(column_cells[string_column], row_top, row_bottom)
        count_index = _cell_index_for_row(column_cells[count_column], row_top, row_bottom)
        terminal_cell = column_cells[terminal_column][terminal_index] if terminal_index is not None else None
        mppt_cell = column_cells[mppt_column][mppt_index] if mppt_index is not None else None
        group_cell = column_cells[group_column][group_index] if group_index is not None else None
        string_cell = column_cells[string_column][string_index] if string_index is not None else None
        count_cell = column_cells[count_column][count_index] if count_index is not None else None

        terminal_raw8 = terminal_psm8[terminal_index] if terminal_index is not None else ""
        terminal_raw7 = terminal_psm7[terminal_index] if terminal_index is not None else ""
        terminal8 = _normalize_terminal(terminal_raw8, pv_style=terminal_pv_style)
        terminal7 = _normalize_terminal(terminal_raw7, pv_style=terminal_pv_style)
        if terminal8 is None and terminal7 is None and terminal_index is not None and (terminal_raw8 or terminal_raw7):
            padded = read_column(terminal_column, _TERMINAL_WHITELIST, psm="7",
                                 indices=[terminal_index], extra_pad=10)
            if padded:
                terminal_raw7 = padded[terminal_index]
                terminal7 = _normalize_terminal(terminal_raw7, pv_style=terminal_pv_style)
        mppt_text = mppt_texts[mppt_index] if mppt_index is not None else ""
        group_text = group_texts[group_index] if group_index is not None else ""
        mppt = _normalize_mppt(mppt_text)
        group = _normalize_group(group_text)

        conflict: tuple[str, list[str]] | None = None
        if terminal8 is not None and terminal7 is not None and terminal8 != terminal7:
            conflict = ("terminal", [terminal_raw8, terminal_raw7])
            if terminal_index is not None and terminals and terminals[-1]["inverter_id"] == group:
                prior = int(terminals[-1]["terminal"].removeprefix("PV"))
                reread = read_column(terminal_column, _TERMINAL_WHITELIST, psm="7",
                                     indices=[terminal_index], extra_pad=10)
                if reread:
                    check = _normalize_terminal(reread[terminal_index], pv_style=terminal_pv_style)
                    if check in (terminal8, terminal7) and int(check.removeprefix("PV")) == prior + 1:
                        conflict = None
                        terminal8, terminal_raw8 = check, reread[terminal_index]
        terminal = terminal8 if terminal8 is not None else terminal7
        terminal_text = terminal_raw8 if terminal8 is not None else terminal_raw7

        if conflict is not None:
            field, candidates = conflict
            unresolved.append({
                "reason": "raster_access_ocr_conflict",
                "source_ref": _reference(mapping, (x0, row_top, x1, row_bottom)),
                "field": field,
                "candidates": candidates,
                "group_id": group,
                "mppt": mppt,
            })
            continue
        if terminal is None or mppt is None or group is None or terminal_cell is None or mppt_cell is None or group_cell is None:
            if any(cell is not None and not cell.blank for cell in (terminal_cell, mppt_cell, group_cell)):
                unresolved.append({
                    "reason": "raster_access_key_unresolved",
                    "source_ref": _reference(mapping, (x0, row_top, x1, row_bottom)),
                    "terminal_text": terminal_text,
                    "mppt_text": mppt_text,
                    "group_text": group_text,
                })
            continue

        key = (group, mppt)
        if key not in seen_mppts:
            seen_mppts.add(key)
            mppt_inventory.append({
                "inverter_id": group,
                "mppt": mppt,
                "source_ref": _cell_reference(mapping, mppt_cell),
            })
        inverters.setdefault(group, {
            "group_id": group,
            "inverter_id": group,
            "source_refs": [_reference(mapping, group_cell.bbox_px)],
        })

        string_raw8 = string_psm8[string_index] if string_index is not None else ""
        string_raw7 = string_psm7[string_index] if string_index is not None else ""
        string8 = _normalize_string(string_raw8, group)
        string7 = _normalize_string(string_raw7, group)
        string_conflict = string8 is not None and string7 is not None and string8 != string7
        string_id = string8 if string8 is not None else string7
        string_raw = string_raw8 if string8 is not None else string_raw7
        string_has_ink = bool(string_cell and not string_cell.blank)
        if (string_id is None and string_has_ink and string_index is not None
                and all(not raw.strip() or raw.split()[0] == group for raw in (string_raw7, string_raw8))):
            reread = read_column(string_column, _STRING_WHITELIST, psm="7",
                                 indices=[string_index], extra_pad=10)
            if reread:
                string_raw = reread[string_index]
                string_id = _normalize_string(string_raw, group)

        count_raw = count_texts[count_index] if count_index is not None else ""
        count_match = re.fullmatch(r"\d{1,5}", count_raw.strip(" \"'‘’“”,.;:"))
        count = int(count_match.group(0)) if count_match else None

        seq_value: int | None = None
        if seq_column is not None and seq_texts is not None:
            seq_index = _cell_index_for_row(column_cells[seq_column], row_top, row_bottom)
            seq_cell = column_cells[seq_column][seq_index] if seq_index is not None else None
            seq_raw = seq_texts[seq_index] if seq_index is not None else ""
            seq_match = re.fullmatch(r"\d{1,6}", seq_raw.strip())
            if seq_match is not None:
                seq_value = int(seq_match.group(0))
            elif seq_cell is not None and not seq_cell.blank:
                unresolved.append({
                    "reason": "raster_access_sequence_unresolved",
                    "source_ref": _reference(mapping, (x0, row_top, x1, row_bottom)),
                    "observed_text": seq_raw,
                    "group_id": group,
                    "mppt": mppt,
                    "terminal": terminal,
                })

        usage_status = "unused"
        if string_conflict:
            usage_status = "unknown"
            unresolved.append({
                "reason": "raster_access_ocr_conflict",
                "field": "string",
                "source_ref": _reference(mapping, string_cell.bbox_px if string_cell else (x0, row_top, x1, row_bottom)),
                "candidates": [string_raw8, string_raw7],
                "group_id": group,
                "mppt": mppt,
                "terminal": terminal,
            })
        elif string_id is not None:
            usage_status = "used"
        elif string_has_ink and string_cell is not None:
            usage_status = "unknown"
            unresolved.append({
                "reason": "raster_access_string_unresolved",
                "source_ref": _reference(mapping, string_cell.bbox_px),
                "observed_text": string_raw,
                "observed_candidates": [string_raw8, string_raw7],
                "group_id": group,
                "mppt": mppt,
                "terminal": terminal,
            })
        elif count is not None and count > 0:
            usage_status = "unknown"
            unresolved.append({
                "reason": "raster_access_empty_string_positive_count",
                "source_ref": _reference(mapping, string_cell.bbox_px if string_cell else (x0, row_top, x1, row_bottom)),
                "group_id": group,
                "mppt": mppt,
                "terminal": terminal,
                "count": count,
            })

        terminal_entry: dict[str, Any] = {
            "inverter_id": group,
            "mppt": mppt,
            "terminal": terminal,
            "source_ref": _cell_reference(mapping, terminal_cell),
            "mppt_source_ref": _cell_reference(mapping, mppt_cell),
            "usage_status": usage_status,
        }
        if seq_value is not None:
            terminal_entry["seq"] = seq_value
        if string_cell is not None:
            terminal_entry["usage_source_ref"] = _cell_reference(mapping, string_cell)
            terminal_entry["usage_marker"] = string_raw if string_has_ink else "blank"
        terminals.append(terminal_entry)

        if string_id is None or usage_status != "used" or string_cell is None:
            continue
        block_ref = _reference(mapping, group_cell.bbox_px)
        row: dict[str, Any] = {
            "string_id": string_id,
            "group_id": group,
            "inverter_id": group,
            "mppt": mppt,
            "terminal": terminal,
            "source_ref": _cell_reference(mapping, string_cell),
            "mppt_source_ref": _cell_reference(mapping, mppt_cell),
            "terminal_source_ref": _cell_reference(mapping, terminal_cell),
            "access_block_ref": block_ref,
        }
        if seq_value is not None:
            row["seq"] = seq_value
        if count is not None and count > 0 and count_cell is not None:
            row["count"] = count
            row["count_source_ref"] = _cell_reference(mapping, count_cell)
        elif count_cell is not None and not count_cell.blank:
            unresolved.append({
                "reason": "raster_access_count_unresolved",
                "source_ref": _reference(mapping, count_cell.bbox_px),
                "string_id": string_id,
                "observed_text": count_raw,
            })
        if capacity_column is not None and capacity_texts is not None:
            capacity_index = _cell_index_for_row(column_cells[capacity_column], row_top, row_bottom)
            capacity_text = capacity_texts[capacity_index] if capacity_index is not None else ""
            capacity = re.search(r"\d+(?:\.\d+)?", capacity_text)
            if capacity is not None:
                row["inverter_capacity_kw"] = float(capacity.group(0))
        rows.append(row)

    if not rows:
        return None

    if any("seq" not in terminal for terminal in terminals) or any(
        b["seq"] != a["seq"] + 1 for a, b in zip(terminals, terminals[1:])
    ):
        for entry in terminals + rows:
            entry.pop("seq", None)

    table_ref = _reference(mapping, region)
    return {
        "source_ref": table_ref,
        "inverters": list(inverters.values()),
        "mppt_inventory": mppt_inventory,
        "terminal_inventory": terminals,
        "rows": rows,
        "unresolved": unresolved,
        "raster_table": {
            "bbox_px": list(region),
            "columns_px": columns,
            "physical_rows": physical_rows,
            "header": has_header,
        },
    }


def _pixmap_grayscale(document: Any, info: dict[str, Any]) -> np.ndarray | None:
    import pymupdf

    xref = info.get("xref")
    if not xref:
        return None
    try:
        pixmap = pymupdf.Pixmap(document, xref)
        if pixmap.colorspace is not None and pixmap.colorspace.n not in (1, 3):
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
        if pixmap.alpha:
            pixmap = pymupdf.Pixmap(pixmap, 0)
        channels = pixmap.n
        if channels not in (1, 3):
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
            channels = 3
        rows: np.ndarray = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.stride)
        pixels = rows[:, :pixmap.width * channels].reshape(pixmap.height, pixmap.width, channels)
        if channels == 1:
            return pixels[:, :, 0]
        return cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
    except (RuntimeError, ValueError):
        return None


def raster_access(drawing: Path, page: int) -> dict[str, Any] | None:
    """Read embedded image access tables on one PDF page.

    The returned object follows ``read_page_access`` and can be passed to
    ``pdf_tables.access_rows``.  Image-only uncertainty is reported in
    ``unresolved``; a page without a defensible table returns ``None``.
    """
    import pymupdf

    drawing = Path(drawing)
    semantics = resolve_profile(None)
    with pymupdf.open(drawing) as document:
        if not 1 <= page <= len(document):
            raise ValueError(f"Access-table page must be in 1..{len(document)}: {page}")
        pdf_page = document[page - 1]
        page_bbox = list(pdf_page.rect)
        a, b, c, d, e, f = pdf_page.rotation_matrix
        page_rotation = (a, b, c, d, e, f)
        images = pdf_page.get_image_info(xrefs=True)
        tables = []
        failures: list[dict[str, Any]] = []
        for info in images:
            gray = _pixmap_grayscale(document, info)
            if gray is None or gray.shape[0] < 120 or gray.shape[1] < 160:
                continue
            left, top, right, bottom = info["bbox"]
            bbox = (left, top, right, bottom)
            mapping = _ImageMapping(
                page=page,
                width=gray.shape[1],
                height=gray.shape[0],
                bbox=bbox,
                rotation=page_rotation,
                xref=info.get("xref"),
            )
            _, horizontal, vertical = _line_masks(gray)
            for region in _table_bands(horizontal, vertical):
                parsed = _read_table_region(gray, horizontal, vertical, region, mapping, semantics)
                if parsed is not None:
                    tables.append(parsed)
                else:
                    failures.append({"reason": "raster_table_unverified", "source_ref": _reference(mapping, region)})

    if not tables:
        return None

    rows = []
    inverters_by_id: dict[str, dict[str, Any]] = {}
    mppts_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    terminals = []
    unresolved = list(failures)
    source_refs = []
    for table in tables:
        source_refs.append(table["source_ref"])
        unresolved.extend(table["unresolved"])
        for entry in table["inverters"]:
            existing = inverters_by_id.setdefault(entry["inverter_id"], {
                "group_id": entry["group_id"],
                "inverter_id": entry["inverter_id"],
                "source_refs": [],
            })
            for reference in entry.get("source_refs") or []:
                if reference not in existing["source_refs"]:
                    existing["source_refs"].append(reference)
        for entry in table["mppt_inventory"]:
            key = (entry["inverter_id"], entry["mppt"])
            existing = mppts_by_key.setdefault(key, dict(entry))
            if entry.get("source_ref") and entry["source_ref"] != existing.get("source_ref"):
                existing.setdefault("source_refs", [existing["source_ref"]])
                if entry["source_ref"] not in existing["source_refs"]:
                    existing["source_refs"].append(entry["source_ref"])
        terminals.extend(table["terminal_inventory"])
        rows.extend(table["rows"])
    if not rows:
        return None

    by_terminal = defaultdict(list)
    for row in rows:
        by_terminal[(row["group_id"], row["terminal"])].append(row)
    for (group_id, terminal), entries in by_terminal.items():
        if len(entries) == 1:
            continue
        values = {(row["mppt"], row["string_id"], row.get("count")) for row in entries}
        unresolved.append({
            "reason": "raster_access_duplicate_terminal",
            "group_id": group_id,
            "terminal": terminal,
            "conflict": len(values) > 1,
            "candidates": entries,
        })
    page_ref = {
        "page": page,
        "coordinate_frame": "pdf_display_pt",
        "bbox": page_bbox,
    }
    return {
        "page": page,
        "source_ref": page_ref,
        "inverters": list(inverters_by_id.values()),
        "mppt_inventory": list(mppts_by_key.values()),
        "terminal_inventory": terminals,
        "rows": rows,
        "unresolved": unresolved,
        "raster_source_refs": source_refs,
    }
