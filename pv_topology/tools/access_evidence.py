"""Recover occupied positions in a PDF access table without resolving disputed labels."""
from collections import Counter, defaultdict
from hashlib import sha256

from pv_topology.contracts.association_drawing import drawing_rows

from .inverter_evidence import _read_page


def access_tables(snapshot):
    """Index only access diagrams with a missing order, using accepted terminal anchors."""
    topology = snapshot.topology
    relations = topology["relations"]
    rows, _, _ = drawing_rows(snapshot, {})
    evidence = {r["uid"]: r for r in snapshot.evidence["evidence"]}
    pages = {u["uid"] for u in snapshot.evidence["units"] if u.get("kind") == "pdf_page"}
    parents = {e["source_uid"]: e["target"]["target_uid"] for e in relations["mppt_inverters"]
               if e["target"]["status"] == "confirmed"}
    tracks = {e["source_uid"]: e["target"]["target_uid"] for e in relations["terminal_mppts"]
              if e["target"]["status"] == "confirmed"}
    by_inv = defaultdict(list)
    for port in topology["terminals"]:
        by_inv[parents.get(tracks.get(port["uid"]))].append(port)
    for inv in topology["inverters"]:
        key = inv["uid"]
        if (inv.get("access_diagram", {}).get("status") != "present" or not by_inv[key]
                or all(r["connection_order"] for r in rows[key].values())):
            continue
        ports = {}
        for port in by_inv[key]:
            code = port["original_code"]
            if not code or not code.isdecimal() or port["usage_status"] not in {"used", "unused"}:
                break
            number = int(code)
            if number in ports:
                break
            anchors = [evidence[e] for e in port["evidence_uids"] if evidence[e]["unit_uid"] in pages
                       and evidence[e].get("bbox")]
            if not anchors:
                break
            ports[number] = (port, anchors)
        else:
            if (sorted(ports) != list(range(1, len(ports)+1))
                    or sum(p["usage_status"] == "used" for p, _ in ports.values()) != len(rows[key])):
                continue
            ordered = [ports[n] for n in sorted(ports)]
            units = set.intersection(*({a["unit_uid"] for a in refs} for _, refs in ordered))
            if len(units) == 1:
                yield key, units.pop(), ordered, rows[key]


def _marker(words, code, refs):
    boxes = {tuple(ref["bbox"]): ref["uid"] for ref in refs}
    matches = [(box, boxes[tuple(box)]) for text, box in words if text == code and tuple(box) in boxes]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous original terminal")
    box, ref = matches[0]
    x = (box.x0 + box.x1) / 2
    y = (box.y0 + box.y1) / 2
    headers = [r for text, r in words if text.lower() in {"mppt端子编号", "端子编号", "terminal"}
               and r.x1 < x and r.y0 < y < r.y1]
    if len(headers) != 1:
        raise ValueError("Missing or ambiguous terminal row")
    labels = [r for text, r in words if text.lower() in {"组串编号", "string"}
              and headers[0].x0 < (r.x0+r.x1)/2 < headers[0].x1 and y < r.y0 < y+3*box.height]
    if len(labels) != 1:
        raise ValueError("Missing or ambiguous string row")
    cy = (labels[0].y0 + labels[0].y1) / 2
    marks = [(i, text) for i, (text, r) in enumerate(words)
             if r.y0 < cy < r.y1 and abs((r.x0+r.x1)/2-x) < box.height]
    if len(marks) != 1:
        raise ValueError("Missing or ambiguous original string marker")
    return (headers[0].y0, x), ref, marks[0]


def _paired_labels(snapshot, files, pair, table_uid):
    """Re-read both labels in distinct wiring views, including their MPPT and count."""
    import pymupdf
    from pv_topology.extract.glyph.recognition import original_labels
    from pv_topology.extract.sources import pdf_page

    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    refs = {e["uid"]: e for e in snapshot.evidence["evidence"]}
    strings = {s["uid"]: s for s in snapshot.topology["strings"]}
    series = {r["string_uid"]: r for r in snapshot.topology["relations"]["series"]}
    anchors: dict[str, dict[str, str]] = defaultdict(dict)
    for sid in pair:
        path = series[sid]
        if path.get("membership_reverse_status") != "supported" or path.get("label_binding_status") != "supported":
            return []
        for key in strings[sid]["evidence_uids"]:
            ref = refs[key]
            if ref.get("seqnos") and ref["unit_uid"] != table_uid:
                anchors[ref["unit_uid"]][key] = sid
    if len(anchors) < 2:
        return []
    proof = []
    views = set()
    for unit in snapshot.evidence["units"]:
        uid = unit["uid"]
        if uid not in anchors or unit["kind"] != "pdf_page":
            continue
        digest = sources[unit["source_uid"]]
        if digest not in files:
            raise ValueError("Original PDF digest mismatch")
        with pymupdf.open(stream=files[digest], filetype="pdf") as doc:
            labels = list(original_labels(pdf_page(doc[unit["page"]-1], True)))
        boxes = []
        for sid, row in pair.items():
            hits = [item for item in labels if item["code"] == row["original_code"]]
            if len(hits) != 1:
                return []
            label, = hits
            matches = [k for k, owner in anchors[uid].items() if owner == sid
                       and refs[k]["seqnos"] == label["seqnos"] and refs[k]["bbox"] == label["bbox"]]
            if (len(matches) != 1 or label.get("mppt") != f"MPPT{row['drawing_mppt_no']}"
                    or label["count"] != len(series[sid]["module_uids"])):
                return []
            proof.extend(matches)
            boxes.append(tuple(label["bbox"]))
        views.add(tuple(boxes))
    return sorted(proof) if len(views) >= 2 else []


def _paired_orders(snapshot, files, rows, links, tracks, occupied, locator, refs):
    """Infer ranks only for an isolated duplicate spanning two single-input MPPTs."""
    pair = {sid: row for sid, row in rows.items() if links[sid]["terminal"]["status"] == "unresolved"}
    if len(pair) != 2 or len({row["drawing_mppt_no"] for row in pair.values()}) != 2:
        return []
    numbers = Counter(r["drawing_string_no"] for r in rows.values())
    printed = Counter(n for _, n, _ in occupied.values())
    missing, repeated = list((numbers - printed).elements()), list((printed - numbers).elements())
    if (None in numbers or max(numbers.values()) != 1 or len(missing) != 1 or len(repeated) != 1
            or printed[repeated[0]] != 2 or {r["drawing_string_no"] for r in pair.values()} != set(missing + repeated)):
        return []
    pending = []
    for sid, row in rows.items():
        link = links[sid]
        if sid not in pair:
            port = link["terminal"]["target_uid"]
            if port not in occupied or occupied[port][1] != row["drawing_string_no"]:
                return []
            continue
        track = link["mppt"]["target_uid"]
        ports = [p for p in occupied if tracks[p] == track]
        if (link["mppt"]["status"] != "confirmed" or link["inverter"]["status"] != "confirmed"
                or row["membership_status"] != "confirmed" or row["label_status"] != "observed"
                or "connection_order" in link or len(ports) != 1 or link["terminal"].get("candidates") != ports):
            return []
        rank, mark, index = occupied[ports[0]]
        if mark != repeated[0] or any(r["connection_order"] == rank for r in rows.values()):
            return []
        pending.append(dict(string_uid=sid, number=rank, marker_word=index, printed_number=mark,
                            unit_uid=locator["unit_uid"], marker_words=locator["marker_words"],
                            inference="cross_page_mppt",
                            basis=f"接入表重号 {mark}，缺号 {missing[0]}。多页原图串标、块数与 MPPT 一致，"
                                  f"MPPT{row['drawing_mppt_no']} 仅一个已用端子，推断接入顺序为 {rank}。"))
    if pending[0]["number"] == pending[1]["number"]:
        return []
    proof = _paired_labels(snapshot, files, pair, locator["unit_uid"])
    return [dict(item, evidence_uids=sorted(refs + proof)) for item in pending] if proof else []


def verify_access(snapshot, originals, locators):
    if not isinstance(locators, list):
        raise ValueError("Expected PDF access locators")
    if not locators:
        return []
    tables = {(key, unit): (ports, rows) for key, unit, ports, rows in access_tables(snapshot)}
    relations = snapshot.topology["relations"]
    links = {e["string_uid"]: e for e in relations["string_connections"]}
    tracks = {e["source_uid"]: e["target"]["target_uid"] for e in relations["terminal_mppts"]
              if e["target"]["status"] == "confirmed"}
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    units = {u["uid"]: u for u in snapshot.evidence["units"]}
    files = {sha256(data).hexdigest(): data for data in originals.values()}
    pages, orders = {}, []
    for locator in locators:
        if not isinstance(locator, dict) or locator.keys() != {"inverter_uid", "unit_uid", "marker_words"}:
            raise ValueError("Expected only access table locators")
        key, uid, indices = locator["inverter_uid"], locator["unit_uid"], locator["marker_words"]
        if (not isinstance(key, str) or not isinstance(uid, str) or (key, uid) not in tables
                or not isinstance(indices, list) or any(type(i) is not int for i in indices)):
            raise ValueError("Unknown, repeated or invalid access table")
        ports, rows = tables.pop((key, uid))
        if uid not in pages:
            unit = units[uid]
            digest = sources[unit["source_uid"]]
            if digest not in files:
                raise ValueError("Original PDF digest mismatch")
            pages[uid], _ = _read_page(files[digest], unit["page"])
        cells = [_marker(pages[uid], port["original_code"], [r for r in refs if r["unit_uid"] == uid])
                 for port, refs in ports]
        if (indices != [i for _, _, (i, _) in cells] or len(set(indices)) != len(cells)
                or [p for p, _, _ in cells] != sorted(p for p, _, _ in cells)):
            raise ValueError(f"access {key}: Expected complete physical terminal order, including idle markers")
        occupied: dict[str, tuple[int, int, int]] = {}
        for (port, _), (_, _, (index, text)) in zip(ports, cells, strict=True):
            if port["usage_status"] == "unused" and text == "/":
                continue
            if port["usage_status"] != "used" or not text.isdecimal() or int(text) == 0:
                raise ValueError("Terminal occupancy contradicts PDF")
            occupied[port["uid"]] = len(occupied)+1, int(text), index
        counts = Counter(n for _, n, _ in occupied.values())
        refs = sorted(ref for _, ref, _ in cells)
        seen = set()
        reserved = {row["connection_order"]: sid for sid, row in rows.items() if row["connection_order"]}
        for sid, row in rows.items():
            link = links[sid]
            terminal = link["terminal"]
            if terminal["status"] != "confirmed":
                continue
            port = terminal["target_uid"]
            if (port not in occupied or port in seen or link["mppt"]["status"] != "confirmed"
                    or tracks[port] != link["mppt"]["target_uid"]):
                raise ValueError("Conflicting terminal ownership")
            seen.add(port)
            rank, printed, index = occupied[port]
            if (row["connection_order"] and row["connection_order"] != rank) or reserved.get(rank, sid) != sid:
                raise ValueError("Physical order contradicts accepted order")
            if ("connection_order" in link or counts[printed] != 1 or row["drawing_string_no"] != printed
                    or row["label_status"] != "observed" or terminal["basis"] != "access_table"
                    or not terminal["evidence_uids"] or row["membership_status"] != "confirmed"):
                continue
            orders.append(dict(string_uid=sid, number=rank, evidence_uids=refs, unit_uid=uid,
                               marker_words=indices, marker_word=index,
                               basis=f"原图端子逐位核对，跳过 /，重号仅计占位。组串标记 {printed} 位于第 {rank} 个接入位置"))
        if len(seen) == len(rows) - 2 and len(counts) == len(occupied) - 1:
            orders.extend(_paired_orders(snapshot, files, rows, links, tracks, occupied, locator, refs))
    return sorted(orders, key=lambda o: (o["unit_uid"], o["number"], o["string_uid"]))
