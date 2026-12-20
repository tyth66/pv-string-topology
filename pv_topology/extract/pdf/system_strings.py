"""Read a system diagram's first string separately from its S1 S2 … S(n-1) Sn module labels."""

import re

import pymupdf

from .vector_titles import _read


def first_string(page, chars, heading):
    x, y, right, _ = heading
    width = right - x
    # The string ID sits lower than the row of four module indices, on the cable baseline.
    marks = sorted((a, b) for ch, a, b in chars if ch == "S"
                   and x - 2.5 * width < a < x - .7 * width and y < b < y + width)
    if not marks:
        return
    top = min(b for _, b in marks)
    row = [a for a, b in marks if abs(b - top) < 1]
    if len(row) != 4:
        return
    pitch = row[3] - row[2]
    side = [(a, b) for a, b in marks if .7 * pitch < row[0] - a < pitch and .25 * pitch < b - top < .55 * pitch]
    if len(side) != 1:
        return
    left, base = side[0]

    def token(start, baseline):
        return "".join(c for c, a, b in chars if start <= a < start + .74 * pitch and abs(b - baseline) < 1)

    # Require an exact final index in the native layer and a consecutive pair on the rendered drawing.
    last = token(row[3], top)
    if not re.fullmatch(r"S[1-9][0-9]", last) or token(row[1], top) != "S2":
        return
    count = int(last[1:])
    end = pymupdf.Rect(row[2] - .12*pitch, top - .51*pitch, row[3] + .84*pitch, top + .05*pitch)
    if _read(page, end).strip("|") != f"S{count-1}{last}":
        return
    start = pymupdf.Rect(row[0] - .12*pitch, end.y0, row[1] + .7*pitch, end.y1)
    if _read(page, start).strip("|") != "S1S2":
        return
    label = pymupdf.Rect(left - .12*pitch, base - .51*pitch, left + .77*pitch, base + .13*pitch)
    code = _read(page, label).strip("|")
    native = token(left, base)
    if not re.fullmatch(r"S[0-9]{2}", code) or (re.fullmatch(r"S[0-9]{2}", native) and code != native):
        return
    return dict(code=code, module_count=count, bbox=list(label | end | pymupdf.Rect(heading)))
