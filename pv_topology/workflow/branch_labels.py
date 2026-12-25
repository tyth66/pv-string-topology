"""Read explicit device → MPPT → terminal → string annotations from the original PDF."""
from collections import defaultdict
import re
from unicodedata import normalize


def branch_index(words, objects):
    """Index full printed lines once. One annotation cannot identify two same-named subjects."""
    labels = defaultdict(list)
    for key, obj in objects.items():
        if obj["kind"] in ("inverter", "string") and obj.get("original_code"):
            labels[obj["original_code"].strip().upper()].append(key)
    routes = defaultdict(list)
    for unit, page in words.items():
        lines = defaultdict(list)
        for word in page:
            if word.get("line") is not None:
                lines[tuple(word["line"])].append(word)
        for line in lines.values():
            text = normalize("NFKC", " ".join(word["text"] for word in line)).strip().upper()
            parts = re.split(r"\s*(?:->|→)\s*", text)
            if len(parts) != 4:
                continue
            if parts[1].startswith(("DC", "PV", "端子")):
                parts.reverse()
            inv, mppt, port, code = parts
            if (not re.fullmatch(r"(?:INV|逆变器)[- ]*\d+|\d+号逆变器", inv)
                    or not re.fullmatch(r"MPPT[- ]*\d+", mppt)
                    or not re.fullmatch(r"(?:DC|PV|端子)[- ]*\d+", port)
                    or len(labels.get(code, ())) != 1 or len(labels.get(inv, ())) > 1):
                continue
            left, top, right, bottom = zip(*(word["bbox_pt"] for word in line))
            routes[labels[code][0]].append(((inv, mppt, port), dict(
                unit_id=unit, bbox=[min(left), min(top), max(right), max(bottom)])))
    return routes
