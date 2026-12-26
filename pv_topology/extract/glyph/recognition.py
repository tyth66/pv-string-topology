"""Read vector labels from measured ink, without site codes or access-table answers."""
from typing import Any

from functools import lru_cache
import re
from string import ascii_uppercase, digits

import cv2
import numpy as np

from .runs import (counted_runs, fragment_mask, fragmented_dash_candidates, fragmented_runs,
                   glyph_mask, short_dash_config, short_dash_run)

COUNTED_LABEL = re.compile(r"([0-9]+#[A-Z]{2}[0-9]+(?:\([0-9]+\))?-[0-9]+)\(([0-9]+)块\)")
SHORT_LABEL = re.compile(r"[A-Z][0-9]{2}-[0-9]{1,2}")
PLAN_LABEL = re.compile(r"([A-Z]{2}[0-9]{2}-[0-9]{2})-(?:MTTP|MPPT)([0-9])-([0-9]{2})")


def _normalize(ink):
    x, y, width, height = cv2.boundingRect(ink)
    patch = cv2.resize(ink[y:y + height, x:x + width].astype("float32"), (22, 32), interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(patch, (5, 5), 1.25)


@lru_cache(maxsize=6)
def _templates(chars=digits + ascii_uppercase, fonts=("tiro", "cour", "helv", "china-s")):
    import pymupdf

    samples = []
    with pymupdf.open() as doc:
        for font in fonts:
            page = doc.new_page(width=120 * len(chars), height=130)
            for i, char in enumerate(chars):
                page.insert_text((120 * i + 5, 95), char, fontsize=90, fontname=font)
            pix = page.get_pixmap(colorspace=pymupdf.csGRAY)
            ink = (np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width) < 140).astype("uint8")
            samples.append([_normalize(part) for part in np.hsplit(ink, len(chars))])
    return np.array(samples)


@lru_cache(maxsize=2048)
def _read(bits, alphabet):
    if not bits:
        return "?"
    ink = np.unpackbits(np.frombuffer(bits.to_bytes(160, "big"), np.uint8)).reshape(40, 32)
    if alphabet == "*":
        score = np.mean((_templates("*", ("tiro",))[0, 0] - _normalize(ink)) ** 2)
        return "*" if score < .04 else "?"
    if alphabet == "-":
        _, _, width, height = cv2.boundingRect(ink)
        return "-" if ink.sum() >= .9 * width * height else "?"
    templates = _templates()[:, :10] if alphabet == digits else _templates()[:, 10:]
    scores = np.mean((templates - _normalize(ink)) ** 2, axis=(2, 3)).min(axis=0)
    # Two enclosed counters distinguish a degraded B from H in narrow serif lettering.
    if alphabet == ascii_uppercase:
        contours, hierarchy = cv2.findContours(ink, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        holes = sum(h[3] >= 0 and cv2.contourArea(c) >= 20 for c, h in zip(contours, hierarchy[0]))
        b_score = scores[alphabet.index("B")]
        if holes == 2 and b_score <= .085 and b_score <= scores.min() + .012:
            return "B"
    best, other = scores.argsort()[:2]
    if scores[best] > .06 or scores[other] - scores[best] < .01:
        return "?"
    return alphabet[best]


@lru_cache(maxsize=2048)
def read_outline_char(bits, *, equipment=False):
    if not bits:
        return "?"
    ink = np.unpackbits(np.frombuffer(bits.to_bytes(160, "big"), np.uint8)).reshape(40, 32)
    target = _normalize(ink)
    chars = digits + ascii_uppercase + "#()"
    if equipment:
        chars += "k"
    scores = np.mean((_templates(chars) - target) ** 2, axis=(2, 3)).min(axis=0)
    scores = np.append(scores, np.mean((_templates("块", ("china-s",))[0, 0] - target) ** 2))
    chars += "块"
    best, other, third = scores.argsort()[:3]
    if scores[best] > .09:
        return "?"
    if scores[other] - scores[best] < .008:
        # A round glyph can stand for zero only where the complete syntax requires digits.
        if {chars[best], chars[other]} == {"0", "O"} and scores[third] - scores[best] >= .008:
            return "0"
        return "?"
    return chars[best]


def counted_labels(paths):
    """Read printed string IDs with a separate module count, including adjacent labels."""
    for slots in counted_runs(paths):
        chars = []
        for a, b, c, d, parts in slots:
            mask, _ = fragment_mask(parts, allow_curves=True)
            bits = int.from_bytes(mask.tobytes(), "big") if mask else None
            chars.append(_read(bits, "-") if c - a >= 3 * (d - b) else read_outline_char(bits))
        text = "".join(chars)
        matches = list(COUNTED_LABEL.finditer(text))
        if sum(len(m[0]) for m in matches) != len(text):
            continue
        for match in matches:
            run = slots[match.start():match.end()]
            x, y, u, v, groups = zip(*run)
            yield dict(code=match[1], count=int(match[2]), text=match[0],
                       bbox=[min(x), min(y), max(u), max(v)],
                       seqnos=sorted(p["seqno"] for group in groups for p in group))


def read_code(masks):
    if len(masks) != 16:
        return None
    token = "".join(_read(bits, "-" if i in (4, 7, 13) else ascii_uppercase if i in (0, 1, 8, 9, 10, 11)
                          else digits) for i, bits in enumerate(masks))
    return token if PLAN_LABEL.fullmatch(token) else None


def _read_short(masks):
    # A numeric prefix must not be forced into a visually similar letter.
    if len(masks) not in (5, 6) or _read(masks[0], digits) != "?":
        return None
    token = _read(masks[0], ascii_uppercase) + "".join(
        _read(bits, "-" if i == 3 else digits) for i, bits in enumerate(masks[1:], 1))
    return token if SHORT_LABEL.fullmatch(token) else None


@lru_cache(maxsize=1)
def _scan_templates():
    # Engineering lettering often uses a single stroke instead of filled font outlines.
    strokes = []
    for char in digits + ascii_uppercase:
        ink: Any = np.zeros((120, 120), np.uint8)
        cv2.putText(ink, char, (8, 90), cv2.FONT_HERSHEY_SIMPLEX, 3, 1, 4)
        strokes.append(_normalize(ink))
    return np.concatenate((_templates(), [strokes]))


@lru_cache(maxsize=2048)
def read_scan_char(bits):
    if not bits:
        return "?"
    ink = np.unpackbits(np.frombuffer(bits.to_bytes(160, "big"), np.uint8)).reshape(40, 32)
    scores = np.mean((_scan_templates() - _normalize(ink)) ** 2, axis=(2, 3)).min(axis=0)
    alphabet = digits + ascii_uppercase
    best, other, third = scores.argsort()[:3]
    if scores[best] > .105:
        return "?"
    if scores[other] - scores[best] < .012:
        if {alphabet[best], alphabet[other]} == {"0", "O"} and scores[third] - scores[best] >= .012:
            return "0"
        return "?"
    return alphabet[best]


def atlas_readings(regions, atlas):
    masks = {entry["id"]: entry["bits"] for entry in atlas}
    readings: dict[Any, Any] = {}
    for region in regions:
        config = region["calibration"]["label"]
        if region["calibration"].get("raster_evidence"):
            tokens = region["labels"] + [r for port in region["raster_wiring"]["ports"] for r in port["readings"]]
            for key in {key for token in tokens for key in token["glyphs"]}:
                char = read_scan_char(masks.get(key))
                if char != "?":
                    readings.setdefault(key, set()).add(char)
            continue
        if config.get("style") == "fragmented_three_dashes":
            read = read_code
        elif short_dash_config(config):
            read = _read_short
        else:
            continue
        for label in region["labels"]:
            if "glyphs" not in label:
                continue
            ids = label["glyphs"]
            token = read([masks.get(key) for key in ids])
            if token:
                for key, char in zip(ids, token):
                    readings.setdefault(key, set()).add(char)
    return {key: next(iter(chars)) for key, chars in readings.items() if len(chars) == 1}


def boxed_groups(paths):
    """Read a short group mark enclosed by a same-colour rectangular border."""
    for i, frame in enumerate(paths):
        if i < 3 or frame["type"] != "fs" or len(frame["items"]) != 24:
            continue
        x, y, u, v = frame["bbox_pt"]
        corners = {(a, b) for a in (x, u) for b in (y, v)}
        if not corners <= {tuple(item[1]) for item in frame["items"] if item[0] == "l"}:
            continue
        run = paths[i-3:i]
        previous = x
        chars = []
        for glyph, alphabet in zip(run, (ascii_uppercase, digits, digits)):
            a, b, c, d = glyph["bbox_pt"]
            if (glyph["type"] != "f" or glyph["fill"] != frame["fill"] or not previous <= a < c <= u
                    or not y <= b < d <= v or d - b < .5 * (v - y)):
                break
            mask = glyph_mask(glyph, allow_curves=True)
            if not mask:
                break
            bits = int.from_bytes(mask.tobytes(), "big")
            if alphabet == ascii_uppercase and _read(bits, digits) != "?":
                break
            char = _read(bits, alphabet)
            chars.append(_read(bits, "*") if alphabet == digits and char == "?" else char)
            previous = c
        else:
            code = "".join(chars)
            if re.fullmatch(r"[A-Z](?:[0-9]{2}|[*]{2})", code):
                yield dict(code=code, bbox=frame["bbox_pt"], fill=frame["fill"], frame_index=i)


def _known_labels(page):
    """Re-measure every occurrence, without consulting the selected crop or the forward atlas."""
    from pv_topology.extract.calibration import _fragmented_label_config

    paths, bounds = page["paths"], page["display_bbox_pt"]
    yield from counted_labels(paths)
    for i in range(len(paths)):
        run = short_dash_run(paths, i)
        if not run:
            continue
        masks = [glyph_mask(part, allow_curves=True) for part in run]
        token = _read_short([int.from_bytes(mask.tobytes(), "big") if mask else None for mask in masks])
        if token:
            x, y, u, v = zip(*(p["bbox_pt"] for p in run))
            yield dict(code=token, text=token, count=None, bbox=[min(x), min(y), max(u), max(v)],
                       seqnos=[p["seqno"] for p in run])

    anchors = fragmented_dash_candidates(paths, bounds, page["page"])
    seen = set()
    for bars in anchors:
        config = _fragmented_label_config([bars])
        for slots, anchor in fragmented_runs(paths, config, bounds, {tuple(bars["fill"])}):
            if anchor in seen or not all(slots):
                continue
            masks = []
            for parts in slots:
                mask, _ = fragment_mask(parts)
                masks.append(int.from_bytes(mask.tobytes(), "big") if mask else None)
            token = read_code(masks)
            if token:
                seen.add(anchor)
                label_match = PLAN_LABEL.fullmatch(token)
                if label_match is None:
                    continue
                code, mppt, count = label_match.groups()
                parts = [p for slot in slots for p in slot]
                x, y, u, v = zip(*(part["bbox_pt"] for part in parts))
                yield dict(code=code, mppt="MPPT" + mppt, count=int(count), text=token,
                           bbox=[min(x), min(y), max(u), max(v)], seqnos=[p["seqno"] for p in parts])


def original_labels(page):
    from pv_topology.extract.pdf.rotated_stroked_labels import discover_rotated_stroked_labels, oblique_array

    found = False
    for label in _known_labels(page):
        found = True
        yield label
    if found or not oblique_array(page["paths"]):
        return
    for item in discover_rotated_stroked_labels(
            page["paths"], page["display_bbox_pt"], {"page": page["page"]}, require_routes=True):
        yield dict(code=item["parsed_id"], text=item["label_text"], count=None, rotated=True,
                   bbox=item["source_ref"]["bbox"], seqnos=item["source_ref"]["seqnos"])
