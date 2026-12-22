"""Read filled, one-path-per-character PDF access cells in display coordinates."""

from typing import Any
from functools import lru_cache
from string import ascii_uppercase, digits

import numpy as np

from pv_topology.extract.glyph.recognition import _normalize, _read, _templates
from pv_topology.extract.glyph.runs import glyph_mask


_HEADER_CHARS = "逆变器编号接入表格端子组串块数备用空闲未直流配置/"


@lru_cache(maxsize=1024)
def _character(bits):
    ink = np.unpackbits(np.frombuffer(bits.to_bytes(160, "big"), np.uint8)).reshape(40, 32)
    templates = _templates(_HEADER_CHARS, ("china-s",))[0]
    scores = np.mean((templates - _normalize(ink)) ** 2, axis=(1, 2))
    best = scores.argmin()
    if scores[best] < .075:
        return _HEADER_CHARS[best]
    digit = _read(bits, digits)
    return digit if digit != "?" else _read(bits, ascii_uppercase)


def _runs(paths):
    run: list[Any] = []
    for path in paths:
        a, b, c, d = path["bbox_pt"]
        height = d - b
        if run:
            _, y, _, bottom = run[0]["bbox_pt"]
            gap = a - run[-1]["bbox_pt"][2]
            size = max(height, bottom - y)
            if (path["fill"] != run[-1]["fill"] or not -.1 * size <= gap <= 1.2 * size
                    or abs(b + d - y - bottom) > .55 * size):
                yield run
                run = []
        if (path["type"] == "f" and len(path["items"]) >= 3 and height > 0 and c > a
                and (c - a <= height * 1.5 or len(path["items"]) == 4)):
            run.append(path)
        elif run:
            yield run
            run = []
    if run:
        yield run


def outline_access_words(paths):
    """Require a divided table and actual stacked headings before exposing numeric words."""
    if sum(1 for p in paths if p["type"] == "f" and len(p["items"]) == 1 and p["items"][0][0] == "re"
           and 0 < p["bbox_pt"][2] - p["bbox_pt"][0] < 1 < p["bbox_pt"][3] - p["bbox_pt"][1]) < 2:
        return []
    words = []
    for run in _runs(paths):
        chars = []
        for path in run:
            mask = glyph_mask(path, allow_curves=True, scale=4)
            a, b, c, d = path["bbox_pt"]
            bits = int.from_bytes(mask.tobytes(), "big") if mask else None
            if c - a > 1.5 * (d - b):
                chars.append(_read(bits, "-"))
            else:
                chars.append(_character(bits) if bits else "?")
        x, y, u, v = zip(*(p["bbox_pt"] for p in run))
        words.append(dict(text="".join(chars), bbox_pt=[min(x), min(y), max(u), max(v)],
                          seqnos=[p["seqno"] for p in run]))
    if {"逆变器编号", "MPPT编号", "组串编号"} <= {w["text"] for w in words}:
        return words
    return []
