"""Cross-sheet inverter identity and device-local MPPT observations."""
from typing import Any

from collections import Counter, defaultdict
import re

import pymupdf
from shapely import box, get_parts, union_all

from pv_topology.extract.glyph.recognition import COUNTED_LABEL, boxed_groups
from pv_topology.extract.pdf.connection_notes import capacity_rows, connection_notes
from pv_topology.extract.pdf.system_strings import first_string
from pv_topology.extract.pdf.system_diagram import diagram_blocks
from pv_topology.extract.pdf.vector_titles import _read

from pv_topology.contracts.strings import base_string_id
from pv_topology.workflow.evidence import _nonoverlay_view_matches
from .string_partition import string_partitions


def pdf_connections(page, original):
    paths = original["paths"]
    devices = list(native_devices(original["words"]))
    if devices and any(re.fullmatch(r"S[0-9]{2}[(][0-9]+[)]", w["text"]) for w in original["words"]):
        notes = connection_notes(paths, {d["code"] for d in devices})
    else:
        notes = {}
    has_tracks = page is not None and any(d["tracks"] for d in devices)
    if has_tracks and not page.rotation:
        chars = sorted(((chr(c[0]), *c[2]) for span in page.get_texttrace() for c in span["chars"]
                        if not chr(c[0]).isspace()), key=lambda item: item[1])
        for device in devices:
            if device["tracks"] and (anchor := first_string(page, chars, device["bbox"])):
                device["string_anchor"] = anchor
    blocks = list(diagram_blocks(page)) if has_tracks and page.get_images() else []
    return dict(native_devices=devices, connection_notes=notes, diagram_blocks=blocks,
                inverter_totals=capacity_rows(original["words"]) if devices else [])


def pdf_devices(page, original):
    data = pdf_connections(page, original)
    paths = original["paths"]
    markers, legends = [], []
    for mark in boxed_groups(paths):
        index = mark.pop("frame_index")
        if not mark["code"].endswith("**"):
            markers.append(mark)
            continue
        # These CAD legends draw five character outlines immediately before the framed sample.
        caption = paths[index-8:index-3]
        if len(caption) != 5 or any(p["type"] != "f" for p in caption):
            continue
        x, y, right, bottom = mark["bbox"]
        left, top, _, base = caption[0]["bbox_pt"]
        end = caption[-1]["bbox_pt"][2]
        pad = (base - top) / 4
        if not (right < left < right + bottom - y and y < top < base < bottom and end > left):
            continue
        rect = pymupdf.Rect(left - pad, top - pad, end + pad, base + pad)
        if _read(page, rect).strip("|") == "光伏逆变器":
            legends.append(dict(prefix=mark["code"][0], fill=mark["fill"], bbox=[x, y, end, bottom]))
    return dict(group_markers=markers, inverter_legends=legends, **data)


def native_devices(words):
    """Keep exact printed IDs. An unreadable INV heading still separates two vertical blocks."""
    headings, tracks = [], []
    for word in words:
        token, bbox = word["text"], word["bbox_pt"]
        if "INV" in token:
            match = re.search(r"INV[0-9]{2,}$", token)
            headings.append(dict(code=match[0] if match else None, bbox=bbox, tracks=[]))
        elif re.fullmatch(r"MPPT[0-9]+", token):
            tracks.append(dict(code=token, bbox=bbox))
    for track in tracks:
        x, y, u, _ = track["bbox"]
        above = [h for h in headings if h["bbox"][0] < (x + u) / 2 < h["bbox"][2] and h["bbox"][1] < y]
        if not above:
            continue
        top = max(h["bbox"][1] for h in above)
        parents = [h for h in above if h["bbox"][1] == top]
        if len(parents) == 1:
            parents[0]["tracks"].append(track)
    for heading in headings:
        if heading["code"]:
            counts = Counter(t["code"] for t in heading["tracks"])
            heading["tracks"] = [t for t in heading["tracks"] if counts[t["code"]] == 1]
            yield heading


def system_views(plan, observed):
    """Pair unique device labels within a drawing or a jointly reviewed set of main drawings."""
    views: Any = defaultdict(lambda: defaultdict(list))
    for unit in plan.ledger["units"]:
        uid = unit["unit_id"]
        decision = plan.ledger["decisions"].get(uid, {})
        roles = set(decision.get("roles", [])) & {"wiring", "system"}
        if uid in plan.pending or decision.get("duplicate_of") or len(roles) != 1:
            continue
        devices = observed[uid].get("native_devices", [])
        # A capacity schedule can repeat every inverter ID without depicting any MPPT connections.
        if "system" in roles and not any(d["tracks"] for d in devices):
            continue
        source = unit["source_ref"]["source_id"]
        if source in plan.ledger.get("joint_sources", ()):
            source = plan.ledger["joint_sources"][0]
        for device in devices:
            views[source, device["code"]][next(iter(roles))].append((uid, device))
    for (source, code), pages in sorted(views.items()):
        if len(pages["wiring"]) != 1 or len(pages["system"]) != 1:
            continue
        wire, device = pages["wiring"][0]
        system, parent = pages["system"][0]
        yield dict(inverter_id=code, source_id=source, wiring=wire, reference=system,
                   boxes=[device["bbox"], parent["bbox"]], tracks=parent["tracks"])


def note_devices(plan, observed, views, issues):
    """Separate explicit equipment hierarchy from conflicts in local label multiplicity."""
    units = {u["unit_id"]: u["source_ref"] for u in plan.ledger["units"]}
    totals = defaultdict(list)
    diagrams = defaultdict(list)
    for uid, data in observed.items():
        decision = plan.ledger["decisions"].get(uid, {})
        roles = set(decision.get("roles", []))
        if uid in plan.pending or decision.get("duplicate_of") or not roles & {"notes", "system"}:
            continue
        if "system" in roles:
            for block in data.get("diagram_blocks", []):
                ref = dict(units[uid], unit_id=uid, coordinate_frame="pdf_display_pt", bbox=block["bbox"])
                diagrams[ref["source_id"], block["code"]].append((ref, block["rows"]))
        for row in data.get("inverter_totals", []):
            ref = dict(units[uid], unit_id=uid, coordinate_frame="pdf_display_pt", bbox=row["bbox"])
            totals[ref["source_id"], row["code"]].append(dict(module_count=row["module_count"], source_ref=ref))
    paired = {(v["wiring"], v["inverter_id"]): v for v in views}
    for uid, data in observed.items():
        decision = plan.ledger["decisions"].get(uid, {})
        notes = data.get("connection_notes")
        if not notes or uid in plan.pending or decision.get("duplicate_of") or "wiring" not in decision.get("roles", []):
            continue
        labels = Counter(item["code"] for item in data["labels"])
        headings = data["native_devices"]
        if Counter(d["code"] for d in headings) != Counter(notes.keys()):
            continue
        counts = Counter((inv, sid) for inv, tracks in notes.items() for t in tracks for sid in t["strings"])
        if (any(n > 1 for n in counts.values()) or len(counts) != labels.total()
                or any(len({t["code"] for t in tracks}) != len(tracks) for tracks in notes.values())):
            continue
        base = dict(units[uid], unit_id=uid, coordinate_frame="pdf_display_pt")
        printed = Counter(sid for _, sid in counts)
        if printed != labels:
            extra, missing = labels - printed, printed - labels
            refs = [dict(base, bbox=l["bbox"]) for l in data["labels"] if l["code"] in extra]
            refs.extend(dict(base, bbox=t["bbox"]) for tracks in notes.values() for t in tracks
                        if missing.keys() & set(t["strings"]))
            issues.append(dict(type="cross_page_review", reason="system_label_counts", string_ids=[],
                               disputed_fields=[], source_ref=refs[0], source_refs=refs,
                               extra_on_plan=dict(extra), extra_in_notes=dict(missing),
                               description="本页串号出现次数与逆变器逐串接入说明不符，核对重复和缺失标号。"))
        for heading in headings:
            inv = heading["code"]
            refs = [dict(base, bbox=heading["bbox"]), dict(base, bbox=notes[inv][0]["heading"])]
            tracks = [dict(code=t["code"], strings=t["strings"], source_ref=dict(base, bbox=t["bbox"]))
                      for t in notes[inv]]
            device = dict(inverter_id=inv, source_refs=refs, tracks=tracks, labels_agree=printed == labels)
            blocks = diagrams[base["source_id"], inv]
            if len(blocks) == 1:
                ref, rows = blocks[0]
                refs.append(ref)
                expected = {s: t["code"] for t in tracks for s in t["strings"]}
                if Counter(r["code"] for r in rows) == Counter(expected.keys()):
                    device["diagram_rows"] = [
                        dict(code=r["code"], mppt=expected[r["code"]], source_ref=dict(ref, bbox=r["bbox"]))
                        for r in rows
                    ]
            if pair := paired.get((uid, inv)):
                other = pair["reference"]
                ref = dict(units[other], unit_id=other, coordinate_frame="pdf_display_pt")
                refs.append(dict(ref, bbox=pair["boxes"][1]))
                parent, = [d for d in observed[other]["native_devices"] if d["code"] == inv]
                anchor = parent.get("string_anchor")
                if anchor and anchor["code"] == tracks[0]["strings"][0]:
                    device["string_anchor"] = dict(inverter_id=inv, code=anchor["code"],
                                                   module_count=anchor["module_count"],
                                                   source_ref=dict(ref, bbox=anchor["bbox"]))
                cells = {item["code"]: item["bbox"] for item in pair["tracks"]}
                for track in tracks:
                    if track["code"] in cells:
                        track["system_ref"] = dict(ref, bbox=cells[track["code"]])
            matches = totals[base["source_id"], inv]
            if len(matches) == 1 and matches[0]["source_ref"]["unit_id"] != uid:
                device["capacity"] = matches[0]
            yield device


def symbol_devices(plan, observed):
    for region in plan.ledger.get("regions", []):
        unit = region["unit_id"]
        if region["role"] != "wiring" or unit in plan.pending or region["decision"] != "extract":
            continue
        data = observed[unit]
        for symbol in data.get("inverter_symbols", []):
            if not pymupdf.Rect(region["bounds"]).contains(pymupdf.Rect(symbol["symbol_ref"]["bbox"])):
                continue
            base = dict(unit_id=unit, region_id=region["region_id"], page=region["page"],
                        source_id=region["source_id"], coordinate_frame="pdf_display_pt")
            refs = [dict(base, **symbol[key]) for key in ("symbol_ref", "caption_ref")]
            yield dict(inverter_id=symbol["inverter_id"], rating_kw=symbol["rating_kw"],
                       caption=symbol["caption"], source_refs=refs)


def legend_devices(plan, observed, topology, verified):
    """The printed key must connect its first field to the inverter and its second to the string."""
    if plan.pending:
        return
    by_unit = defaultdict(list)
    for s in topology["strings"]:
        by_unit[s["source_ref"].get("unit_id")].append(s)
    for unit in plan.ledger["units"]:
        uid = unit["unit_id"]
        data = observed[uid]
        proof = data.get("string_legend", {}).get("leaders")
        if not proof or "wiring" not in plan.ledger["decisions"].get(uid, {}).get("roles", []):
            continue
        printed = defaultdict(list)
        for label in data["labels"]:
            printed[label["code"]].append(label)
        groups = defaultdict(list)
        for s in by_unit[uid]:
            labels = printed[s.get("original_code", s["string_id"])]
            if s["string_uid"] not in verified or len(labels) != 1:
                continue
            label, = labels
            group = label.get("inverter")
            if (group and group == s["group_id"] and label["count"] in (None, len(s["member_ids"]))
                    and s["declared_module_count"] in (None, len(s["member_ids"]))):
                groups[group].append(s)
        for code, strings in groups.items():
            ref = dict(unit["source_ref"], unit_id=uid, coordinate_frame="pdf_display_pt", **proof)
            yield dict(inverter_id=code, source_refs=[strings[0]["source_ref"], ref],
                       legend_strings=[s["string_uid"] for s in strings])


def _symbol_zones(topology, strings, device, verified_labels):
    # Group adjacent strings of one printed inverter. Half a cell on each side
    # bridges a row gap without letting a distant namesake enlarge the zone.
    anchor = device["source_refs"][0]
    symbol = box(*anchor["bbox"])
    envelopes = {}
    cells = {}
    for s in strings:
        uid = s["string_uid"]
        if (uid not in verified_labels or s["membership_reverse_status"] != "supported"
                or s["module_count"] != s["declared_module_count"]):
            continue
        refs = [topology["modules"][mid]["source_ref"] for mid in s["member_ids"]]
        if any(ref.get("region_id") != anchor["region_id"] for ref in refs):
            continue
        cells[uid] = [box(*ref["bbox"]) for ref in refs]
        a, b, c, d = refs[0]["bbox"]
        pad = max(c - a, d - b) / 2
        envelopes[uid] = union_all(cells[uid]).envelope.buffer(pad, join_style="mitre")
    for zone in get_parts(union_all(list(envelopes.values()))):
        members = [uid for uid, envelope in envelopes.items() if zone.covers(envelope)]
        gap = min(symbol.distance(cell) for uid in members for cell in cells[uid])
        x, y, u, v = zone.bounds
        if gap <= max(u - x, v - y):
            boxes = [cell for uid in members for cell in cells[uid]]
            ref = dict(anchor, bbox=list(union_all(boxes).bounds))
            del ref["seqnos"]
            for uid in members:
                yield uid, dict(source_ref=ref, string_count=len(members), distance_pt=round(gap, 3))


def _symbol_assignments(topology, devices, verified_labels, issues):
    by_region: Any = defaultdict(dict)
    for device in devices:
        by_region[device["source_refs"][0]["region_id"]][device["inverter_id"]] = device
    links = {row["string_uid"]: row for row in topology["connection_observations"]}
    groups = defaultdict(list)
    for s in topology["strings"]:
        region = s.get("region_id")
        if region not in by_region:
            continue
        match = COUNTED_LABEL.fullmatch(s.get("label_text") or "")
        if not match or match[1] != s["string_id"]:
            continue
        code = match[1].rsplit("-", 1)[0]
        if code == s["group_id"]:
            groups[region, code].append(s)

    for (region, code), strings in groups.items():
        local = by_region[region]
        device = local.get(code)
        # A missing partition is not a licence to assign the closest or same-rated inverter.
        choices = [code] if device else sorted(k for k in local if k.startswith(code + "("))
        if not choices:
            continue
        zones = dict(_symbol_zones(topology, strings, device, verified_labels)) if device else {}
        for s in strings:
            uid = s["string_uid"]
            row = links[uid]
            unresolved = row["inverter_basis"] == "inverter_unresolved" and row["inverter_id"] is None
            if uid not in zones:
                if unresolved:
                    yield uid, dict(row, inverter_candidates=choices)
                continue
            refs = device["source_refs"] if isinstance(device, dict) else []
            if row["inverter_status"] == "confirmed" and row["inverter_id"] != code:
                issues.append(dict(type="original_access_conflict", field="inverter_id",
                                   string_id=s["string_id"], source_ref=s["source_ref"],
                                   source_refs=[s["source_ref"], *refs], claimed_value=row["inverter_id"],
                                   observed_value=code, description="逆变器符号及串号分区与现有设备归属冲突。"))
            elif unresolved:
                yield uid, dict(row, inverter_id=code, inverter_status="confirmed",
                                inverter_basis="wiring_symbol", inverter_source_ref=refs[0],
                                inverter_zone=zones[uid])


def _route_anchor(plan, row, path, strings):
    ref = row["source_ref"]
    for change in getattr(plan, "changes", ()):
        if (change["type"] != "electrical" or change.get("inverter_id") != row["inverter_id"]
                or change["route_id"] != row["route_id"] or change["region_id"] != row["region_id"]
                or change.get("status", "confirmed") != "confirmed"):
            continue
        views = [change.get("source_ref")]
        if isinstance(change.get("source_refs"), list):
            views.extend(change["source_refs"])
        for view in views:
            if not (isinstance(view, dict)
                    and view.get("unit_id") == ref["unit_id"]
                    and view.get("coordinate_frame") == ref["coordinate_frame"]
                    and _nonoverlay_view_matches(plan.ledger, view)
                    and pymupdf.Rect(view["bbox"]).contains(pymupdf.Rect(ref["bbox"]))):
                continue
            # A crop containing both copies of the local number cannot distinguish the arrays.
            code = path.get("original_code", path["string_id"])
            if any(s["string_uid"] != path["string_uid"] and s["source_ref"]["unit_id"] == ref["unit_id"]
                   and s.get("original_code", s["string_id"]) == code
                   and pymupdf.Rect(view["bbox"]).intersects(pymupdf.Rect(s["source_ref"]["bbox"]))
                   for s in strings):
                continue
            return dict(route_id=row["route_id"], string_id=row["string_id"], inverter_id=row["inverter_id"],
                        source_ref=view)


def _note_assignments(plan, topology, devices, verified_labels, issues):
    conflicts = {i["source_ref"]["unit_id"]: i for i in issues if i.get("reason") == "system_label_counts"}
    local_edits = {(change.get("region_id"), change.get("route_id")) for change in getattr(plan, "changes", ())
                   if change.get("type") == "electrical"}
    by_label = defaultdict(list)
    by_unit = defaultdict(list)
    for device in devices:
        by_unit[device["source_refs"][0]["unit_id"]].append(device)
        for track in device["tracks"]:
            for code in track["strings"]:
                by_label[track["source_ref"]["unit_id"], code].append((device, track))
    links = {row["string_uid"]: row for row in topology["connection_observations"]}
    paths = defaultdict(list)
    located = set()
    pins = {}
    for s in topology["strings"]:
        unit = s["source_ref"].get("unit_id")
        if unit not in by_unit:
            continue
        paths[unit].append(s)
        uid = s["string_uid"]
        row = links[uid]
        # Missing edges need not erase a verified label or the physical extent of a zone.
        if (uid in verified_labels and s["membership_reverse_status"] in ("supported", "insufficient")
                and s["declared_module_count"] == s["module_count"] and row["mppt_basis"] == "access_assignment"
                and row["mppt"] is None and row["terminal"] is None):
            if row["inverter_id"] is None and row["inverter_basis"] == "inverter_unresolved":
                located.add(uid)
            elif row["inverter_status"] == "confirmed" and s["membership_reverse_status"] == "supported":
                if anchor := _route_anchor(plan, row, s, topology["strings"]):
                    pins[uid] = anchor
    for unit, strings in paths.items():
        counts = Counter(s.get("original_code", s["string_id"]) for s in strings)
        conflict = conflicts.get(unit)
        if conflict is None and not all(d["labels_agree"] for d in by_unit[unit]):
            continue
        partitions = {}
        if (max(counts.values()) > 1 and all("capacity" in d for d in by_unit[unit])
                and all((s["string_uid"] in located or s["string_uid"] in pins
                         or (links[s["string_uid"]].get("region_id"), links[s["string_uid"]].get("route_id"))
                         in local_edits)
                        and s["evidence_status"]["membership"] == "confirmed"
                        and (conflict is not None or s["membership_reverse_status"] == "supported") for s in strings)):
            partitions = string_partitions(by_unit[unit], strings, topology["modules"], conflict, pins, issues)
        if conflict and not partitions:
            continue
        for s in strings:
            uid = s["string_uid"]
            code = s.get("original_code", s["string_id"])
            candidates = by_label[unit, code]
            if uid not in located and not (
                    uid in pins and "route_anchors" in partitions.get(uid, {})):
                continue
            if s["membership_reverse_status"] != "supported":
                continue
            if not conflict and counts[code] != len(candidates):
                continue
            row = links[uid]
            if partitions and (conflict or len(candidates) > 1):
                zone = partitions[uid]
                if code in zone.get("conflicting_codes", ()):
                    # An isolated label conflict does not change the physical zone.
                    # The diagram must independently list the very same inputs in order.
                    owner, = [d for d in by_unit[unit] if d["inverter_id"] in zone["inverters"]]
                    expected = [label for track in owner["tracks"] for label in track["strings"]]
                    if [r["code"] for r in owner.get("diagram_rows", ())] == expected and uid not in pins:
                        row = dict(row, inverter_id=owner["inverter_id"], inverter_status="confirmed",
                                   inverter_basis="wiring_note", inverter_source_ref=owner["source_refs"][0])
                    yield uid, dict(row, partition=zone)
                    continue
                row = dict(row, partition=zone)
                candidates = [(d, t) for d, t in candidates if d["inverter_id"] in zone["inverters"]]
            if len(candidates) > 1:
                pairs = sorted([device["inverter_id"], track["code"]] for device, track in candidates)
                yield uid, dict(row, system_candidates=pairs)
                continue
            device, track = candidates[0]
            if uid not in pins:
                row = dict(row, inverter_id=device["inverter_id"], inverter_status="confirmed",
                           inverter_basis="wiring_note", inverter_source_ref=device["source_refs"][0])
            yield uid, dict(row, mppt=track["code"], mppt_status="confirmed",
                            mppt_basis="wiring_note", mppt_source_ref=track["source_ref"])


def apply_system_links(plan, topology, manifest, markers, verified_labels, issues, notes=()):
    """Attach evidence-backed devices to the checked working topology without changing the raw manifest."""
    typed = [m for m in markers if "legend_bbox" in m]
    symbols = [d for d in notes if "rating_kw" in d]
    direct = [d for d in notes if "cad_strings" in d or "legend_strings" in d]
    notes = [d for d in notes if "rating_kw" not in d and "cad_strings" not in d and "legend_strings" not in d]
    if plan.pending:
        typed, notes = [], []
    if not (typed or notes or symbols or direct):
        return topology
    refs = {u["unit_id"]: u["source_ref"] for u in plan.ledger["units"]}
    identities = Counter(m["group"] for m in markers)
    colours = {route["string_id"]: tuple(route["source_color"]) for route in manifest["routes"]
               if route.get("source_color")}
    groups = defaultdict(list)
    for s in topology["strings"]:
        base_id = base_string_id(s["string_id"])[0]
        if (s["string_uid"] in verified_labels
                and base_id.partition("-")[0] == s["group_id"]):
            groups[s["source_ref"]["unit_id"], s["group_id"]].append(s)
    group_complete = {}
    complete_colour_groups = defaultdict(set)
    for (unit, group), rows in groups.items():
        suffixes = []
        for s in rows:
            prefix, sep, suffix = base_string_id(s["string_id"])[0].rpartition("-")
            if sep and prefix == group and suffix.isdigit():
                suffixes.append(int(suffix))
        complete = (len(rows) >= 2 and len(suffixes) == len(rows)
                    and sorted(suffixes) == list(range(1, len(rows) + 1)))
        group_complete[unit, group] = complete
        counts = Counter(colours[s["string_id"]] for s in rows if s["string_id"] in colours)
        if complete and counts:
            dominant_colour, count = counts.most_common(1)[0]
            if (count >= 2 and count * 2 > len(rows)
                    and sum(value == count for value in counts.values()) == 1):
                complete_colour_groups[unit, dominant_colour].add(group)
    identities.update(d["inverter_id"] for d in notes)
    identities.update(d["inverter_id"] for d in symbols)
    identities.update(d["inverter_id"] for d in direct)
    devices = [d for d in notes if identities[d["inverter_id"]] == 1]
    updates = dict(_note_assignments(plan, topology, devices, verified_labels, issues)) if devices else {}
    links = {row["string_uid"]: row for row in topology["connection_observations"]}
    for device in direct:
        code = device["inverter_id"]
        if identities[code] != 1:
            continue
        devices.append(device)
        legend = "legend_strings" in device
        basis = "wiring_label_legend" if legend else "cad_inverter_configuration"
        for key in device["legend_strings" if legend else "cad_strings"]:
            row = links[key]
            if row["inverter_basis"] == "inverter_unresolved" and row["inverter_id"] is None:
                updates[key] = dict(row, inverter_id=code, inverter_status="confirmed",
                                    inverter_basis=basis, inverter_source_ref=device["source_refs"][1 if legend else 0])
            elif row["inverter_id"] and row["inverter_id"] != code:
                issues.append(dict(type="original_access_conflict", field="inverter_id", string_id=row["string_id"],
                                   source_ref=row["source_ref"], source_refs=device["source_refs"],
                                   observed_value=code, claimed_value=row["inverter_id"],
                                   description="组串编号与原图逆变器标注不一致。"))
    if symbols:
        symbols = [d for d in symbols if identities[d["inverter_id"]] == 1]
        updates.update(_symbol_assignments(topology, symbols, verified_labels, issues))
        devices.extend(symbols)
    for marker in typed:
        code, wire, overview = marker["group"], marker["wiring"], marker["reference"]
        if identities[code] != 1:
            continue
        locations = [{**refs[uid], "unit_id": uid, "coordinate_frame": "pdf_display_pt", "bbox": bbox}
                     for uid, bbox in zip((wire, overview, wire), [*marker["boxes"], marker["legend_bbox"]])]
        devices.append(dict(inverter_id=code, source_refs=locations))
        members = [s for s in groups[wire, code]
                   if not (s["string_id"] == s.get("label_text")
                           and s["string_id"] in marker.get("duplicate_labels", []))]
        counts = Counter(colours[s["string_id"]] for s in members if s["string_id"] in colours)
        for s in members:
            key, sid = s["string_uid"], s["string_id"]
            row = links[key]
            if row["inverter_status"] == "confirmed":
                if row["inverter_id"] != code:
                    issues.append(dict(type="original_access_conflict", field="inverter_id", string_id=sid,
                                       source_ref=s["source_ref"], source_refs=[s["source_ref"], *locations],
                                       claimed_value=row["inverter_id"], observed_value=code,
                                       description="接线图串标和跨页逆变器框号与已有设备归属冲突。"))
                continue
            if row["inverter_id"] is not None and row["inverter_id"] != code:
                continue
            if row["inverter_id"] is None and row["inverter_basis"] != "inverter_unresolved":
                continue
            # A cable colour can veto an outlier. It never identifies a device on its own.
            colour = colours.get(sid)
            count = counts[colour] if colour is not None else 0
            if s["membership_reverse_status"] == "supported" and count >= 2 and count * 2 > len(members):
                updates[key] = dict(row, inverter_id=code, inverter_status="confirmed",
                                    inverter_basis="cross_page_inverter_legend", inverter_source_ref=locations[0])
            elif (s["membership_reverse_status"] == "supported"
                    and group_complete.get((wire, code))
                    and colour is not None
                    and complete_colour_groups.get((wire, colour), set()) - {code}):
                updates[key] = dict(row, inverter_id=code, inverter_status="confirmed",
                                    inverter_basis="cross_page_inverter_legend", inverter_source_ref=locations[0],
                                    inverter_basis_detail="complete_label_group_shared_colour")
            else:
                updates[key] = dict(row, inverter_candidate=code)
    if not devices:
        return topology
    connections = [updates.get(row["string_uid"], row) for row in topology["connection_observations"]]
    strings = []
    for s in topology["strings"]:
        update = updates.get(s["string_uid"])
        if update and update["inverter_status"] == "confirmed":
            evidence = dict(s["evidence_status"], inverter_id="confirmed")
            if update.get("mppt_status") == "confirmed":
                evidence["mppt"] = "confirmed"
            s = dict(s, evidence_status=evidence)
        strings.append(s)
    summary = dict(topology["summary"], strings_with_inverter=sum(r["inverter_id"] is not None for r in connections))
    summary["strings_with_mppt"] = sum(r["mppt"] is not None for r in connections)
    resolved = {(r["string_id"], r["route_id"]) for r in updates.values()
                if "partition" in r and r["inverter_status"] == "confirmed"}
    if resolved:
        topology = dict(topology, unresolved=[
            i for i in topology["unresolved"] if i.get("reason") != "duplicate_label"
            or (i["string_id"], i["route_id"]) not in resolved
        ])
    return dict(topology, strings=strings, connection_observations=connections, summary=summary,
                system_inverters=devices)
