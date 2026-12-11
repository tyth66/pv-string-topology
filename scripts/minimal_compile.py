"""Compile one extraction manifest into PV topology. No validation, gates or reports."""

import json
from pathlib import Path


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _polygon(entry):
    if entry.get("polygon"):
        return [list(point) for point in entry["polygon"]]
    x0, y0, x1, y1 = entry["bbox"]
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def _bounds(polygon):
    xs, ys = zip(*polygon)
    return [min(xs), min(ys), max(xs), max(ys)]


def _inventory_modules(inventory):
    modules = {}
    if inventory.get("type") == "grid":
        prefix = inventory.get("id_prefix", "")
        rows = inventory.get("row_bounds", [])
        columns = inventory.get("column_bounds", [])
        for row, start, stop in inventory.get("occupied_runs", []):
            y0, y1 = rows[row - 1]
            for column in range(start, stop + 1):
                x0, x1 = columns[column - 1]
                mid = f"{prefix}R{row:02d}C{column:02d}"
                modules[mid] = {"row": row, "column": column,
                                "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}
        return modules
    for entry in inventory.get("modules", []):
        polygon = _polygon(entry)
        modules[entry["module_id"]] = {"row": entry.get("row"), "column": entry.get("column"),
                                       "polygon": polygon, "source_ref": entry.get("source_ref")}
    return modules


def _ordered_ids(route, prefix):
    if route.get("ordered_module_ids") is not None:
        return list(route["ordered_module_ids"])
    ordered = []
    for row, start, stop in route.get("row_runs") or []:
        step = 1 if start <= stop else -1
        ordered.extend(f"{prefix}R{row:02d}C{column:02d}" for column in range(start, stop + step, step))
    return ordered or None


def compile_manifest(manifest):
    """Turn modules, labels and routes into ordered strings and the four-level graph."""
    inventory = manifest.get("inventory") or {}
    modules = _inventory_modules(inventory)
    for mid, module in modules.items():
        module["module_id"] = mid
        module["bbox"] = _bounds(module["polygon"])
        module["center"] = [sum(point[0] for point in module["polygon"]) / len(module["polygon"]),
                            sum(point[1] for point in module["polygon"]) / len(module["polygon"])]
        module.update(string_id=None, group_id=None, series_index=None)

    labels = {label["string_id"]: label for label in manifest.get("labels", [])}
    routes = {route["string_id"]: route for route in manifest.get("routes", [])}
    prefix = inventory.get("id_prefix", "")
    strings = []
    for sid, label in labels.items():
        route = routes.get(sid, {})
        ordered = _ordered_ids(route, prefix)
        ordered = [mid for mid in ordered or [] if mid in modules] or None
        members = [mid for mid in (route.get("member_ids") or ordered or []) if mid in modules]
        for index, mid in enumerate(ordered or [], 1):
            modules[mid].update(string_id=sid, group_id=label.get("group_id"), series_index=index)
        if ordered is None:
            for mid in members:
                modules[mid].update(string_id=sid, group_id=label.get("group_id"))
        edges = [[first, second] for first, second in zip(ordered, ordered[1:])] if ordered else []
        strings.append({
            "string_id": sid, "group_id": label.get("group_id"), "status": route.get("status"),
            "declared_module_count": label.get("expected_count", label.get("declared_module_count")),
            "module_count": len(members), "member_ids": members, "ordered_module_ids": ordered,
            "edges": edges, "label_text": label.get("label_text"), "source_ref": label.get("source_ref"),
        })

    groups = {}
    for item in manifest.get("source", {}).get("inverter_groups", []):
        groups.setdefault(item.get("group_id"), item.get("inverter_id"))
    inverters, mppts, connections = [], [], []
    for string in strings:
        label = labels[string["string_id"]]
        claims = label.get("inverter_claims") or []
        inverter = claims[0].get("inverter_id") if claims else groups.get(string["group_id"])
        assignment = label.get("electrical_assignment") or {}
        mppt = assignment.get("mppt")
        terminal = assignment.get("terminal")
        if inverter and inverter not in inverters:
            inverters.append(inverter)
        if inverter and mppt and {"inverter_id": inverter, "mppt": mppt} not in mppts:
            mppts.append({"inverter_id": inverter, "mppt": mppt})
        connections.append({"string_id": string["string_id"], "inverter_id": inverter, "mppt": mppt,
                            "terminal": terminal, "source_ref": label.get("source_ref")})

    assigned = [module for module in modules.values() if module["string_id"]]
    topology = {
        "source": {key: value for key, value in (manifest.get("source") or {}).items()
                   if key not in ("sha256", "original_source", "regions")},
        "summary": {"module_count": len(modules), "assigned_module_count": len(assigned),
                    "string_count": len(strings), "series_edge_count": sum(len(s["edges"]) for s in strings),
                    "strings_with_inverter": sum(1 for item in connections if item["inverter_id"]),
                    "strings_with_mppt": sum(1 for item in connections if item["mppt"])},
        "modules": modules,
        "labels": [{"string_id": label["string_id"], "group_id": label.get("group_id"),
                    "label_text": label.get("label_text"),
                    "declared_module_count": label.get("expected_count", label.get("declared_module_count")),
                    "source_ref": label.get("source_ref")} for label in labels.values()],
        "strings": strings,
        "electrical_topology": {"inverters": [{"inverter_id": item} for item in inverters],
                                "mppts": mppts, "string_connections": connections},
        "unresolved": manifest.get("unresolved", []),
    }
    return topology
