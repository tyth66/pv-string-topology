"""Recover column access tables drawn as stroked vector grids and outlined glyphs."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from typing import Any, Sequence

from pv_topology.extract.access.raster_table import _ocr_frames
from pv_topology.extract.glyph.strokes import spatial_groups, stroke_components
import numpy as np
from shapely import box as boxes_from_coords
from pv_topology.extract.semantics import compact_text, resolve_profile


_FIELDS = ("mppt", "terminal", "string", "count")
_DIGIT_FOLD = str.maketrans({"O": "0", "Q": "0"})
_CODE_WHITELIST = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ#-()"
_WHITELISTS = {
    "mppt": "MPT0123456789",
    "terminal": "PV0123456789",
    "string": _CODE_WHITELIST,
    "count": "0123456789",
}


@dataclass(frozen=True)
class Grid:
    bbox: tuple[float, float, float, float]
    rows: tuple[float, ...]
    cols: tuple[float, ...]
    stroke_width: float
    line_seqnos: frozenset[int]
    rules: tuple[tuple[float, ...], ...]


@dataclass
class _Word:
    field: str
    glyphs: list[dict[str, Any]]
    bbox: list[float]
    seqnos: list[int]
    row: int
    col: int
    value: Any = None


def _cluster(values: list[float], tolerance: float) -> list[float]:
    groups: list[list[float]] = []
    for value in sorted(values):
        if not groups or value - groups[-1][-1] > tolerance:
            groups.append([value])
        else:
            groups[-1].append(value)
    return [sum(group) / len(group) for group in groups]


def _inside(bounds: Sequence[float], bbox: list[float]) -> bool:
    return (bounds[0] - .5 <= bbox[0] and bbox[2] <= bounds[2] + .5
            and bounds[1] - .5 <= bbox[1] and bbox[3] <= bounds[3] + .5)


def _grid_lines(paths: list[dict[str, Any]], bounds: Sequence[float]):
    lines = []
    for path in paths:
        width = path.get("width_pt")
        items = path.get("items") or []
        if (path.get("type") != "s" or not width or width > 2.0
                or len(items) != 1 or items[0][0] != "l"):
            continue
        a, b, c, d = path["bbox_pt"]
        if min(c - a, d - b) > 1 or max(c - a, d - b) < 20 or not _inside(bounds, [a, b, c, d]):
            continue
        orientation = "h" if c - a >= d - b else "v"
        lines.append((path, orientation))
    return lines


def detect_stroked_grids(record: dict[str, Any], bounds: list[float] | None = None) -> list[Grid]:
    """Find independent, table-sized rectangular grids connected by their border lines."""

    page_bounds = tuple(float(value) for value in record["display_bbox_pt"])
    scope = tuple(float(value) for value in (bounds or page_bounds))
    lines = _grid_lines(record.get("paths") or [], scope)
    if len(lines) < 8:
        return []
    boxes = [path["bbox_pt"] for path, _ in lines]
    x, y, u, v = np.array(boxes).T
    groups = spatial_groups(range(len(lines)), boxes_from_coords(x, y, u, v), boxes_from_coords(x-1, y-1, u+1, v+1))
    grids = []
    page_width = page_bounds[2] - page_bounds[0]
    page_height = page_bounds[3] - page_bounds[1]
    for indices in groups:
        horizontal = [i for i in indices if lines[i][1] == "h"]
        vertical = [i for i in indices if lines[i][1] == "v"]
        if len(horizontal) < 3 or len(vertical) < 3:
            continue
        component_boxes = [boxes[i] for i in indices]
        box = (min(b[0] for b in component_boxes), min(b[1] for b in component_boxes),
               max(b[2] for b in component_boxes), max(b[3] for b in component_boxes))
        width, height = box[2] - box[0], box[3] - box[1]
        if width > page_width * .75 or height > page_height * .75:
            continue
        tolerance = max(1.0, min(width, height) * .003)
        rows = _cluster([(boxes[i][1] + boxes[i][3]) / 2 for i in horizontal
                         if boxes[i][2] - boxes[i][0] >= .5 * width], tolerance)
        cols = _cluster([(boxes[i][0] + boxes[i][2]) / 2 for i in vertical
                         if boxes[i][3] - boxes[i][1] >= .5 * height], tolerance)
        if len(rows) < 4 or len(cols) not in (4, 5):
            continue
        widths = [lines[i][0]["width_pt"] for i in indices if lines[i][0].get("width_pt")]
        # A merged MPPT cell spans every row until a rule crosses its column.
        rules = tuple(tuple(_cluster([(boxes[i][1]+boxes[i][3])/2 for i in horizontal
                                      if boxes[i][0] <= (left+right)/2 <= boxes[i][2]], tolerance))
                      for left, right in zip(cols, cols[1:]))
        grids.append(Grid(tuple(round(value, 3) for value in box), tuple(rows), tuple(cols),
                          float(Counter(round(value, 3) for value in widths).most_common(1)[0][0]),
                          frozenset(lines[i][0]["seqno"] for i in indices), rules))
    return sorted(grids, key=lambda grid: (grid.bbox[1], grid.bbox[0]))


def _glyph_paths(paths: list[dict[str, Any]], grid: Grid) -> list[dict[str, Any]]:
    x0, y0, x1, y1 = grid.bbox
    selected = []
    for path in paths:
        if (path.get("seqno") in grid.line_seqnos or path.get("type") != "s"
                or abs((path.get("width_pt") or 0) - grid.stroke_width) > max(.06, grid.stroke_width * .12)):
            continue
        a, b, c, d = path["bbox_pt"]
        if (x0 - .2 <= a and c <= x1 + .2 and y0 - .2 <= b and d <= y1 + .2
                and 0 < max(c - a, d - b) <= 12):
            selected.append(path)
    return selected


def _render(paths: list[dict[str, Any]], box: Sequence[float],
            *, scale: int | float = 10, line_width: int = 10, padding: int = 20):
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw

    x0, y0, x1, y1 = box
    width = max(1, int(round((x1 - x0) * scale)) + 2 * padding)
    height = max(1, int(round((y1 - y0) * scale)) + 2 * padding)
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    for path in paths:
        for item in path.get("items") or []:
            if item[0] != "l":
                continue
            points = [(padding + (point[0] - x0) * scale, padding + (point[1] - y0) * scale)
                      for point in item[1:]]
            draw.line(points, fill=0, width=line_width)
    array = np.asarray(image)
    array = cv2.resize(array, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    _, array = cv2.threshold(array, 180, 255, cv2.THRESH_BINARY)
    return array


def _render_separated(glyphs: list[dict[str, Any]], *, scale: int = 12, line_width: int = 10, padding: int = 40):
    """Keep adjacent outlined digits separate so a narrow leading 1 is not dropped."""
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw

    glyphs = sorted(glyphs, key=lambda glyph: glyph["bbox"][0])
    heights = [glyph["bbox"][3] - glyph["bbox"][1] for glyph in glyphs]
    gap = max(1.0, float(np.median(heights)) * .9)
    top = min(glyph["bbox"][1] for glyph in glyphs)
    bottom = max(glyph["bbox"][3] for glyph in glyphs)
    widths = [int(round((glyph["bbox"][2] - glyph["bbox"][0]) * scale)) for glyph in glyphs]
    width = 2 * padding + sum(widths) + int(round(gap * scale)) * max(0, len(glyphs) - 1)
    height = 2 * padding + int(round((bottom - top) * scale))
    image = Image.new("L", (max(1, width), max(1, height)), 255)
    draw = ImageDraw.Draw(image)
    x = padding
    for glyph, glyph_width in zip(glyphs, widths, strict=True):
        x0 = glyph["bbox"][0]
        for path in glyph["paths"]:
            for item in path.get("items") or []:
                if item[0] != "l":
                    continue
                points = [(x + (point[0] - x0) * scale, padding + (point[1] - top) * scale)
                          for point in item[1:]]
                draw.line(points, fill=0, width=line_width)
        x += glyph_width + int(round(gap * scale))
    array = np.asarray(image)
    array = cv2.resize(array, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    _, array = cv2.threshold(array, 180, 255, cv2.THRESH_BINARY)
    return array


def _row_paths(glyphs: list[dict[str, Any]], grid: Grid, index: int) -> list[dict[str, Any]]:
    top, bottom = grid.rows[index], grid.rows[index + 1]
    return [path for path in glyphs
            if top - .3 <= (path["bbox_pt"][1] + path["bbox_pt"][3]) / 2 <= bottom + .3]


def _recognized_fields(text: str, profile) -> dict[str, int]:
    compact = compact_text(text)
    fields = {}
    for field, aliases in (profile.headers or {}).items():
        if field not in _FIELDS:
            continue
        if field == "count":
            aliases = (*aliases, "数量")
        elif field == "terminal":
            aliases = (*aliases, "直流端子")
        positions = [position for alias in aliases
                     if (key := compact_text(alias)) and (position := compact.find(key)) >= 0]
        if positions:
            fields[field] = min(positions)
    return fields


def _headers(glyphs: list[list[dict[str, Any]]], grids: list[Grid], profile):
    candidates = []
    for index, grid in enumerate(grids):
        for row in range(min(3, len(grid.rows)-1)):
            strokes = _row_paths(glyphs[index], grid, row)
            if not strokes or not all(
                    any(x0 <= p["bbox_pt"][0] and p["bbox_pt"][2] <= x1 for p in strokes)
                    for x0, x1 in zip(grid.cols, grid.cols[1:])):
                continue
            candidates.append(((index, row), _render(strokes,
                                                    (grid.bbox[0], grid.rows[row], grid.bbox[2], grid.rows[row + 1]),
                                                    scale=10, line_width=8)))
            break
    texts, error = _ocr_frames(candidates, language="chi_sim+eng", psm="7", timeout=60)
    if error:
        raise ValueError(f"Failed to read outlined table headers: {error}")
    mapping: dict[int, tuple[int, list[str]]] = {}
    for (index, row), text in texts.items():
        width = len(grids[index].cols) - 1
        located = sorted((position, field) for field, position in _recognized_fields(text, profile).items())
        if len(located) == len({position for position, _ in located}) == width:
            mapping[index] = (row, [field for _, field in located])
    return mapping


def _group_glyphs(glyphs: list[dict[str, Any]], grid: Grid, data_start: int) -> list[_Word]:
    data = [path for path in glyphs
            if (grid.rows[data_start] + .2) <= (path["bbox_pt"][1] + path["bbox_pt"][3]) / 2
            <= (grid.bbox[3] - .2)]
    glyphs_by_row = stroke_components(data, .35)
    rows: list[dict[str, Any]] = []
    for glyph in sorted(glyphs_by_row, key=lambda item: (item["bbox"][1], item["bbox"][0])):
        a, b, c, d = glyph["bbox"]
        target = next((row for row in rows if min(d, row["y1"]) - max(b, row["y0"]) >= -.3), None)
        if target is None:
            rows.append({"y0": b, "y1": d, "glyphs": [glyph]})
        else:
            target["glyphs"].append(glyph)
            target["y0"], target["y1"] = min(target["y0"], b), max(target["y1"], d)
    words: list[_Word] = []
    for row in sorted(rows, key=lambda item: item["y0"]):
        groups: list[list[dict[str, Any]]] = []
        for glyph in sorted(row["glyphs"], key=lambda item: item["bbox"][0]):
            if not groups or glyph["bbox"][0] - max(item["bbox"][2] for item in groups[-1]) > 8:
                groups.append([glyph])
            else:
                groups[-1].append(glyph)
        for group in groups:
            boxes = [item["bbox"] for item in group]
            bbox = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes)]
            center = ((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)
            col = next((i for i in range(len(grid.cols) - 1)
                        if grid.cols[i] <= center[0] < grid.cols[i + 1]), None)
            word_row = next((i for i in range(len(grid.rows) - 1)
                             if grid.rows[i] <= center[1] < grid.rows[i + 1]), None)
            if col is None or word_row is None:
                continue
            words.append(_Word("", group, bbox,
                               [path["seqno"] for item in group for path in item["paths"]],
                               word_row, col))
    return words


def _serial(text):
    # Only the numeric fields of a complete serial may contain OCR substitutions.
    compact = re.sub(r"\s+", "", text).upper()
    match = re.fullmatch(r"(\d+)[#H]([A-Z]+?)([0-9OQ]+)-([0-9OQ]+)", compact)
    if match is None:
        return
    group = f"{match[1]}#{match[2]}{match[3].translate(_DIGIT_FOLD)}"
    return group, group + "-" + match[4].translate(_DIGIT_FOLD)


def _read_leading_digits(words: list[_Word]) -> None:
    # Re-read the isolated glyph, never guess a number from an ambiguous letter.
    ambiguous = [w for w in words if len(w.value) == len(w.glyphs)
                 and re.fullmatch(r"[A-Z][#H][A-Z]+[0-9OQ]+-[0-9OQ]+", w.value)]
    if not ambiguous:
        return
    frames = [(i, _render(w.glyphs[0]["paths"], w.glyphs[0]["bbox"]))
              for i, w in enumerate(ambiguous)]
    digits, error = _ocr_frames(frames, language="eng", whitelist="0123456789", psm="8", timeout=45)
    if error:
        raise ValueError(f"Failed to re-read outlined serials: {error}")
    for i, digit in digits.items():
        if re.fullmatch(r"[0-9]", digit):
            ambiguous[i].value = digit + ambiguous[i].value[1:]


def _ref(word: _Word, source: dict[str, Any] | None, page: int) -> dict[str, Any]:
    return {**(source or {}), "page": page, "bbox": word.bbox, "coordinate_frame": "pdf_display_pt", "seqnos": word.seqnos}


def read_stroked_access_tables(record: dict[str, Any], *, bounds: list[float] | None = None,
                               semantics: Any = None, source: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Parse conventional column tables from outlined PDF text and stroked vector grids."""

    profile = resolve_profile(semantics)
    grids = detect_stroked_grids(record, bounds)
    if not grids:
        return []
    paths = record.get("paths") or []
    glyphs = [_glyph_paths(paths, grid) for grid in grids]
    if not any(len(group) >= 12 for group in glyphs):
        return []
    headers = _headers(glyphs, grids, profile)
    tables: list[tuple[Grid, dict[int, list[_Word]], list[str]]] = []
    for index, grid in enumerate(grids):
        if index not in headers:
            continue
        header_row, fields = headers[index]
        if not {"mppt", "terminal", "string"} <= set(fields):
            continue
        words = _group_glyphs(glyphs[index], grid, header_row + 1)
        by_cell: dict[int, list[_Word]] = defaultdict(list)
        for word in words:
            word.field = fields[word.col]
            by_cell[word.row].append(word)
        tables.append((grid, dict(by_cell), fields))
    if not tables:
        return []

    frames_by_field: dict[str, list[tuple[Any, Any]]] = defaultdict(list)
    for table_index, (_, cells, _) in enumerate(tables):
        for row, words in cells.items():
            for word_index, word in enumerate(words):
                key = (table_index, row, word_index)
                image = (_render_separated(word.glyphs) if word.field == "count" else _render(
                    [path for glyph in word.glyphs for path in glyph["paths"]], word.bbox,
                    scale=10, line_width=10))
                frames_by_field[word.field].append((key, image))
    for field, frames in frames_by_field.items():
        texts, error = _ocr_frames(frames, language="eng", whitelist=_WHITELISTS[field], psm="8", timeout=90)
        if error:
            raise ValueError(f"Failed to read outlined {field} cells: {error}")
        for frame in frames:
            key = frame[0]
            table_index, row, word_index = key
            tables[table_index][1][row][word_index].value = texts.get(key, "")

    _read_leading_digits([word for _, cells, _ in tables for row in cells.values()
                          for word in row if word.field == "string"])
    parsed = []
    page = record["page"]
    for grid, cells, fields in tables:
        issues = []
        strings = [w for row in cells.values() for w in row if w.field == "string"]
        groups = {serial[0] for word in strings if (serial := _serial(word.value))}
        if len(groups) != 1:
            continue
        group, = groups
        serials = {id(word): _serial(word.value) for word in strings}
        inverter_refs = [_ref(word, source, page) for word in strings if serials[id(word)]]
        rules = grid.rules[fields.index("mppt")]
        owners: dict[int, list[_Word]] = defaultdict(list)
        mppts, terminals, rows = [], [], []
        for cell in cells.values():
            for word in cell:
                if word.field != "mppt" or not re.fullmatch(r"MPPT[0-9]+", word.value):
                    continue
                owners[bisect_right(rules, (word.bbox[1]+word.bbox[3])/2)].append(word)
                mppts.append(dict(inverter_id=group, group_id=group, mppt=word.value,
                                  source_ref=_ref(word, source, page)))

        for row, words in sorted(cells.items()):
            by_field = {word.field: word for word in words}
            t, s, c = (by_field.get(key) for key in ("terminal", "string", "count"))
            if not (t or s or c):
                continue
            row_ref = {**(source or {}), "page": page, "coordinate_frame": "pdf_display_pt",
                       "bbox": [grid.cols[0], grid.rows[row], grid.cols[-1], grid.rows[row+1]]}
            slot = bisect_right(rules, (grid.rows[row]+grid.rows[row+1])/2)
            if (len(by_field) != len(words) or not t or not re.fullmatch(r"PV[0-9]+", t.value)
                    or not 0 < slot < len(rules) or len(owners[slot]) != 1):
                issues.append(dict(description="Outlined row lacks a unique terminal or MPPT cell.",
                                   reason="stroked_access_row_incomplete", source_ref=row_ref))
                continue
            mppt, = owners[slot]
            terminal_ref = _ref(t, source, page)
            usage = dict(inverter_id=group, group_id=group, mppt=mppt.value, terminal=t.value,
                         source_ref=terminal_ref, usage_status="unknown")
            terminals.append(usage)
            if not s and not c:
                usage.update(usage_status="unused", usage_marker="", usage_source_ref=row_ref)
                continue
            serial = serials[id(s)] if s else None
            if not s or not serial or (c and (not c.value.isdecimal() or int(c.value) <= 0)):
                issues.append(dict(description="Occupied outlined cell could not be read.",
                                   reason="stroked_access_value_unresolved", source_ref=row_ref))
                continue
            usage["usage_status"] = "used"
            rows.append(dict(string_id=serial[1], group_id=group, inverter_id=group, mppt=mppt.value,
                             terminal=t.value, count=int(c.value) if c else None, source_ref=_ref(s, source, page),
                             mppt_source_ref=_ref(mppt, source, page), terminal_source_ref=terminal_ref,
                             **({"count_source_ref": _ref(c, source, page)} if c else {}),
                             access_block_ref=row_ref))
        parsed.append(dict(page=page, source_ref={**(source or {}), "page": page,
                                                  "coordinate_frame": "pdf_display_pt", "bbox": list(grid.bbox)},
                           bounds=list(grid.bbox),
                           inverters=[dict(group_id=group, inverter_id=group,
                                           source_ref=inverter_refs[0], source_refs=inverter_refs)],
                           mppt_inventory=mppts, terminal_inventory=terminals, rows=rows, unresolved=issues))
    return parsed


def combine_stroked_tables(tables: list[dict[str, Any]], page: int,
                           source: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not tables:
        return None
    bounds = [min(t["bounds"][0] for t in tables), min(t["bounds"][1] for t in tables),
              max(t["bounds"][2] for t in tables), max(t["bounds"][3] for t in tables)]
    return {
        "page": page, "source_ref": {**(source or {}), "page": page,
                                       "coordinate_frame": "pdf_display_pt", "bbox": bounds},
        **{key: [row for table in tables for row in table[key]]
           for key in ("inverters", "mppt_inventory", "terminal_inventory", "rows", "unresolved")},
        "bounds": bounds,
    }
