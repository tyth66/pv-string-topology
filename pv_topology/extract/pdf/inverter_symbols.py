"""Identify hatched inverter symbols and their adjacent outlined equipment ratings."""

from typing import Any
from itertools import pairwise
import re

from pv_topology.extract.glyph.recognition import read_outline_char
from pv_topology.extract.glyph.runs import _fragment_slots, fragment_mask

_RATING = re.compile(r"([0-9]+#NB[0-9]+(?:\([0-9]+\))?)\(([1-9][0-9]*)[kK]W?\)")


def _hatched_square(hatch, frame):
    if (frame["type"] != "s" or hatch["type"] != "s" or len(frame["items"]) not in (1, 2)
            or frame["items"][0][0] not in ("qu", "re") or len(hatch["items"]) < 3
            or frame["stroke"] != hatch["stroke"] or frame["width_pt"] != hatch["width_pt"]):
        return False
    x, y, u, v = frame["bbox_pt"]
    side = u - x
    if not 0 < .9 * side <= v - y <= 1.1 * side:
        return False
    corners = {(a, b) for a in (x, u) for b in (y, v)}
    if frame["items"][0][0] == "qu" and {tuple(p) for p in frame["items"][0][1:]} != corners:
        return False
    if len(frame["items"]) == 2:
        # Some exporters repeat the closing edge. Never discard a wire extending from it.
        edge = frame["items"][1]
        if edge[0] != "l" or not {tuple(p) for p in edge[1:]} <= corners:
            return False
        if edge[1][0] != edge[2][0] and edge[1][1] != edge[2][1]:
            return False
    slopes = set()
    offsets = set()
    for item in hatch["items"]:
        if item[0] != "l":
            return False
        _, (a, b), (c, d) = item
        for px, py in ((a, b), (c, d)):
            gap = min(px - x, u - px, py - y, v - py)
            if abs(gap) > .02 * side:
                return False
        if not 0 < .85 * abs(a - c) <= abs(b - d) <= 1.15 * abs(a - c):
            return False
        positive = (a - c) * (b - d) > 0
        slopes.add(positive)
        offsets.add(round((a - b if positive else a + b) / side, 1))
    return len(slopes) == 1 and len(offsets) >= 3


def _upright(part):
    a, b, c, d = part["bbox_pt"]
    return dict(part, bbox_pt=[-d, a, -b, c],
                items=[[op, *[[-y, x] for x, y in points]] for op, *points in part["items"]])


def _caption(paths, start, bounds):
    x, y, u, v = bounds
    side = u - x
    parts: list[Any] = []
    for i in range(start, len(paths)):
        p = paths[i]
        if (p["type"] == "s" and parts and len(p["items"]) == 1 and p["items"][0][0] == "qu"
                and p["bbox_pt"] == parts[-1]["bbox_pt"]):
            continue
        if (p["type"] not in ("fs", "f") or any(item[0] not in ("l", "c") for item in p["items"])
                or (parts and p["fill"] != parts[-1]["fill"])):
            break
        a, b, c, d = p["bbox_pt"]
        if not (a < c and b < d):
            return
        if parts:
            l, t, r, h = parts[-1]["bbox_pt"]
            if max(a - r, l - c, b - h, t - d) > side:
                break
        parts.append(p)
    if len(parts) < 9:
        return
    xs, ys, us, vs = zip(*(p["bbox_pt"] for p in parts))
    left, top, right, bottom = min(xs), min(ys), max(us), max(vs)
    vertical = bottom - top > right - left
    if vertical:
        gap, shift, height = max(y - bottom, top - v), (left + right - x - u) / 2, right - left
    else:
        gap, shift, height = max(x - right, left - u), (top + bottom - y - v) / 2, bottom - top
    if not (-.65 * side <= gap <= side and abs(shift) <= .35 * side and .6 * side <= height <= 1.4 * side):
        return
    if vertical:
        parts = [_upright(p) for p in parts]
    slots = _fragment_slots(sorted(parts, key=lambda p: p["bbox_pt"][0]), .001)
    if any(nxt[0] - prev[2] > .75 * height for prev, nxt in pairwise(slots)):
        return
    chars = []
    for *_, fragments in slots:
        mask, _ = fragment_mask(fragments, allow_curves=True)
        if not mask:
            return
        chars.append(read_outline_char(int.from_bytes(mask.tobytes(), "big"), equipment=True))
    match = _RATING.fullmatch("".join(chars))
    if match:
        return dict(inverter_id=match[1], rating_kw=int(match[2]), caption=match[0],
                    caption_ref=dict(bbox=[left, top, right, bottom], seqnos=[p["seqno"] for p in parts]))


def inverter_symbols(paths):
    for i, (hatch, frame) in enumerate(pairwise(paths)):
        if not _hatched_square(hatch, frame):
            continue
        if caption := _caption(paths, i + 2, frame["bbox_pt"]):
            yield dict(**caption, symbol_ref=dict(bbox=frame["bbox_pt"], seqnos=[hatch["seqno"], frame["seqno"]]))
