"""Read vector labels from measured ink, without site codes or access-table answers."""

from functools import lru_cache
import re
from string import ascii_uppercase, digits

import cv2
import numpy as np

from .runs import fragmented_dash_candidates, fragmented_runs, record_fragments

PLAN_LABEL = re.compile(r"([A-Z]{2}[0-9]{2}-[0-9]{2})-(?:MTTP|MPPT)([0-9])-([0-9]{2})")


def _normalize(ink):
    x, y, width, height = cv2.boundingRect(ink)
    patch = cv2.resize(ink[y:y + height, x:x + width].astype("float32"), (22, 32), interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(patch, (5, 5), 1.25)


@lru_cache(maxsize=1)
def _templates():
    import pymupdf

    samples = []
    with pymupdf.open() as doc:
        for font in ("tiro", "cour", "helv", "china-s"):
            page = doc.new_page(width=120 * 36, height=130)
            for i, char in enumerate(digits + ascii_uppercase):
                page.insert_text((120 * i + 5, 95), char, fontsize=90, fontname=font)
            pix = page.get_pixmap(colorspace=pymupdf.csGRAY)
            ink = (np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width) < 140).astype("uint8")
            samples.append([_normalize(part) for part in np.hsplit(ink, 36)])
    return np.array(samples)


@lru_cache(maxsize=2048)
def _read(bits, alphabet):
    if not bits:
        return "?"
    ink = np.unpackbits(np.frombuffer(bits.to_bytes(160, "big"), np.uint8)).reshape(40, 32)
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


def read_code(masks):
    if len(masks) != 16:
        return None
    token = "".join(_read(bits, "-" if i in (4, 7, 13) else ascii_uppercase if i in (0, 1, 8, 9, 10, 11)
                          else digits) for i, bits in enumerate(masks))
    return token if PLAN_LABEL.fullmatch(token) else None


def atlas_readings(regions, atlas):
    masks = {entry["id"]: entry["bits"] for entry in atlas}
    readings = {}
    for region in regions:
        if region.get("calibration", {}).get("label", {}).get("style") != "fragmented_three_dashes":
            continue
        for label in region["labels"]:
            ids = label["glyphs"]
            token = read_code([masks.get(key) for key in ids])
            if token:
                for key, char in zip(ids, token):
                    readings.setdefault(key, set()).add(char)
    return {key: next(iter(chars)) for key, chars in readings.items() if len(chars) == 1}


def original_labels(page):
    """Re-measure every occurrence, without consulting the selected crop or the forward atlas."""
    from pv_topology.extract.calibration import _fragmented_label_config

    paths, bounds = page["paths"], page["display_bbox_pt"]
    anchors = fragmented_dash_candidates(paths, bounds, page["page"])
    seen = set()
    for bars in anchors:
        config = _fragmented_label_config([bars])
        for slots, anchor in fragmented_runs(paths, config, bounds, {tuple(bars["fill"])}):
            if anchor in seen or not all(slots):
                continue
            masks = []
            for parts in slots:
                samples = []
                record_fragments(parts, page["page"], samples, 0)
                masks.append(samples[0]["bits"] if samples else None)
            token = read_code(masks)
            if token:
                seen.add(anchor)
                code, mppt, count = PLAN_LABEL.fullmatch(token).groups()
                parts = [p for slot in slots for p in slot]
                x, y, u, v = zip(*(part["bbox_pt"] for part in parts))
                yield dict(code=code, mppt="MPPT" + mppt, count=int(count), text=token,
                           bbox=[min(x), min(y), max(u), max(v)], seqnos=[p["seqno"] for p in parts])
