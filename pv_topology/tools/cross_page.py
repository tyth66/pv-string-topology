"""Compare independent plan inscriptions and the printed grid of an access sheet."""
from typing import Any

from collections import Counter, defaultdict
from itertools import combinations

import numpy as np

from pv_topology.extract.semantics import header_field, is_device_value, is_named_mppt_value
from pv_topology.extract.semantics import resolve_profile, string_id_for
from pv_topology.topology.views import fit_uniform_scale
from .system_links import system_views


def _x(cell):
    return (cell["bbox"][0] + cell["bbox"][2]) / 2


def _y(cell):
    return (cell["bbox"][1] + cell["bbox"][3]) / 2


def printed_rows(data, drawings, matrix, semantics=None):
    semantics = resolve_profile(semantics)
    headers = sorted(data["headings"], key=_y)
    groups = [h for h in headers if header_field(h["text"], semantics) == "inverter"]
    if not groups:
        return
    rules = [path["rect"] * matrix for path in drawings]
    rules = [r for r in rules if r.height > 5 * r.width]
    for n, group in enumerate(groups):
        bottom = _y(groups[n + 1]) if n + 1 < len(groups) else float("inf")
        values = [v for v in data["values"] if _y(group) < _y(v) < bottom]
        names = [v for v in values if group["bbox"][0] < _x(v) < group["bbox"][2]
                 and is_device_value(v["text"], semantics)]
        if len(names) != 1:
            continue
        band = [h for h in headers if _y(group) < _y(h) < bottom]
        for i, heading in enumerate(band):
            rows = band[i:i + 4]
            if len(rows) != 4 or [header_field(h["text"], semantics) for h in rows] != [
                    "mppt", "terminal", "string", "count"]:
                continue
            tracks, terminals, codes, counts = [
                [v for v in values if v["bbox"][0] >= h["bbox"][2] and h["bbox"][1] < _y(v) < h["bbox"][3]]
                for h in rows]
            cuts = sorted((r.x0 + r.x1) / 2 for r in rules if r.y0 < _y(heading) < r.y1)
            for code in codes:
                name = names[0]["text"]
                string_id = string_id_for(code["text"], name, semantics)
                if string_id is None:
                    continue
                left = max((x for x in cuts if x < _x(code)), default=None)
                right = min((x for x in cuts if x > _x(code)), default=None)
                parents = [v for v in tracks if left is not None and right is not None
                           and left < _x(v) < right and is_named_mppt_value(v["text"], semantics)]
                positions = {}
                fields = {}
                for key, cells in (("terminal", terminals), ("count", counts)):
                    aligned = [v for v in cells if code["bbox"][0] < _x(v) < code["bbox"][2]
                               and v["text"].isdecimal()]
                    if len(aligned) == 1:
                        positions[key] = aligned[0]["bbox"]
                        fields[key] = int(aligned[0]["text"]) if key == "count" else aligned[0]["text"]
                if len(parents) == 1:
                    positions["mppt"] = parents[0]["bbox"]
                    fields["mppt"] = parents[0]["text"]
                yield dict(code=string_id, inverter_id=name, positions=positions, **fields,
                           bbox=[left if parents else code["bbox"][0], heading["bbox"][1],
                                 right if parents else code["bbox"][2], rows[-1]["bbox"][3]])


def _overview_registration(pairs):
    """Verify separated device frames against a reduced site plan, including all four corners."""
    if len(pairs) < 2:
        return
    wire, overview = np.asarray([pair["boxes"] for pair in pairs]).transpose(1, 0, 2)
    dimensions = wire[:, 2:] - wire[:, :2]
    centers = (wire[:, :2] + wire[:, 2:]) / 2
    if np.ptp(centers, axis=0).max() < 2 * dimensions.max():
        return
    if any(np.all(np.minimum(a[2:], b[2:]) > np.maximum(a[:2], b[:2])) for a, b in combinations(wire, 2)):
        return
    fit = fit_uniform_scale(centers, (overview[:, :2] + overview[:, 2:]) / 2)
    if fit is None or fit[0] >= 1:
        return
    scale, offset = fit
    error = np.max(np.abs(wire * scale + np.tile(offset, 2) - overview))
    if error <= .05 * np.min(overview[:, 2:] - overview[:, :2]):
        return dict(wiring=pairs[0]["wiring"], reference=pairs[0]["reference"],
                    groups=[pair["group"] for pair in pairs], scale=float(scale),
                    offset_pt=offset.tolist(), max_error_pt=float(error))


def check_cross_page(plan, observed, topology, issues):
    labels: Any = defaultdict(list)
    rows: Any = defaultdict(list)
    markers = defaultdict(list)
    outline_count = 0
    for unit in plan.ledger["units"]:
        uid = unit["unit_id"]
        if uid in plan.pending or plan.ledger["decisions"].get(uid, {}).get("duplicate_of"):
            continue
        data = observed[uid]
        if not unit.get("signals", {}).get("vector_title", {}).get("matched_wiring_page"):
            for marker in data.get("group_markers", []):
                markers[unit["source_ref"]["source_id"], marker["code"]].append((uid, marker))
        outline_count += sum("text" in label for label in data["labels"])
        for bucket, items in ((labels, data["labels"]), (rows, data.get("printed_rows", []))):
            for item in items:
                if bucket is labels and "text" not in item:
                    continue
                ref = {**unit["source_ref"], "unit_id": uid, "coordinate_frame": "pdf_display_pt",
                       "bbox": item["bbox"]}
                bucket[item["code"]].append((item, ref))
    groups = defaultdict(list)
    for columns in rows.values():
        for row, ref in columns:
            groups[row["inverter_id"]].append(ref)
    marker_matches = []
    layouts = defaultdict(list)
    registrations = []
    decisions = plan.ledger["decisions"]
    duplicate_codes = {code for code, views in labels.items() if len(views) > 1}
    for (source, group), sightings in sorted(markers.items()):
        if len(sightings) != 2 or sightings[0][0] == sightings[1][0] or group in groups:
            continue
        eligible = [views[0][1]["unit_id"] for code, views in labels.items()
                    if code.startswith(group + "-") and len(views) == 1
                    and views[0][1].get("source_id") == source and "mppt" not in views[0][0]]
        if len(set(eligible)) != 1 or eligible[0] not in dict(sightings):
            continue
        (wiring, first), (reference, second) = sorted(sightings, key=lambda item: item[0] != eligible[0])
        pair = dict(group=group, unique_labels=len(eligible), wiring=wiring, reference=reference,
                    boxes=[first["bbox"], second["bbox"]])
        legends = [l for l in observed[wiring].get("inverter_legends", [])
                   if l["prefix"] == group[0] and l["fill"] == first["fill"] == second["fill"]]
        if len(legends) == 1 and "wiring" in decisions.get(wiring, {}).get("roles", []):
            ref = decisions.get(reference, {})
            proof = dict(legend_bbox=legends[0]["bbox"],
                         duplicate_labels=sorted(code for code in duplicate_codes if code.startswith(group + "-")))
            if "system" in ref.get("roles", []):
                pair.update(proof)
            elif (ref.get("decision") == "reference" and "drawing" in ref["roles"]
                  and not observed[reference]["labels"]):
                layouts[wiring, reference, tuple(legends[0]["bbox"])].append((pair, proof))
        marker_matches.append(pair)
    for matches in layouts.values():
        if fit := _overview_registration([pair for pair, _ in matches]):
            registrations.append(fit)
            for pair, proof in matches:
                pair.update(proof)
    devices = list(system_views(plan, observed))
    labels = {code: views for code, views in labels.items()
              if code.split("-")[0] in groups or any("mppt" in v for v, _ in views)}
    stats: Any = Counter()
    overlaps: Any = Counter()
    links = defaultdict(list)
    codes = {s["string_uid"]: s.get("original_code") or s["string_id"] for s in topology["strings"]}
    for link in topology["connection_observations"]:
        links[codes[link["string_uid"]]].append(link)
    reviews = []
    for code, views in labels.items():
        candidates = rows.get(code, [])
        signatures = {(label["mppt"], label["count"]) for label, _ in views if "mppt" in label}
        plan_mppt, plan_count = next(((v["mppt"], v["count"]) for v, _ in views if "mppt" in v), (None, None))
        refs = [ref for _, ref in views + candidates]
        pages = sorted({ref["unit_id"] for _, ref in views})
        if len(signatures) == 1:
            overlaps.update(combinations(pages, 2))
        disputed = []
        if not signatures and (len(pages) < len(views) or len(links[code]) > 1):
            reason = "duplicate_plan_code"
            disputed = ["mppt", "terminal"]
        elif len(signatures) > 1:
            reason = "plan_disagreement"
        elif code.split("-")[0] not in groups:
            stats["unverified"] += 1
            continue
        elif not candidates:
            reason = "missing_access_code"
            by_unit = defaultdict(list)
            for ref in groups[code.split("-")[0]]:
                by_unit[ref["unit_id"]].append(ref)
            for cells in by_unit.values():
                x, y, u, v = zip(*(cell["bbox"] for cell in cells))
                refs.append({**cells[0], "bbox": [min(x), min(y), max(u), max(v)]})
        elif len(candidates) > 1:
            reason = "duplicate_access_code"
        else:
            row, source = candidates[0]
            for link in links[code]:
                for field in ("inverter_id", "mppt", "terminal"):
                    value = link[field]
                    level = "inverter" if field == "inverter_id" else field
                    if field not in row or value is None or link[level + "_status"] != "confirmed":
                        continue
                    ref = link.get(field + "_source_ref") or {}
                    misplaced = field in row["positions"] and ref.get("bbox") and (
                        ref["bbox"] != row["positions"][field] or ref.get("unit_id") != source["unit_id"])
                    if str(value) != row[field] or misplaced:
                        issues.append(dict(type="original_access_conflict", field=field, string_id=link["string_id"],
                                           source_ref=source, source_refs=refs, observed_value=row[field],
                                           claimed_source=ref,
                                           claimed_value=value, description="Connection differs from the printed column."))
                        stats["connection_conflicts"] += 1
            if any(k in row and value is not None and row[k] != value
                   for k, value in (("mppt", plan_mppt), ("count", plan_count))):
                reason = "plan_access_disagreement"
            elif not {"terminal", "mppt", "count"} <= row.keys():
                reason = "incomplete_access_column"
            else:
                stats["matched"] += 1
                continue
        if len(candidates) > 1 and not disputed:
            disputed = ["terminal"]
        if len({v["mppt"] for v, _ in views + candidates if "mppt" in v}) > 1:
            disputed = ["mppt", "terminal"]
        stats[reason] += 1
        reviews.append(dict(type="cross_page_review", reason=reason, string_id=code, source_ref=refs[0],
                           plan_mppt=plan_mppt, plan_count=plan_count,
                           disputed_fields=disputed, string_ids=[link["string_id"] for link in links[code]],
                           source_refs=refs, observed_labels=[v["text"] for v, _ in views],
                           access_candidates=[r for r, _ in candidates],
                           description="Compare the plan inscriptions and occupied access columns for this code."))
    if paired := _paired_columns(reviews, topology, labels, rows):
        stats["paired_code_conflicts"] = paired
    issues.extend(reviews)
    return dict(outline_labels=outline_count, cross_page=dict(
        **({"system_views": devices} if devices else {}),
        **({"group_markers": marker_matches} if marker_matches else {}),
        **({"overview_registrations": registrations} if registrations else {}),
        codes=len(labels), columns=sum(len(values) for values in rows.values()), repeated_views=sum(len(v) > 1 for v in labels.values()),
        agreeing_views=[dict(units=list(pair), codes=count) for pair, count in overlaps.most_common(8)],
        matched=stats.pop("matched", 0), **stats))


def _paired_columns(reviews, topology, labels, rows):
    """A repeated printed number can explain a missing one, but never proves a terminal."""
    strings = {s["string_id"]: s for s in topology["strings"]}
    links = {r["string_id"]: r for r in topology["connection_observations"]}
    by_group = defaultdict(list)
    for issue in reviews:
        by_group[issue["string_id"].rsplit("-", 1)[0]].append(issue)
    paired = 0
    for group, problems in by_group.items():
        if len(problems) != 2 or {i["reason"] for i in problems} != {"missing_access_code", "duplicate_access_code"}:
            continue
        by_reason = {item["reason"]: item for item in problems}
        repeated = by_reason["duplicate_access_code"]
        missing = by_reason["missing_access_code"]
        columns = rows[repeated["string_id"]]
        if len(columns) != 2 or len({ref["unit_id"] for _, ref in columns}) != 1:
            continue
        if not all({"terminal", "mppt", "count"} <= row.keys() and "mppt" in row["positions"]
                   for row, _ in columns) or columns[0][0]["mppt"] == columns[1][0]["mppt"]:
            continue
        views = [{(ref.get("source_id"), ref.get("page")) for _, ref in labels[item["string_id"]]}
                 for item in problems]
        source = columns[0][1].get("source_id")
        if (views[0] != views[1] or len(views[0]) < 2 or not source
                or any(src != source or page is None for src, page in views[0])):
            continue
        assignments = []
        for issue in (repeated, missing):
            code = issue["string_id"]
            if issue["string_ids"] != [code]:
                break
            link, string = links[code], strings[code]
            texts = issue["observed_labels"]
            if (link.get("access_row_correction_ids") or link["inverter_id"] != group
                    or link["inverter_status"] != "confirmed" or link["terminal"] is not None
                    or len(set(texts)) != 1 or texts[0] != string["label_text"]):
                break
            mppt, count = issue["plan_mppt"], issue["plan_count"]
            if string["module_count"] != count or string["declared_module_count"] != count:
                break
            matching = [(row, ref) for row, ref in columns if (row["mppt"], row["count"]) == (mppt, count)]
            if len(matching) != 1:
                break
            assignments.append(matching[0])
        if len(assignments) != 2 or assignments[0] == assignments[1]:
            continue
        other = links[missing["string_id"]]
        current = links[repeated["string_id"]]
        if (current["mppt_basis"] not in ("access_table_conflict", "cross_page_agreement")
                or current["mppt"] not in (None, repeated["plan_mppt"])
                or other["mppt_status"] != "confirmed" or other["mppt"] != missing["plan_mppt"]):
            continue
        for issue, related, (column, _) in ((repeated, missing, assignments[0]), (missing, repeated, assignments[1])):
            issue.update(related_code=related["string_id"], candidate_terminals=[column["terminal"]],
                         disputed_fields=["terminal"], printed_code=column["code"],
                         description="同一逆变器下接入表重号与缺号成对出现。两页接线标注与块数支持 MPPT，端子仍待核对。")
        for ref in repeated["source_refs"] + missing["source_refs"]:
            for issue in (repeated, missing):
                if ref not in issue["source_refs"]:
                    issue["source_refs"].append(ref)
        column, cell = assignments[0]
        repeated["confirmed_mppt"] = column["mppt"]
        repeated["mppt_source_ref"] = {**cell, "bbox": column["positions"]["mppt"]}
        paired += 1
    return paired


def consolidate_access_checks(checks, topology):
    """Keep the table, label and route evidence together in each review."""
    tables = defaultdict(list)
    plans = defaultdict(list)
    paired = {}
    for item in checks:
        if item["type"] == "access_table_count_conflict":
            tables[item["string_id"]].append(item)
        elif item["type"] == "pdf_plan_count":
            plans[item["string_id"]].append(item)
        elif item["type"] == "cross_page_review" and item.get("related_code"):
            paired[item["string_id"]] = item
    merged = {}
    common = tables.keys() & plans.keys()
    routes = {(string["string_id"], ref.get("region_id"), tuple(ref["seqnos"])): ref
              for string in topology["strings"] if string["string_id"] in common
              for ref in string.get("source_refs", []) if ref.get("seqnos") and ref.get("bbox")} if common else {}
    for sid in common:
        if len(tables[sid]) != 1:
            continue
        table = tables[sid][0]
        refs = list(table.get("source_refs") or [])
        if not refs or not all(ref.get("bbox") for ref in refs):
            continue
        for item in plans[sid]:
            trace = item.get("route_source_ref") or {}
            located = routes.get((sid, trace.get("region_id"), tuple(trace.get("seqnos", []))))
            if (not located or not (item.get("source_ref") or {}).get("bbox")
                    or table["candidate_counts"] != [item["declared_count"]]
                    or table.get("declared_count") not in (None, item["declared_count"])
                    or item["traced_count"] != table["traced_count"]):
                break
            refs.extend([item["source_ref"], located])
        else:
            merged[sid] = dict(table, reason="plan_table_agree_trace_differs",
                               declared_count=table["candidate_counts"][0], source_refs=refs,
                               description="接线图标注和接入表块数一致，与走线穿过的组件数不同。保留走线并核查差异。")

    result = []
    for item in checks:
        sid, kind = item.get("string_id"), item["type"]
        if sid in merged and kind in ("pdf_plan_count", "access_table_count_conflict"):
            if kind == "access_table_count_conflict":
                result.append(merged[sid])
            continue
        proof = paired.get(sid)
        if proof:
            if kind in ("access_row_missing", "missing_terminal"):
                continue
            if kind == "missing_mppt" and proof.get("confirmed_mppt"):
                continue
            if kind == "access_table_conflict" and proof.get("confirmed_mppt") and "drawing_value" not in item:
                if any(item.get("candidate_" + field + "s") == sorted(row[field] for row in proof["access_candidates"])
                       for field in ("terminal", "mppt")):
                    continue
        result.append(item)
    return result
