"""Read local string labels on horizontal branches of a scanned MPPT diagram."""

from collections import defaultdict
import re
import shutil
import subprocess

import cv2
import numpy as np
import pymupdf


def _branches(image):
    ink = (image < 180).astype(np.uint8)
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((1, 5), np.uint8))
    horizontal = cv2.morphologyEx(horizontal, cv2.MORPH_OPEN, np.ones((1, 72), np.uint8))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((5, 1), np.uint8))
    vertical = cv2.morphologyEx(vertical, cv2.MORPH_OPEN, np.ones((120, 1), np.uint8))
    rules = cv2.connectedComponentsWithStats(horizontal)[2][1:].tolist()
    for x, y, _, height, _ in cv2.connectedComponentsWithStats(vertical)[2][1:].tolist():
        # The horizontal cable annotation terminates at the top of the vertical leader.
        caps = [w for l, t, w, _, _ in rules if abs(t-y) < 6 and abs(l+w-x) < 7]
        if len(caps) != 1:
            continue
        width, = caps
        if x < 2*width or x+1.5*width > image.shape[1] or y < 14 or y+height+14 > image.shape[0]:
            continue
        rows = sorted(t for l, t, w, _, _ in rules
                      if y+7 < t < y+height-2 and l < x-20 and l+w > x+12 and w < 2*width)
        if len(rows) >= 2 and all(b-a > 24 for a, b in zip(rows, rows[1:])):
            yield x, y, width, rows


def _ocr(image, boxes, alphabet):
    # One OCR pass per column. Retain missing rows at their physical positions.
    crops = []
    for x, y, r, b in boxes:
        patch = cv2.resize(image[y:b, x:r], (220, 58))
        crops.append(cv2.copyMakeBorder(patch, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255))
    data = cv2.imencode(".png", np.vstack(crops))[1].tobytes()
    tsv = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "--dpi", "70", "--psm", "6", "-c", "tessedit_char_whitelist="+alphabet, "tsv"],
        input=data, timeout=30,
    )
    words = [""] * len(boxes)
    for line in tsv.decode().splitlines()[1:]:
        fields = line.split("\t")
        if fields[-1]:
            words[(int(fields[7]) + int(fields[9])//2)//98] += fields[-1]
    return words


def _glyphs(image, box):
    x, y, r, b = box
    patch = image[y:b, x:r]
    ink = patch < 155
    columns = ink.sum(axis=0) > 1
    spans = np.flatnonzero(np.diff(np.r_[0, columns, 0])).reshape(-1, 2)
    for left, right in spans:
        ys = np.where(ink[:, left:right])[0]
        if max(ys)-min(ys) > 12 and 4 <= right-left <= 14:
            yield cv2.resize(patch[min(ys):max(ys)+1, left:right], (12, 20))


def _match(samples, glyph):
    errors = sorted((min(cv2.norm(glyph, a, cv2.NORM_L1) for a in examples) / (255*glyph.size), ch)
                    for ch, examples in samples.items())
    if len(errors) < 2 or errors[0][0] > .24 or errors[1][0]-errors[0][0] < .01:
        return "?"
    return errors[0][1]


def diagram_blocks(page):
    if not shutil.which("tesseract") or page.rect.get_area() > 10_000_000:
        return
    pix = page.get_pixmap(colorspace=pymupdf.csGRAY, matrix=pymupdf.Matrix(2, 2))
    image: np.ndarray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    blocks = sorted(_branches(image))
    if not blocks:
        return
    titles = [(x+round(w*.89), y-14, x+round(w*1.48), y+21) for x, y, w, _ in blocks]
    boxes = [(x-round(w*1.99), t-14, x-round(w*1.62), t+14) for x, _, w, rows in blocks for t in rows]
    headings = _ocr(image, titles, "INV0123456789")
    labels = _ocr(image, boxes, "S0123456789")
    codes = [list(_glyphs(image, box))[:3] for box in boxes]
    names = [list(_glyphs(image, box)) for box in titles]
    # Only complete OCR words teach the same sheet's lettering. No expected numbering sequence.
    samples = defaultdict(list)
    for word, glyphs in zip(labels, codes):
        if re.fullmatch(r"S[0-9]{2}", word) and len(glyphs) == 3:
            for ch, glyph in zip(word, glyphs):
                samples[ch].append(glyph)
    for word, glyphs in zip(headings, names):
        if re.fullmatch(r"INV[0-9]{2}", word) and len(glyphs) == 5:
            for ch, glyph in zip(word[-2:], glyphs[-2:]):
                samples[ch].append(glyph)
    index = 0
    for (x, y, w, rows), heading, name in zip(blocks, headings, names):
        group = codes[index:index+len(rows)]
        index += len(rows)
        if not heading.startswith("INV") or len(name) != 5:
            continue
        code = "INV" + "".join(_match(samples, glyph) for glyph in name[-2:])
        strings = ["".join(_match(samples, glyph) for glyph in gs) for gs in group]
        if not re.fullmatch(r"INV[0-9]{2}", code) or not all(re.fullmatch(r"S[0-9]{2}", s) for s in strings):
            continue
        if len(set(strings)) != len(rows):
            continue
        left, right = (x-2*w)/2, (x+1.5*w)/2
        yield dict(code=code, bbox=[left, (y-14)/2, right, (rows[-1]+14)/2],
                   rows=[dict(code=s, bbox=[left, (t-14)/2, right, (t+14)/2]) for s, t in zip(strings, rows)])
