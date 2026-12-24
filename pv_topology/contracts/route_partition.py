"""Reconcile duplicate printed prefixes only in two independently separated wiring zones."""
from collections import Counter, defaultdict


def partition_links(snapshot, partition):
    """Return inferred parents and local numbers, or no inference for the entire pair."""
    topology = snapshot.topology
    frames = partition["frames"]
    if len(frames) != 2:
        return {}
    evidence = {r["uid"]: r for r in snapshot.evidence["evidence"]}
    parents = {inv["uid"]: inv for inv in topology["inverters"] if inv["uid"] in frames}
    if len(parents) != 2:
        return {}
    codes = {inv["original_code"]: key for key, inv in parents.items()}
    units = {u["uid"]: u for u in snapshot.evidence["units"]}
    unit_pairs = set()
    centers = {}
    for key, inv in parents.items():
        frame = frames[key]
        if inv["access_diagram"]["status"] != "absent" or not set(frame.values()) <= set(inv["evidence_uids"]):
            return {}
        ref = evidence[frame["wiring"]]
        unit_pairs.add((ref["unit_uid"], evidence[frame["overview"]]["unit_uid"]))
        x, y, u, v = ref["bbox"]
        centers[key] = ((x+u)/2, (y+v)/2)
    if len(unit_pairs) != 1 or len(codes) != 2:
        return {}
    (wire, overview), = unit_pairs
    if (units[wire]["decision"] != "extract" or units[overview]["decision"] != "reference"
            or units[wire]["source_uid"] != units[overview]["source_uid"] or units[wire]["page"] == units[overview]["page"]):
        return {}
    a, b = centers.values()
    axis = max((0, 1), key=lambda j: abs(a[j] - b[j]))
    split = (a[axis] + b[axis]) / 2
    if a[axis] == b[axis]:
        return {}
    low, high = sorted(centers, key=lambda key: centers[key][axis])
    links = {r["string_uid"]: r for r in topology["relations"]["string_connections"]}
    series = {r["string_uid"]: r for r in topology["relations"]["series"]}
    duplicates = {r["target_uid"] for r in snapshot.issues["issues"] if r["type"] == "duplicate_label"}
    inferred = {}
    anchors: Counter[str] = Counter()
    colors = defaultdict(set)
    ranks: dict[str, set[int]] = defaultdict(set)
    repeated = defaultdict(set)
    seen = set()
    for string in topology["strings"]:
        sid = string["uid"]
        link = links[sid]
        parent = link["inverter"]
        prefix, _, suffix = (string["original_code"] or "").rpartition("-")
        if prefix not in codes:
            if parent["target_uid"] in frames or set(parent.get("candidates", [])) & frames.keys():
                return {}
            continue
        route = partition["routes"].get(sid)
        path = series[sid]
        if (not route or not suffix.isdecimal() or str(int(suffix)) != suffix
                or path["membership"]["status"] != "confirmed" or path.get("membership_reverse_status") != "supported"
                or path.get("label_binding_status") != "supported" or link.get("connection_order")
                or any(link[k]["status"] == "confirmed" for k in ("mppt", "terminal"))):
            return {}
        ref = route["uid"]
        if ref not in string["evidence_uids"] or evidence[ref]["unit_uid"] != wire or ref in seen:
            return {}
        seen.add(ref)
        box = route["bbox"]
        x, y, u, v = evidence[ref]["bbox"]
        if not (x <= box[0] < box[2] <= u and y <= box[1] < box[3] <= v):
            return {}
        if box[axis+2] < split:
            key = low
        elif box[axis] > split:
            key = high
        else:
            return {}
        number = int(suffix)
        if number in ranks[key]:
            return {}
        ranks[key].add(number)
        colors[key].add(tuple(route["stroke"]))
        if sid in duplicates:
            if (parent["status"] != "unresolved" or parent["target_uid"] or parent.get("candidates")
                    or parent["observed_code"]):
                return {}
            repeated[string["original_code"]].add(key)
            inferred[sid] = (key, number)
        elif (parent["status"] == "confirmed" and parent["basis"] == "cross_page_inverter_legend"
              and parent["target_uid"] == codes[prefix] == key):
            anchors[key] += 1
        else:
            return {}
    if (not repeated or any(keys != frames.keys() for keys in repeated.values())
            or len(seen) != len(partition["routes"]) or colors[low] == colors[high]):
        return {}
    for key in frames:
        if anchors[key] < 2 or len(colors[key]) != 1 or ranks[key] != set(range(1, len(ranks[key])+1)):
            return {}
    return inferred


def verified_partition_links(snapshot, partition):
    """Require citations for both frames and every routed string, including the anchors."""
    resolved = partition_links(snapshot, partition)
    if not resolved:
        return {}
    required = {ref for frame in partition["frames"].values() for ref in frame.values()}
    for string in snapshot.topology["strings"]:
        if string["uid"] in partition["routes"]:
            required.update(string["evidence_uids"])
    return resolved if required <= set(partition["evidence_uids"]) else {}
