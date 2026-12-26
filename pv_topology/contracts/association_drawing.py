"""Read only drawing-side facts, preserving gaps and the original identifiers."""
from collections import Counter, defaultdict
import re
import unicodedata

from .access_order import access_inverters, connection_orders
from .association_strings import membership_state
from .route_partition import verified_partition_links


def drawing_discrepancy(row, revision):
    """Bind a proposed correction to the drawing value, never to a device field."""
    field = revision.get("field")
    observed = revision.get("observed")
    if field == "original_code":
        if not isinstance(observed, str) or not observed.strip():
            return None
        observed = observed.strip()
    elif (field not in ("drawing_mppt_no", "connection_order", "drawing_string_no")
          or type(observed) is not int or observed <= 0):
        return None
    if field not in row and not (field == "drawing_mppt_no" and "declared_drawing_mppt_no" in row):
        return None
    extracted = row.get(field)
    if field == "drawing_mppt_no" and extracted is None:
        extracted = row.get("declared_drawing_mppt_no")
    if observed == extracted:
        return None
    return dict(field=field, extracted=extracted, observed=observed)


def _number(code, prefix):
    match = re.fullmatch(rf"(?:{prefix})?[-_ ]*0*([1-9]\d*)", (code or "").strip(), re.I)
    return int(match[1]) if match else None


def _key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or "").strip().upper())


def _label_status(string, label):
    if label is None:
        return "unknown"
    return "inferred" if string.get("label_status") == "inferred" else "observed"


def _string_number(code, inverter=None):
    """Read a local string number, using inverter context for compound codes."""
    number = _number(code, "S|PV|组串")
    if number is not None:
        return number
    if not inverter:
        return None
    text = _key(code)
    match = re.fullmatch(r"(.+?)(?:[-_]+|[-_]?(?:ZC|PV|S|组串)[-_]?)(\d+)", text)
    if not match or not int(match[2]):
        return None
    head, tail = match[1], int(match[2])
    inv_code = _key(inverter.get("original_code"))
    if head == inv_code:
        return tail
    numeric = re.fullmatch(r"N(\d+)", inv_code)
    prefix = re.fullmatch(r"N?(\d+)", head)
    if numeric and prefix and int(prefix[1]) == int(numeric[1]):
        return tail
    return None


def _drawing_code(string):
    if string.get("label_status") == "inferred":
        return (string.get("inferred_code") or string.get("code")
                or string.get("original_code"))
    return string.get("original_code")


def _confirmed(owner, field):
    judgment = owner.get(field)
    checks = owner.get("source_checks")
    return (judgment is not None and judgment.get("status") == "confirmed"
            and (checks is None or checks.get(field) == "supported"))


def _target(owner):
    return owner["target_uid"] if owner["status"] == "confirmed" else None


def _parents(relations, name, *, verified=False):
    if not verified:
        return {item["source_uid"]: _target(item["target"]) for item in relations[name]}
    return {item["source_uid"]: item["target"]["target_uid"] if _confirmed(item, "target") else None
            for item in relations[name]}


def verified_connection_orders(snapshot):
    links = {link["string_uid"]: link for link in snapshot.topology["relations"]["string_connections"]}
    return {sid: number for sid, number in connection_orders(snapshot).items()
            if sid in links and _confirmed(links[sid], "inverter")}


def _observations(snapshot, observations):
    known = {row["uid"] for row in snapshot.evidence["evidence"]}
    if observations.keys() - {"orders", "labels", "inverter_scopes", "string_scopes", "reviews", "inverter_models", "route_partitions"}:
        raise ValueError("Unknown association observation")
    for kind, findings in observations.items():
        if kind in ("reviews", "inverter_models"):
            continue
        for finding in findings:
            refs = finding["evidence_uids"]
            if not refs or not set(refs) <= known or not finding["basis"].strip():
                raise ValueError("Missing original drawing evidence")
    partitions: dict[str, tuple[str, int, list[str]]] = {}
    for proof in observations.get("route_partitions", []):
        resolved = verified_partition_links(snapshot, proof)
        if not resolved or partitions.keys() & resolved.keys():
            raise ValueError("Invalid or overlapping route partition")
        for sid, (key, number) in resolved.items():
            partitions[sid] = (key, number, proof["evidence_uids"])
    result = {"partitions": partitions}
    for kind in ("orders", "labels"):
        rows = observations.get(kind, [])
        index = {item["string_uid"]: item for item in rows}
        if len(index) != len(rows) or not index.keys() <= {s["uid"] for s in snapshot.topology["strings"]}:
            raise ValueError("Duplicated or unknown drawing observation")
        if any(type(item["number"]) is not int or item["number"] < 1 for item in rows):
            raise ValueError("Invalid drawing position or label")
        result[kind] = index
    return result


def drawing_paths(relations, *, enforce_source_checks=True):
    """Resolve original parent IDs before applying any association observations."""
    terminals = _parents(relations, "terminal_mppts", verified=enforce_source_checks)
    parents = _parents(relations, "mppt_inverters", verified=enforce_source_checks)
    paths = {}
    for link in relations["string_connections"]:
        if enforce_source_checks:
            mppt_target = link["mppt"]["target_uid"] if _confirmed(link, "mppt") else None
            terminal_target = link["terminal"]["target_uid"] if _confirmed(link, "terminal") else None
            track = mppt_target or terminals.get(terminal_target)
            inverter = link["inverter"]["target_uid"] if _confirmed(link, "inverter") else None
            inverter = inverter or parents.get(track)
        else:
            mppt_target = _target(link["mppt"])
            track = mppt_target or terminals.get(_target(link["terminal"]))
            inverter = _target(link["inverter"]) or parents.get(track)
        if inverter and parents.get(track) not in (None, inverter):
            track = None
        paths[link["string_uid"]] = (inverter, track)
    return parents, paths


def drawing_rows(snapshot, observations, *, enforce_source_checks=True):
    findings = _observations(snapshot, observations)
    orders = verified_connection_orders(snapshot) if enforce_source_checks else connection_orders(snapshot)
    access = access_inverters(snapshot)
    topology = snapshot.topology
    relations = topology["relations"]
    parents, paths = drawing_paths(relations, enforce_source_checks=enforce_source_checks)
    inverters = {row["uid"]: row for row in topology["inverters"]}
    mppts = {row["uid"]: _number(row["original_code"], "MPPT") for row in topology["mppts"]}
    strings = {row["uid"]: row for row in topology["strings"]}
    series = {row["string_uid"]: row for row in relations["series"]}
    by_inverter: dict[str | None, dict] = defaultdict(dict)
    for link in relations["string_connections"]:
        sid = link["string_uid"]
        string = strings[sid]
        declared_inverter = link["inverter"].get("target_uid")
        declared_mppt = link["mppt"].get("target_uid")
        declared_mppt_no = mppts.get(declared_mppt) if declared_mppt else None
        inverter, track = paths[sid]
        refs = set(string["evidence_uids"])
        for level in ("inverter", "mppt", "terminal"):
            refs.update(link[level]["evidence_uids"])
        if sid in orders:
            refs.update(link["connection_order"]["evidence_uids"])
        if sid in findings["partitions"]:
            inverter, label, proof = findings["partitions"][sid]
            label_status = "inferred"
            refs.update(proof)
        elif inverter:
            label = _string_number(_drawing_code(string), inverters.get(inverter))
            label_status = _label_status(string, label)
            if (sid in orders or any(link[level]["basis"] == "access_table"
                                     for level in ("inverter", "mppt", "terminal"))):
                access.add(inverter)
        else:
            if enforce_source_checks:
                raw_inverters = {
                    candidate for candidate in link["inverter"].get("candidates", [])
                    if candidate in inverters
                }
                if declared_inverter and "source_checks" in link:
                    raw_inverters.add(declared_inverter)
                inv_candidates = sorted(raw_inverters)
            else:
                inv_candidates = sorted({
                    candidate for candidate in link["inverter"].get("candidates", [])
                    if candidate in inverters
                }) if link["inverter"]["status"] != "confirmed" else []
            context = inverters[inv_candidates[0]] if len(inv_candidates) == 1 else None
            label = _string_number(_drawing_code(string), context)
            label_status = _label_status(string, label)
        if sid in findings["orders"]:
            observed = findings["orders"][sid]
            if not inverter or orders.get(sid, observed["number"]) != observed["number"]:
                raise ValueError("Connection order contradicts drawing. Revision required")
            orders[sid] = observed["number"]
            access.add(inverter)
            refs.update(observed["evidence_uids"])
        if sid in findings["labels"]:
            inferred = findings["labels"][sid]
            if label or series[sid]["membership"]["status"] != "confirmed":
                raise ValueError("Only missing labels on confirmed paths can be inferred")
            label = inferred["number"]
            label_status = "inferred"
            refs.update(inferred["evidence_uids"])
        evidence_refs = sorted(refs | set(series[sid]["membership"]["evidence_uids"]))
        row = dict(
            drawing_string_uid=sid, drawing_inverter_uid=inverter, drawing_mppt_no=mppts.get(track),
            drawing_string_no=label, original_code=string["original_code"], label_status=label_status,
            connection_order=orders.get(sid), mppt_connection_order=None,
            evidence_refs=evidence_refs,
            membership_status=membership_state(series[sid]),
        )
        if enforce_source_checks and (inverter is None or mppts.get(track) is None):
            if declared_inverter is not None:
                row["declared_drawing_inverter_uid"] = declared_inverter
            if declared_mppt_no is not None:
                row["declared_drawing_mppt_no"] = declared_mppt_no
        if sid in findings["partitions"]:
            row["inferred_code"] = f"{inverters[inverter]['original_code']}-{label}"
        if inverter is None:
            candidates = []
            if inv_candidates:
                if track is not None:
                    mppt_options = {track}
                    raw_mppts = []
                else:
                    raw_mppts = list(link["mppt"].get("candidates", []))
                    if (enforce_source_checks and declared_mppt and "source_checks" in link
                            and declared_mppt not in raw_mppts):
                        raw_mppts.append(declared_mppt)
                    mppt_options = {
                        candidate for candidate in raw_mppts if candidate in mppts
                    }
                allowed = set(inv_candidates)
                pairs = set()
                if mppt_options:
                    for mppt_uid in mppt_options:
                        parent = parents.get(mppt_uid)
                        if parent in allowed:
                            pairs.add((parent, mppt_uid))
                        elif parent is None and len(inv_candidates) == 1:
                            pairs.add((inv_candidates[0], mppt_uid))
                elif not raw_mppts:
                    pairs.update((inv_uid, None) for inv_uid in inv_candidates)
                for inv_uid, mppt_uid in sorted(pairs, key=lambda pair: (pair[0], pair[1] or "")):
                    candidate_label = _string_number(_drawing_code(string), inverters.get(inv_uid))
                    candidates.append(dict(
                        drawing_string_uid=sid, drawing_inverter_uid=inv_uid,
                        drawing_mppt_no=mppts.get(mppt_uid) if mppt_uid else None,
                        drawing_string_no=candidate_label, original_code=string["original_code"],
                        label_status=_label_status(string, candidate_label),
                        connection_order=None, mppt_connection_order=None,
                        evidence_refs=evidence_refs,
                        membership_status=membership_state(series[sid]),
                    ))
            if candidates:
                row["_candidate_targets"] = candidates
        by_inverter[inverter][sid] = row
    for rows in by_inverter.values():
        _local_ranks(rows)
    return by_inverter, access, series


def _local_ranks(rows):
    counts = Counter(row["connection_order"] for row in rows.values() if row["connection_order"])
    if any(n > 1 for n in counts.values()):
        raise ValueError("Duplicate connection order on inverter")
    positions = {row["connection_order"]: row for row in rows.values() if row["connection_order"]}
    unordered = [row for row in rows.values() if not row["connection_order"]]
    gaps = len(rows) - sum(position in positions for position in range(1, len(rows) + 1))
    gap_mppts = {row["drawing_mppt_no"] for row in unordered}
    gap_blocks_all = gaps > len(unordered) or None in gap_mppts
    blocked_mppts: set[int] = set()
    unknown_before = False
    ranks: Counter[int] = Counter()
    for position in range(1, len(rows) + 1):
        row = positions.get(position)
        if not row:
            if gap_blocks_all:
                unknown_before = True
            else:
                blocked_mppts.update(gap_mppts)
            continue
        number = row["drawing_mppt_no"]
        if number is None:
            unknown_before = True
            continue
        ranks[number] += 1
        if not unknown_before and number not in blocked_mppts:
            row["mppt_connection_order"] = ranks[number]
