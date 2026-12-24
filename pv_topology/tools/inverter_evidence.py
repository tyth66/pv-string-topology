"""Bind model words to an accepted inverter label in the original PDF access table."""

from collections import defaultdict
from hashlib import sha256
from unicodedata import normalize

import pymupdf


def _read_page(data, number):
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if not 1 <= number <= len(doc):
            raise ValueError("Unknown source page")
        page = doc[number - 1]
        rotation = page.rotation_matrix
        words = [(text, pymupdf.Rect(x, y, u, v) * rotation)
                 for x, y, u, v, text, *_ in page.get_text("words")]
        rules = [path["rect"] * rotation for path in page.get_drawings()]
        return words, rules


def _model_cell(words, rules, code, codes):
    """Intersect the model column and code row. Prefer printed rules over whitespace."""
    headers = [r for text, r in words if normalize("NFKC", text).lower().strip(" :") in
               {"型号", "逆变器型号", "设备型号", "产品型号", "model", "invertermodel", "invertertype"}]
    cy = (code.y0 + code.y1) / 2
    header = max((r for r in headers if r.y1 < cy), key=lambda r: r.y1, default=None)
    if header is None or sum(r.y0 < header.y1 and header.y0 < r.y1 for r in headers) != 1:
        raise ValueError("Missing or ambiguous model column header")
    x = (header.x0 + header.x1) / 2
    h = header.height
    vertical = [(r.x0 + r.x1) / 2 for r in rules if r.width < h / 4 and r.y0 <= cy <= r.y1]
    horizontal = [(r.y0 + r.y1) / 2 for r in rules if r.height < h / 4 and r.x0 <= x <= r.x1]
    neighbors = [r for _, r in words if r.y0 < header.y1 and r.y1 > header.y0]
    left = max([header.x0 - 4*h] + [v for v in vertical if v < header.x0]
               + [(r.x1 + header.x0)/2 for r in neighbors if r.x1 < header.x0])
    right = min([header.x1 + 4*h] + [v for v in vertical if v > header.x1]
                + [(r.x0 + header.x1)/2 for r in neighbors if r.x0 > header.x1])
    rows = [(r.y0 + r.y1) / 2 for text, r in words if text in codes and r.x0 < code.x1 and r.x1 > code.x0]
    top = max([header.y1] + [y for y in horizontal if y < cy] + [(y+cy)/2 for y in rows if y < cy])
    bottom = min([cy + 6*h] + [y for y in horizontal if y > cy] + [(y+cy)/2 for y in rows if y > cy]
                 + [r.y0 for r in headers if r.y0 > cy])
    return [i for i, (_, r) in enumerate(words)
            if left < (r.x0+r.x1)/2 < right and top < (r.y0+r.y1)/2 < bottom]


def _code_refs(inv, evidence, unit_id, box):
    return [key for key in inv["evidence_uids"] if evidence[key]["unit_uid"] == unit_id
            and evidence[key].get("bbox") and all(abs(a-b) <= 1e-3 for a,b in zip(evidence[key]["bbox"], box))]


def verify_models(snapshot, originals, rows):
    if not isinstance(rows, list):
        raise ValueError("Expected model rows")
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    units = {u["uid"]: u for u in snapshot.evidence["units"]}
    evidence = {e["uid"]: e for e in snapshot.evidence["evidence"]}
    blobs = {sha256(data).hexdigest(): data for data in originals.values()}
    codes = defaultdict(list)
    for inv in snapshot.topology["inverters"]:
        codes[inv["original_code"]].append(inv)
    pages, result = {}, {}
    used: set[tuple[str, int]] = set()
    for position, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != {"unit_uid", "code_word", "model_words"}:
            raise ValueError("Expected only unit_uid, code_word, model_words")
        unit_id, index, indices = row["unit_uid"], row["code_word"], row["model_words"]
        if not isinstance(unit_id, str) or unit_id not in units or units[unit_id]["kind"] != "pdf_page":
            raise ValueError("Unknown or non-PDF unit_uid")
        if (not isinstance(indices, list) or not indices or any(type(i) is not int or i < 0 for i in [index, *indices])):
            raise ValueError("Expected nonnegative word indices")
        if unit_id not in pages:
            unit = units[unit_id]
            digest = sources[unit["source_uid"]]
            if digest not in blobs:
                raise ValueError("Original PDF digest mismatch")
            pages[unit_id] = _read_page(blobs[digest], unit["page"])
        words, rules = pages[unit_id]
        if index >= len(words) or len(codes.get(words[index][0], [])) != 1:
            raise ValueError("Code word does not identify one drawing inverter")
        text, box = words[index]
        inv, = codes[text]
        if inv["uid"] in result:
            raise ValueError("Duplicate inverter row")
        refs = _code_refs(inv, evidence, unit_id, box)
        if len(refs) != 1:
            raise ValueError("No unique matching inverter evidence bbox")
        if indices != _model_cell(words, rules, box, codes) or any((unit_id, i) in used for i in indices):
            raise ValueError(f"models[{position}] code_word={index}: Expected the complete unique model cell in reading order")
        used.update((unit_id, i) for i in indices)
        result[inv["uid"]] = dict(row, model=" ".join(words[i][0] for i in indices), evidence_uid=refs[0])
    return result


def model_candidates(snapshot, originals):
    """Suggest cells only on pages cited by accepted access diagrams."""
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    files = {sha256(data).hexdigest(): data for data in originals.values()}
    refs = {r["uid"]: r for r in snapshot.evidence["evidence"]}
    anchors = defaultdict(set)
    codes = defaultdict(list)
    for inv in snapshot.topology["inverters"]:
        code = inv["original_code"]
        codes[code].append(inv)
        access = inv.get("access_diagram", {})
        if access.get("status") == "present":
            for key in access["evidence_uids"]:
                anchors[refs[key]["unit_uid"]].add(code)
    for unit in snapshot.evidence["units"]:
        uid = unit["uid"]
        if uid not in anchors or unit["kind"] != "pdf_page":
            continue
        words, rules = _read_page(files[sources[unit["source_uid"]]], unit["page"])
        for index, (code, box) in enumerate(words):
            if (code not in anchors[uid] or len(codes[code]) != 1
                    or len(_code_refs(codes[code][0], refs, uid, box)) != 1):
                continue
            try:
                cell = _model_cell(words, rules, box, codes)
            except ValueError:
                continue
            if cell:
                yield dict(code=code, text=" ".join(words[i][0] for i in cell),
                           locator=dict(unit_uid=uid, code_word=index, model_words=cell))
