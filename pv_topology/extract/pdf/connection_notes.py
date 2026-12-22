"""Read single-line CAD stroke lettering in INV…的S…串接入MPPT… notes."""

from typing import Any
from collections import defaultdict
from decimal import Decimal
import re


# Stroke count and normalized pen endpoints on a 0..9 grid for single-stroke numerals.
_DIGITS = {
    2: (("7", 0, 0, 3, 9),),
    3: (("1", 0, 2, 9, 9), ("4", 6, 9, 9, 6)),
    13: (("2", 1, 2, 9, 9),),
    14: (("3", 1, 0, 0, 7),),
    16: (("0", 4, 0, 4, 0), ("5", 8, 0, 0, 7)),
    22: (("6", 8, 1, 0, 6), ("9", 9, 3, 1, 8)),
    28: (("8", 3, 0, 3, 0),),
}
# The three intervening characters distinguish an assignment from a list of equipment.
_CONNECT = [5, 9, 8, 1, 8, 1, 2, 1, 2, 2, 1, 7, 5, 7, 5, 8]


def _digit(path):
    items = path["items"]
    x, y, u, v = path["bbox_pt"]
    if len(items) not in _DIGITS or u <= x or v <= y or any(item[0] != "l" for item in items):
        return "?"
    endpoints = [round(9 * (value - lo) / (hi - lo)) for point in (items[0][1], items[-1][2])
                 for value, lo, hi in zip(point, (x, y), (u, v))]
    matches = [char for char, *pattern in _DIGITS[len(items)]
               if all(abs(a - b) <= 1 for a, b in zip(endpoints, pattern))]
    return matches[0] if len(matches) == 1 else "?"


def _tokens(paths):
    lengths = [len(p["items"]) if p["type"] == "s" else 0 for p in paths]
    for i, size in enumerate(lengths):
        if size == 19:
            prefix, first, end = "S", i + 1, i + 3
        elif size == 1 and lengths[i:i+3] == [1, 3, 2] and lengths[i+5:i+11] == [3, 14, 1, 6, 13, 3]:
            prefix, first, end = "INV", i + 3, i + 5
        elif size == 4 and lengths[i:i+5] == [4, 10, 10, 1, 1] and lengths[i-16:i] == _CONNECT:
            prefix, first, end = "MPPT", i + 5, i + 6
        else:
            continue
        if end > len(paths):
            continue
        x, y, _, bottom = paths[i]["bbox_pt"]
        height = bottom - y
        if height <= 0:
            continue
        if prefix == "MPPT" and end < len(paths):
            a, b, _, d = paths[end]["bbox_pt"]
            if (0 < a - paths[end-1]["bbox_pt"][2] < height / 2
                    and max(abs(b-y), abs(d-bottom)) < height * .05):
                end += 1
        if any(max(abs(p["bbox_pt"][1]-y), abs(p["bbox_pt"][3]-bottom)) > height * .05
               for j, p in enumerate(paths[i:end], i) if prefix != "MPPT" or j != i+4):
            continue
        value = prefix + "".join(_digit(p) for p in paths[first:end])
        yield prefix, value, [x, y, paths[end-1]["bbox_pt"][2], bottom]


def connection_notes(paths, inverters):
    groups = defaultdict(list)
    current: Any = None
    pending: list[Any] = []
    for kind, code, box in _tokens(paths):
        if kind == "INV":
            current = code if code in inverters else None
            heading = box
            baseline = box[1]
            pending = []
        elif current and kind == "S":
            pending.append((code, box))
        elif current and kind == "MPPT" and pending:
            x, y, u, v = box
            h = v - y
            if ("?" not in code and -.1*h <= y - baseline <= 3*h
                    and 0 < x - pending[-1][1][2] < 4*h
                    and all("?" not in sid and left < x and abs(top-y) < .1*h for sid, (left, top, _, _) in pending)):
                baseline = y
                groups[current].append(dict(code=code, strings=[s for s, _ in pending],
                                            bbox=[pending[0][1][0], y, u, v], heading=heading))
            pending = []
    return groups


def capacity_rows(words):
    """Read aligned Wp, quantity, DC kW, AC kW and ratio columns from inverter schedules."""
    headers = [w["bbox_pt"] for w in words if "Wp" in w["text"]]
    rows = []
    for x, y, _, bottom in headers:
        tolerance = (bottom - y) / 3
        power = sorted(w["bbox_pt"][0] for w in words if "kW" in w["text"]
                       and abs(w["bbox_pt"][1] - y) < tolerance and w["bbox_pt"][0] > x)
        if len(power) != 2:
            continue
        for word in words:
            code = word["text"]
            left, top, _, base = word["bbox_pt"]
            if not (left < x and top > bottom and re.fullmatch(r"INV[0-9]{2,}", code)):
                continue
            cells = sorted((w["bbox_pt"][0], w["text"], w["bbox_pt"]) for w in words
                           if w["bbox_pt"][0] >= x - tolerance and abs(w["bbox_pt"][1] - top) < tolerance)
            if len(cells) < 5 or any(abs(cells[i][0] - pos) > tolerance
                                     for i, pos in ((0, x), (2, power[0]), (3, power[1]))):
                continue
            wp, quantity, dc, ac, ratio = [c[1] for c in cells[:5]]
            if not (all(re.fullmatch(r"[1-9][0-9]*", s) for s in (wp, quantity))
                    and all(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", s) for s in (dc, ac, ratio))):
                continue
            # A merged inverter cell may line up with just one sub-row. Its ratio covers the whole group.
            if (int(wp) * int(quantity) == Decimal(dc) * 1000 and Decimal(ac) > 0
                    and abs(Decimal(dc) / Decimal(ac) - Decimal(ratio)) <= Decimal("0.0005")):
                rows.append(dict(code=code, module_count=int(quantity), bbox=[left, top, cells[4][2][2], base]))
    return sorted(rows, key=lambda r: r["bbox"][1]) if len(rows) > 1 else []
