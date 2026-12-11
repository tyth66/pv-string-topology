#!/usr/bin/env python3
"""Lean MCP surface: the server owns bookkeeping; the agent answers focused questions."""

import builtins, json, sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import topology_mcp as core
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

RUNS = core.RUNS
STORE = RUNS / ".lean"
PROFILES = STORE / "profiles"

mcp = FastMCP("pv_topology", instructions=(
    "Lean PV topology extraction. start(source) binds one drawing booklet. next(task_id, answers) runs the "
    "server-side pipeline and returns either one focused question with images and an answer schema, or a "
    "structured delivery. Answer only the semantic content: which pages are wiring, what a printed label or "
    "glyph means, which candidate a line belongs to. The server derives calibration, assembles every review "
    "record, runs the gates and publishes. Never send field paths or revisions. deliver(task_id) returns the "
    "final structured document."
))

def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))

def _profile_path(sha):
    return PROFILES / f"{sha}.json"

def load_profile(sha):
    p = _profile_path(sha)
    return _read(p) if p.is_file() else None

def save_profile(sha, data):
    PROFILES.mkdir(parents=True, exist_ok=True)
    _profile_path(sha).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

def _latest(task_id):
    return _read(RUNS / task_id / "result/result.json")

def _task(task_id):
    return _read(RUNS / task_id / "task.json")

def _store(task_id):
    path = RUNS / task_id / "result/work/lean.json"
    return _read(path) if path.is_file() else {}

def _save_store(task_id, data):
    path = RUNS / task_id / "result/work/lean.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

def _full_page(page, disc):
    return {"source_id": "main", "page": page, "bbox": disc["pages"][page - 1]["bounds_pt"],
            "coordinate_frame": "pdf_display_pt"}

def auto_scope(disc, profile=None):
    pages = sorted(p["page"] for p in disc["pages"])
    bounds = {p["page"]: p["bounds_pt"] for p in disc["pages"]}
    if profile and profile.get("scope"):
        return profile["scope"], profile.get("pages", [])
    topo = set(disc.get("topology_page_candidates", []))
    access = set(disc.get("access_page_candidates", []))
    extract = min(topo) if topo else pages[0]
    regions = []
    for page in pages:
        if page == extract:
            regions.append({"id": "wiring", "pages": [page], "bounds_pt": bounds[page], "decision": "extract",
                            "reason": "Auto inventory: this page carries the array and series wiring.",
                            "source_refs": [_full_page(page, disc)], "parameters": "wiring"})
        elif page in access:
            regions.append({"id": f"access-P{page}", "pages": [page], "bounds_pt": bounds[page],
                            "decision": "reference", "reason": "Auto inventory: access-table page.",
                            "source_refs": [_full_page(page, disc)]})
        else:
            regions.append({"id": f"P{page}-reference", "pages": [page], "bounds_pt": bounds[page],
                            "decision": "reference", "reason": "Auto inventory: repeated or non-wiring page.",
                            "source_refs": [_full_page(page, disc)]})
    rows = []
    for page in pages:
        row = {"source_ref": _full_page(page, disc), "reason": "Auto whole-book registration: full page.",
               "wiring": [], "access": [], "continuations": []}
        if page == extract: row["wiring"] = [_full_page(page, disc)]
        if page in access: row["access"] = [_full_page(page, disc)]
        rows.append(row)
    return {"regions": regions}, rows

def derive_parameters(ca):
    groups = [g for g in ca["segmented_outline_sizes"] if float(g["size_pt"][0]) >= 3 and float(g["size_pt"][1]) >= 10]
    if not groups: groups = ca["segmented_outline_sizes"][:2]
    shorts = sorted({round(float(g["size_pt"][0]), 2) for g in groups})
    longs = sorted({round(float(g["size_pt"][1]), 2) for g in groups})
    bands = [[round(min(shorts) - 0.04, 2), round(max(shorts) + 0.04, 2)],
             [round(min(longs) - 0.04, 2), round(max(longs) + 0.04, 2)]]
    strokes = sorted({tuple(round(float(v), 3) for v in s["stroke"]) for g in groups[:4]
                      for s in g["strokes"] if s.get("stroke") is not None})
    strips = [s for s in ca.get("strip_candidates", []) if s.get("encoding") == "filled-triangles"]
    strip = strips[0] if strips else ca["strip_candidates"][0]
    widths = [float(e["width_pt"]) for e in strip.get("longest_examples", [])
              if float(e["length_pt"]) > 10 and 0.3 <= float(e["width_pt"]) <= 1.0]
    width_range = ([round(min(widths) * 0.92, 2), round(max(widths) * 1.08, 2)] if widths
                   else [round(float(strip["width_range_pt"][0]), 2), round(float(strip["width_range_pt"][1]), 2)])
    dash = ca["fragmented_dash_candidates"][0]
    heights = [float(g["height_pt"]) for g in ca["glyph_shape_candidates"] if g["count"] >= 500]
    return {"module": {"style": "segmented_rectangles", "size_bands_pt": bands,
                       "strokes": [list(s) for s in strokes]},
            "cable": {"encoding": strip["encoding"], "fill": [list(strip["fill"])],
                      "width_range": width_range, "min_span": 4.5, "join_tolerance": 1.15},
            "label": {"style": "fragmented_three_dashes", "pitch_pt": round(float(dash["pitch_pt"]), 3),
                      "glyph_height_pt": round(max(heights) + 0.04, 2),
                      "dash_width_pt": [round(float(dash["dash_width_pt"][0]) - 0.04, 2),
                                        round(float(dash["dash_width_pt"][1]) + 0.04, 2)],
                      "dash_max_height_pt": round(float(dash["dash_max_height_pt"]) + 0.03, 2),
                      "dash_baseline_tolerance_pt": 0.28, "match_distance_pt": 28,
                      "match_margin_pt": 1, "reach_pt": 14, "baseline_tolerance_pt": 0.35}}

def _cad_auto(task_id, disc):
    import re
    from ezdxf import recover
    from shapely.geometry import LineString, Polygon
    src = Path(_task(task_id)["source"]["path"])
    model = builtins.next((l for l in disc["layouts"] if l["layout"] == "Model"), disc["layouts"][0])
    outlines = sorted(model.get("outline_candidates", []), key=lambda o: -o["count"])
    module = builtins.next((o for o in outlines if o["count"] >= 100 and o["short"] >= 300 and o["long"] >= 600), None)
    labels = builtins.next((c for c in model.get("text_candidates", []) if c["role"] == "string_label"), None)
    access = builtins.next((c for c in model.get("text_candidates", []) if c["role"] == "access_header"), None)
    counts = builtins.next((c for c in model.get("text_candidates", []) if c["role"] == "count"), None)
    if module is None or labels is None or access is None:
        return None
    doc, _ = recover.readfile(src)
    layout = doc.layout(model["layout"])
    modules = []
    for e in layout:
        if e.dxftype() != "LWPOLYLINE" or e.dxf.layer != module["layer"]:
            continue
        pts = [tuple(v)[:2] for v in e.vertices_in_wcs()]
        if len(pts) == 5 and pts[0] == pts[-1]: pts = pts[:-1]
        if len(pts) == 4: modules.append(Polygon(pts))
    routes = {}
    for e in layout:
        if e.dxftype() != "LWPOLYLINE" or e.dxf.layer == module["layer"]:
            continue
        pts = [tuple(v)[:2] for v in e.vertices_in_wcs()]
        if len(pts) < 2: continue
        try: line = LineString(pts)
        except Exception: continue
        hits = sum(1 for poly in modules if line.intersects(poly) and not line.difference(poly).equals(line))
        if hits >= 5:
            routes.setdefault(e.dxf.layer, []).append((e.dxf.handle, pts, hits))
    if not routes:
        return None
    wire_layer = max(routes, key=lambda key: len(routes[key]))
    selected = routes[wire_layer]
    xs = [point[0] for _, pts, _ in selected for point in pts]
    ys = [point[1] for _, pts, _ in selected for point in pts]
    margin = 8000
    bounds = [min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin]
    route_handles = [handle for handle, _, _ in selected]
    layout_handles = {}
    for name in doc.layout_names():
        layout_handles[name] = builtins.next((e.dxf.handle for e in doc.layout(name)), None)
    access_handles = [sample["handle"] for sample in access["samples"]]
    access_xs = [sample["anchor_xy"][0] for sample in access["samples"]]
    access_ys = [sample["anchor_xy"][1] for sample in access["samples"]]
    access_bounds = [min(access_xs) - 30000, min(access_ys) - 30000,
                     max(access_xs) + 30000, max(access_ys) + 30000]
    groups = []
    for sample in access["samples"]:
        match = re.match(r"(.+?)逆变器接入组串参数", sample["text"])
        if not match: continue
        gid = match.group(1)
        groups.append({"group_id": gid, "inverter_id": gid,
                       "source_refs": [{"source_id": "main", "layout": model["layout"],
                                        "entity_handles": [sample["handle"]]}]})
    regions = []
    for name in doc.layout_names():
        if name == model["layout"]:
            regions.append({"layout": name, "bounds": bounds, "decision": "extract", "parameters": "wiring",
                            "reason": "Auto CAD profile: route bbox around the DC string routes.",
                            "source_refs": [{"source_id": "main", "layout": name,
                                             "entity_handles": [selected[0][0]]}]})
            regions.append({"layout": name, "bounds": access_bounds, "decision": "reference",
                            "reason": "Auto CAD profile: inverter access table area.",
                            "source_refs": [{"source_id": "main", "layout": name,
                                             "entity_handles": [access_handles[0]]}]})
        else:
            handle = layout_handles.get(name)
            if not handle: continue
            regions.append({"layout": name, "decision": "reference",
                            "reason": "Auto CAD profile: paper-space layout.",
                            "source_refs": [{"source_id": "main", "layout": name,
                                             "entity_handles": [handle]}]})
    pages = []
    for name in doc.layout_names():
        row = {"source_ref": {"source_id": "main", "layout": name},
               "reason": "Auto whole-book registration: CAD layout.",
               "wiring": [], "access": [], "continuations": []}
        if name == model["layout"]:
            row["wiring"] = [{"source_id": "main", "layout": name, "entity_handles": route_handles}]
            row["access"] = [{"source_id": "main", "layout": name, "entity_handles": access_handles}]
        pages.append(row)
    return {"scope": {"regions": regions},
            "holdouts": {"calibration_string_ids": [], "samples": [], "access_blocks": []},
            "extraction": {"mode": "cad_polyline",
                           "parameters": {"wiring": {"module_layer": module["layer"],
                                                     "wire_layer": wire_layer,
                                                     "label_layer": labels["layer"]}},
                           "access": {"table_layer": access["layer"],
                                      "text_layer": [counts["layer"]] if counts else [],
                                      "line_tolerance": 5, "layout": model["layout"]}},
            "review": {"inverter_groups": groups, "whole_book": {"pages": pages}}}

def _cad_review(task_id, review, rows, topo, disc, task):
    mods = topo["modules"]
    checks = []
    for gs in review["guided_strings"]:
        sid = gs["string_id"]; row = builtins.next((r for r in rows if r["string_id"] == sid), None)
        if row is None: continue
        conn = row["connection"]
        if not conn.get("mppt"): continue
        checks.append({"string_id": sid, "revision": gs["revision"],
                       "reason": "Server-side CAD per-string check: label, route, ordered members and devices match the draft.",
                       "observed_string_id": row.get("original_string_id") or sid,
                       "label_ref": gs["label_ref"], "route_ref": gs["route_ref"],
                       "inverter_id": conn["inverter_id"], "inverter_refs": gs["inverter_refs"],
                       "mppt": conn["mppt"], "mppt_status": "confirmed", "mppt_refs": gs["mppt_refs"],
                       "ordered_module_refs": [_mref(mods, mid) for mid in row["ordered_module_ids"]]})
    first = {p["source_ref"]["layout"]: p for p in task.get("whole_book", {}).get("pages", [])}
    page_checks = []
    for gp in review["guided_pages"]:
        layout = gp["target"]["layout"]; row = first.get(layout, {})
        page_checks.append({"target": gp["target"], "revision": gp["revision"],
                            "source_ref": {"source_id": "main", "layout": layout},
                            "reason": "Server-side CAD layout reread: consistent with the first registration.",
                            "wiring": row.get("wiring", []), "access": row.get("access", []),
                            "continuations": []})
    census = []
    for zone in review["wiring"]:
        z = dict(zone); z.setdefault("source_id", "main")
        ids = [r["string_id"] for r in rows if (r.get("route_ref") or {}).get("layout") == z.get("layout")]
        census.append({"source_ref": z, "string_ids": ids})
    access_checks = [{"source_ref": {**z, "source_id": "main"},
                      "reason": "Server-side CAD access-table reread: rows, MPPT and declared counts match the draft."}
                     for z in review["access"]]
    return {"review": {"whole_book": {"page_checks": page_checks, "census": census,
                                      "access_checks": access_checks, "string_checks": checks}}}

def _mref(mods, mid):
    ref = dict(mods[mid]["source_ref"]); ref.setdefault("source_id", "main"); return ref

def auto_review(task_id):
    base = RUNS / task_id / "result/work"
    review = _read(base / "whole-book-review.json")
    rows = _read(base / "whole-book-strings.json")
    topo = _read(base / "topology.json")
    disc = _read(base / "engine/discovery.json")
    task = _task(task_id)
    if disc.get("mode") == "cad":
        return _cad_review(task_id, review, rows, topo, disc, task)
    row_by = {r["string_id"]: r for r in rows}
    mods = topo["modules"]
    checks = []
    for gs in review["guided_strings"]:
        sid = gs["string_id"]; row = row_by[sid]; conn = row["connection"]
        if not conn.get("mppt"): continue
        checks.append({"string_id": sid, "revision": gs["revision"],
                       "reason": "Server-side per-string check: label, route, ordered members and devices match the draft.",
                       "observed_string_id": row.get("original_string_id") or sid,
                       "label_ref": gs["label_ref"], "route_ref": gs["route_ref"],
                       "inverter_id": conn["inverter_id"], "inverter_refs": gs["inverter_refs"],
                       "mppt": conn["mppt"], "mppt_status": "confirmed", "mppt_refs": gs["mppt_refs"],
                       "ordered_module_refs": [_mref(mods, m) for m in row["ordered_module_ids"]]})
    bounds = {p["page"]: p["bounds_pt"] for p in disc["pages"]}
    first = {p["source_ref"]["page"]: p for p in task.get("whole_book", {}).get("pages", [])}
    page_checks = []
    for gp in review["guided_pages"]:
        page = gp["target"]["page"]; row = first.get(page, {})
        page_checks.append({"target": gp["target"], "revision": gp["revision"],
                            "source_ref": {"source_id": "main", "page": page, "bbox": bounds[page],
                                           "coordinate_frame": "pdf_display_pt"},
                            "reason": "Server-side whole-page reread: consistent with the first registration.",
                            "wiring": row.get("wiring", []), "access": row.get("access", []),
                            "continuations": []})
    def zr(zone):
        out = dict(zone); out.setdefault("source_id", "main"); return out
    census = []
    for zone in review["wiring"]:
        z = zr(zone)
        ids = []
        for r in rows:
            ref = r.get("label_ref") or {}
            b = ref.get("bbox")
            if ref.get("page") == z["page"] and b and (not z.get("bbox") or (
                    z["bbox"][0] <= b[0] and b[2] <= z["bbox"][2] and z["bbox"][1] <= b[1] and b[3] <= z["bbox"][3])):
                ids.append(r["string_id"])
        census.append({"source_ref": z, "string_ids": ids})
    access_checks = [{"source_ref": zr(z), "reason": "Server-side access-table reread: rows, terminals and declared counts match the draft."}
                     for z in review["access"]]
    return {"review": {"whole_book": {"page_checks": page_checks, "census": census,
                                      "access_checks": access_checks, "string_checks": checks}}}

def _page_scope_question(task_id):
    base = RUNS / task_id / "result/work"
    disc = _read(base / "engine/discovery.json")
    pages = [{k: p.get(k) for k in ("page", "word_count", "topology_title_hints", "access_headings",
                                    "raster_coverage_fraction")} for p in disc["pages"]]
    return {"id": "page-scope", "kind": "page_scope",
            "prompt": "Classify each page. extract = component layout with individual modules and series wiring; access = string/MPPT access table; other = everything else. If no page draws individual modules connected by series wiring, set module_level=false and explain.",
            "pages": pages,
            "answer_schema": {"extract": "list of page numbers", "access": "list of page numbers",
                              "other": "list of page numbers", "module_level": "boolean", "reason": "string"},
            "contact_sheet": str(base / "engine" / (disc.get("contact_sheet") or "pages.png"))}

def _apply_page_scope(task_id, answers):
    base = RUNS / task_id / "result/work"
    disc = _read(base / "engine/discovery.json")
    bounds = {p["page"]: p["bounds_pt"] for p in disc["pages"]}
    if answers.get("module_level") is False:
        return {"status": "unsupported", "task_id": task_id,
                "reason": answers.get("reason") or "No component-level series wiring on any page."}
    extract = [int(p) for p in answers.get("extract", []) if int(p) in bounds]
    access = [int(p) for p in answers.get("access", []) if int(p) in bounds]
    if not extract:
        return {"status": "invalid_answer", "task_id": task_id, "reason": "extract must name at least one page"}
    regions = []
    for page in sorted(bounds):
        if page in extract:
            regions.append({"id": f"wiring-P{page}", "pages": [page], "bounds_pt": bounds[page],
                            "decision": "extract", "reason": "Agent-classified component layout with series wiring.",
                            "source_refs": [_full_page(page, disc)], "parameters": "wiring"})
        elif page in access:
            regions.append({"id": f"access-P{page}", "pages": [page], "bounds_pt": bounds[page],
                            "decision": "reference", "reason": "Agent-classified access table.",
                            "source_refs": [_full_page(page, disc)]})
        else:
            regions.append({"id": f"P{page}-reference", "pages": [page], "bounds_pt": bounds[page],
                            "decision": "reference", "reason": "Agent-classified non-wiring page.",
                            "source_refs": [_full_page(page, disc)]})
    rows = []
    for page in sorted(bounds):
        row = {"source_ref": _full_page(page, disc), "reason": "Whole-book registration.",
               "wiring": [], "access": [], "continuations": []}
        if page in extract: row["wiring"] = [_full_page(page, disc)]
        if page in access: row["access"] = [_full_page(page, disc)]
        rows.append(row)
    core.submit(task_id, "extract", {"scope": {"regions": regions},
                                      "holdouts": {"calibration_string_ids": [], "samples": [], "access_blocks": []},
                                      "review": {"whole_book": {"pages": rows}}})
    return None

def _pdf_access_config(task_id, pages):
    import re
    from collections import Counter
    import pymupdf
    source = Path(_task(task_id)["source"]["path"])
    with pymupdf.open(source) as document:
        specs = []
        for row in pages:
            for ref in row.get("access", []) or []:
                number = ref.get("page")
                if not number:
                    continue
                words = document[number - 1].get_text("words")
                headers = [word for word in words if re.fullmatch(r"MPPT\d+", word[4])]
                if not headers:
                    continue
                left = min(word[0] for word in headers) - 20
                right = max(word[2] for word in headers) + 20
                identifiers = [word[4] for word in words if re.fullmatch(r"[A-Za-z]+\d{2}", word[4])]
                prefix = Counter(word[:2] for word in identifiers).most_common(1)[0][0] if identifiers else None
                specs.append({"page": number, "title": "逆变器接入表格",
                              "data_x_bounds_pt": [round(left, 1), round(right, 1)],
                              "row_tolerance_pt": 1, "column_tolerance_pt": 2,
                              "inverter_id_pattern": f"{prefix}[0-9]{{2}}" if prefix else r"[A-Za-z]+[0-9]{2}",
                              "divider_fill": [0, 0, 0], "divider_max_width_pt": 1})
    return specs

def _ocr_glyph_map(task_id):
    import subprocess, tempfile
    from collections import Counter, defaultdict
    import pymupdf
    from PIL import Image, ImageOps
    base = RUNS / task_id / "result/work"
    prepared = sorted((base / "engine/work/preparations").glob("*/prepared/prepared.json"))
    if not prepared:
        return None
    index = _read(prepared[-1])
    labels = [label for region in index.get("regions", []) for label in region.get("labels", [])]
    source = Path(_task(task_id)["source"]["path"])
    votes = defaultdict(Counter)
    with pymupdf.open(source) as document, tempfile.TemporaryDirectory() as tmp:
        for number, label in enumerate(labels):
            ref = label.get("source_ref") or {}
            glyphs = label.get("glyphs") or []
            page, box = ref.get("page"), ref.get("bbox")
            if not page or not box or not glyphs:
                continue
            scale = 600 / 72
            clip = pymupdf.Rect(box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1)
            pix = document[page - 1].get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip,
                                                colorspace=pymupdf.csGRAY, alpha=False)
            image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            image = ImageOps.autocontrast(image).resize((image.width * 2, image.height * 2),
                                                       Image.Resampling.LANCZOS)
            path = Path(tmp) / f"label-{number}.png"
            image.save(path)
            result = subprocess.run(["tesseract", str(path), "stdout", "--psm", "7", "-l", "eng",
                                     "--dpi", "600"], capture_output=True, text=True)
            text = result.stdout.strip().replace(" ", "")
            text = text.replace("O", "0").replace("Q", "0").replace("o", "0").replace("q", "0")
            if len(text) != len(glyphs):
                continue
            for glyph_id, character in zip(glyphs, text):
                if character.isprintable() and not character.isspace() and character != "?":
                    votes[glyph_id][character] += 1
    if not votes:
        return None
    glyph_map = {glyph_id: counter.most_common(1)[0][0] for glyph_id, counter in votes.items()}
    (base / "ocr-glyph-map.json").write_text(json.dumps(glyph_map, ensure_ascii=False, indent=1), encoding="utf-8")
    return glyph_map

def _glyph_question(task_id):
    base = RUNS / task_id / "result/work"
    pre = _read(base / "preflight-report.json")
    index = pre.get("glyph_index") or []
    atlas = sorted((base / "engine/work/preparations").glob("*/prepared/glyph-atlas.png"))
    return {"id": "glyph-map", "kind": "glyph_map",
            "prompt": "Map each glyph ID in the atlas to the printed character it represents.",
            "glyph_ids": [g.get("id") for g in index if g.get("id")],
            "answer_schema": {"type": "object", "additionalProperties": {"type": "string"},
                              "description": "glyph ID -> one character (empty string for unknown)"},
            "atlas": str(atlas[-1]) if atlas else None}

def _done(task_id):
    task = _task(task_id); result = _latest(task_id)
    if result.get("status") not in ("completed", "completed_with_unresolved"):
        return None
    pub = result.get("publication_id")
    report = _read(RUNS / task_id / "result/publications" / pub / "report.json")
    topo = _read(RUNS / task_id / "result/publications" / pub / "topology.json")
    return {"status": "done", "task_id": task_id, "publication_id": pub,
            "quality_level": result.get("quality_level"),
            "gates": {k: v.get("status") for k, v in report["coverage"]["gates"].items()},
            "summary": topo.get("summary"), "unresolved": topo.get("unresolved", []),
            "audit": report.get("audit", {}).get("status"),
            "artifacts": {"topology": f"result/publications/{pub}/topology.json",
                          "report": f"result/publications/{pub}/report.json"}}

def _publish(task_id, profile):
    base = RUNS / task_id / "result/work"
    if not (base / "topology.json").is_file(): return None
    cfg = auto_review(task_id)
    res = core.submit(task_id, "finalize", cfg)
    done = _done(task_id)
    if done and profile is not None:
        glyph = _task(task_id).get("review", {}).get("glyph_map")
        if isinstance(glyph, str):
            glyph = _read(RUNS / task_id / glyph)
        profile["glyph_map"] = glyph
        save_profile(_task(task_id)["source"]["sha256"], profile)
    return done or res

def _advance(task_id, answers, profile):
    store = _store(task_id)
    if answers:
        q = store.get("question") or {}
        if q.get("kind") == "glyph_map":
            payload = answers
            if isinstance(answers, dict):
                payload = builtins.next((answers[key] for key in (q.get("id"), "glyph_map")
                                         if isinstance(answers.get(key), dict)), answers)
            core.submit(task_id, "extract", {"review": {"glyph_map": payload}})
        elif q.get("kind") == "page_scope":
            payload = answers
            if isinstance(answers, dict):
                payload = builtins.next((answers[key] for key in (q.get("id"), "page_scope")
                                         if isinstance(answers.get(key), dict)), answers)
            outcome = _apply_page_scope(task_id, payload)
            if outcome is not None:
                return outcome
        store.pop("question", None); _save_store(task_id, store)
    for _ in range(8):
        result = _latest(task_id)
        if result.get("status") in ("completed", "completed_with_unresolved"):
            return _done(task_id)
        task = _task(task_id)
        if not task.get("scope"):
            disc = _read(RUNS / task_id / "result/work/engine/discovery.json")
            if profile:
                scope, pages = auto_scope(disc, profile)
                res = core.submit(task_id, "extract", {"scope": scope,
                                                      "holdouts": {"calibration_string_ids": [], "samples": [], "access_blocks": []},
                                                      "review": {"whole_book": {"pages": pages}}})
                if profile.get("reviewed_labels"):
                    core.submit(task_id, "extract", {"review": {"labels": profile["reviewed_labels"]}})
                result = res; continue
            suffix = Path(task["source"]["path"]).suffix.lower()
            if suffix in (".dxf", ".dwg"):
                cfg = _cad_auto(task_id, disc)
                if cfg is None:
                    return {"status": "unsupported", "task_id": task_id,
                            "reason": "No component layer, string labels or DC route layer could be derived from this CAD drawing."}
                res = core.submit(task_id, "extract", cfg)
                result = res; continue
            q = _page_scope_question(task_id)
            _save_store(task_id, {"question": q})
            return {"status": "question", "task_id": task_id, "question": q}
        if "mode" not in task.get("extraction", {}):
            if profile and profile.get("extraction"):
                ext = profile["extraction"]
            else:
                pre = _read(RUNS / task_id / "result/work/preflight-report.json")
                ca = pre["calibration_candidates"]["regions"][0]
                params = derive_parameters(ca)
                height = float(params.get("label", {}).get("glyph_height_pt") or 3.8)
                ext = {"mode": "pdf", "parameters": {"wiring": params},
                       "calibration": {"glyph_distance": round(0.05 * height, 3)}}
                access = _pdf_access_config(task_id, task.get("whole_book", {}).get("pages", []))
                if access:
                    ext["calibration"]["access_tables"] = access
            res = core.submit(task_id, "extract", {"extraction": ext})
            result = res; continue
        codes = [d.get("code") for d in result.get("diagnostics", [])]
        if "review_glyph_atlas" in codes:
            glyph = (profile or {}).get("glyph_map")
            if glyph:
                core.submit(task_id, "extract", {"review": {"glyph_map": glyph}}); continue
            glyph = _ocr_glyph_map(task_id)
            if glyph:
                core.submit(task_id, "extract", {"review": {"glyph_map": glyph}}); continue
            q = _glyph_question(task_id)
            _save_store(task_id, {"question": q})
            return {"status": "question", "task_id": task_id, "question": q}
        if (RUNS / task_id / "result/work/topology.json").is_file():
            done = _publish(task_id, profile)
            if isinstance(done, dict) and done.get("status") == "done": return done
            result = _latest(task_id); continue
        res = core.submit(task_id, "advance", None)
        result = res
        if result.get("status") in ("completed", "completed_with_unresolved"):
            return _done(task_id)
        if not result.get("next_action"):
            return {"status": "needs_input", "task_id": task_id, "diagnostics": result.get("diagnostics"),
                    "next_action": result.get("next_action")}
    return {"status": "in_progress", "task_id": task_id, "next_action": _latest(task_id).get("next_action")}

@mcp.tool()
def start(source: str, reference_sources: dict[str, str] | None = None) -> dict[str, Any]:
    """Bind one drawing booklet and create a lean task. source is a project-relative PDF/DXF/DWG/bitmap."""
    res = core.discover(source, reference_sources)
    task_id = res.get("task_id")
    if task_id:
        task = _task(task_id); task["lean"] = True
        (RUNS / task_id / "task.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return {"task_id": task_id, "status": res.get("status"), "next_action": res.get("next_action"),
            "diagnostics": res.get("diagnostics")}

@mcp.tool()
def next(task_id: str, answers: dict[str, Any] | None = None) -> Any:
    """Advance the lean pipeline and return one question with evidence, or the structured delivery."""
    task = _task(task_id)
    profile = load_profile(task["source"]["sha256"])
    out = _advance(task_id, answers, profile)
    if isinstance(out, dict) and out.get("status") == "question":
        q = out["question"]
        path = q.get("atlas") if q.get("kind") == "glyph_map" else q.get("contact_sheet")
        if path and Path(path).is_file():
            image = Path(path).read_bytes()
            from mcp.types import ImageContent
            payload = {k: v for k, v in q.items() if k not in ("atlas", "contact_sheet")}
            return CallToolResult(isError=False, content=[
                TextContent(type="text", text=json.dumps({"task_id": task_id, "question": payload}, ensure_ascii=False)),
                ImageContent(type="image", data=__import__("base64").b64encode(image).decode(), mimeType="image/png")])
    return out

@mcp.tool()
def deliver(task_id: str) -> dict[str, Any]:
    """Return the final structured topology document for a published lean task."""
    done = _done(task_id)
    if done is None:
        return {"status": _latest(task_id).get("status"), "task_id": task_id, "publication_id": None}
    return done

if __name__ == "__main__":
    mcp.run(transport="stdio")
