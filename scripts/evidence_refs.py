"""Shared source-reference helpers for evidence replay and review gates."""


def route_ref(route, source):
    if "source_ref" in route:
        return route["source_ref"]
    layout = source.get("layout")
    if "source_line_handle" in route:
        ref = {"layout": layout, "entity_handles": [route["source_line_handle"]]}
        if route.get("terminal_handles"):
            ref["terminal_handles"] = route["terminal_handles"]
        return ref
    if "source_entity_handles" in route:
        return {"layout": layout, "entity_handles": route["source_entity_handles"]}
    return None


def is_locator(ref):
    if not isinstance(ref, dict):
        return False
    return bool((ref.get("layout") and ref.get("entity_handles"))
                or (ref.get("page") and (ref.get("bbox") or ref.get("seqnos")))
                or (ref.get("coordinate_frame") == "image_px" and ref.get("bbox")))


def source_locator(ref, source):
    if ref is None:
        return None
    return {**{key: source[key] for key in ("file", "sha256") if key in source}, **ref}


def matches_ref(expected, observed, *, bbox_tolerance=1e-6):
    if not isinstance(expected, dict) or not observed:
        return False
    if observed.get("path_items") and not expected.get("path_items"):
        return False
    for key, value in expected.items():
        if key == "entity_handles" and value and set(value) <= set(observed.get(key, [])):
            continue
        if key == "bbox" and isinstance(value, list) and isinstance(observed.get(key), list):
            seen = observed[key]
            if len(value) == len(seen) == 4 and all(abs(a - b) <= bbox_tolerance for a, b in zip(value, seen)):
                continue
            return False
        if observed.get(key) != value:
            return False
    return is_locator(expected)


def matches_rounded_pdf_ref(expected, observed):
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return False
    seen, submitted = observed.get("bbox"), expected.get("bbox")
    if (expected.get("page") is None or not isinstance(seen, list) or len(seen) != 4
            or not isinstance(submitted, list) or len(submitted) != 4):
        return False
    if any(submitted == [round(coordinate, digits) for coordinate in seen] for digits in (2, 3)):
        return matches_ref(expected, {**observed, "bbox": submitted})
    return False


def evidence_record(ref, *, kind, source_sha256, relation=None):
    """One normalized evidence record: what was shown, from which original, for which relation."""
    record = {"kind": kind, "source_sha256": source_sha256, "source_ref": ref}
    if relation:
        record["relation"] = relation
    return record
