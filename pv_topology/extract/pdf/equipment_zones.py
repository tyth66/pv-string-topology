"""Infer string ownership from printed equipment captions and isolated module zones."""

from __future__ import annotations

from collections import Counter, defaultdict
import re
import statistics
import unicodedata

from shapely.geometry import box

from pv_topology.extract.glyph.strokes import spatial_groups


_EQUIPMENT_CAPTION = re.compile(
    r"^(\d+)\s*(#?)\s*([A-Z]{1,8}[0-9]{0,4})\s*[\(（]\s*([0-9]+(?:\.[0-9]+)?)\s*kW\s*[\)）]$",
    re.IGNORECASE,
)
_SERIAL_ID = re.compile(r"(.+)-([0-9]+)$")


def equipment_captions(words, bounds):
    """Return normalized equipment captions inside one calibrated page region."""
    scope = box(*bounds)
    captions = []
    for word in words:
        text = unicodedata.normalize("NFKC", str(word.get("text") or "")).strip()
        match = _EQUIPMENT_CAPTION.fullmatch(text)
        if match is None:
            continue
        number, mark, unit, rating = match.groups()
        bbox = list(word["bbox_pt"])
        if not scope.intersects(box(*bbox)):
            continue
        raw_code = f"{number}{mark}{unit}"
        captions.append({
            "code": f"{number}#{unit.upper()}",
            "printed_code": raw_code,
            "rating_kw": float(rating),
            "text": text,
            "bbox": bbox,
        })
    return captions


def _module_clusters(modules):
    if not modules:
        return [], {}
    rectangles = [box(*module["source_ref"]["bbox"]) for module in modules]
    short_sides = [min(rectangle.bounds[2] - rectangle.bounds[0],
                       rectangle.bounds[3] - rectangle.bounds[1]) for rectangle in rectangles]
    short_side = statistics.median(short_sides)
    if short_side <= 0:
        return [], {}
    grouped = spatial_groups(modules, rectangles, rectangles, predicate="dwithin", distance=2.5 * short_side)
    clusters: list[dict] = []
    cluster_for_module = {}
    for members in grouped:
        rectangles = [box(*module["source_ref"]["bbox"]) for module in members]
        bounds = box(
            min(rectangle.bounds[0] for rectangle in rectangles),
            min(rectangle.bounds[1] for rectangle in rectangles),
            max(rectangle.bounds[2] for rectangle in rectangles),
            max(rectangle.bounds[3] for rectangle in rectangles),
        )
        cluster_index = len(clusters)
        clusters.append({
            "bounds": bounds,
            "module_ids": {module["module_id"] for module in members},
        })
        for module in members:
            cluster_for_module[module["module_id"]] = cluster_index
    return clusters, cluster_for_module


def infer_equipment_zone_labels(region, matched):
    """Resolve an entire printed group prefix when one equipment zone proves the shift."""
    captions = region.get("equipment_captions") or []
    modules = region.get("modules") or []
    routes = region.get("routes") or []
    if not captions or not modules or not routes:
        return []
    clusters, module_cluster = _module_clusters(modules)
    if not clusters:
        return []
    short_side = statistics.median(
        min(module["source_ref"]["bbox"][2] - module["source_ref"]["bbox"][0],
            module["source_ref"]["bbox"][3] - module["source_ref"]["bbox"][1])
        for module in modules
    )
    reach = 2.5 * short_side

    by_cluster = defaultdict(list)
    for caption in captions:
        caption_box = box(*caption["bbox"])
        distances = sorted(
            (caption_box.distance(cluster["bounds"]), index)
            for index, cluster in enumerate(clusters)
        )
        if (distances[0][0] <= reach + 1e-6
                and (len(distances) == 1 or distances[1][0] > reach + 1e-6)):
            by_cluster[distances[0][1]].append(caption)

    route_cluster = {}
    for route_index, route in enumerate(routes):
        cluster_ids = {module_cluster[mid] for mid in route.get("ordered_module_ids", ())
                       if mid in module_cluster}
        if len(cluster_ids) == 1:
            route_cluster[route_index] = next(iter(cluster_ids))

    inferred = []
    for cluster_index, cluster_captions in by_cluster.items():
        if len(cluster_captions) != 1:
            continue
        caption = cluster_captions[0]
        cluster = clusters[cluster_index]
        cluster_routes = [index for index, owner in route_cluster.items() if owner == cluster_index]
        if not cluster_routes or any(len(matched.get(index, ())) != 1 for index in cluster_routes):
            continue
        claims = Counter(
            module_id
            for index in cluster_routes
            for module_id in routes[index].get("ordered_module_ids", ())
        )
        if set(claims) != cluster["module_ids"] or any(count != 1 for count in claims.values()):
            continue

        parsed = []
        for index in cluster_routes:
            label = matched[index][0]
            match = _SERIAL_ID.fullmatch(str(label.get("parsed_id") or ""))
            if match is None:
                break
            parsed.append((index, label, match))
        if len(parsed) != len(cluster_routes):
            continue
        prefixes = {match.group(1) for _, _, match in parsed}
        if len(prefixes) != 1:
            continue
        printed_group = next(iter(prefixes))
        numbers = sorted(int(match.group(2)) for _, _, match in parsed)
        if numbers != list(range(1, len(parsed) + 1)):
            continue
        inferred_group = caption["code"]
        if printed_group == inferred_group:
            continue

        cluster_bounds = [round(value, 6) for value in cluster["bounds"].bounds]
        zone_evidence = {
            "caption": {
                "code": inferred_group,
                "printed_code": caption["printed_code"],
                "rating_kw": caption["rating_kw"],
                "text": caption["text"],
                "bbox": caption["bbox"],
            },
            "module_zone": {
                "module_count": len(cluster["module_ids"]),
                "bbox": cluster_bounds,
                "complete_partition": True,
            },
            "printed_group_id": printed_group,
            "inferred_group_id": inferred_group,
            "basis": (
                f"Equipment caption {caption['text']} uniquely bounds a complete zone of "
                f"{len(cluster['module_ids'])} modules. Its {len(parsed)} routed labels form the complete "
                f"contiguous printed group {printed_group}-01..{len(parsed):02d}; the caption establishes "
                f"group {inferred_group}, while the printed identifiers remain recorded."
            ),
        }
        for index, label, match in parsed:
            suffix = match.group(2)
            original = label["parsed_id"]
            label["original_parsed_id"] = original
            label["original_group_id"] = label.get("group_id") or printed_group
            label["parsed_id"] = f"{inferred_group}-{suffix}"
            label["group_id"] = inferred_group
            label["status"] = "inferred"
            label["equipment_zone"] = zone_evidence
            label["basis"] = zone_evidence["basis"]
            inferred.append((index, original, label["parsed_id"]))
    return inferred
