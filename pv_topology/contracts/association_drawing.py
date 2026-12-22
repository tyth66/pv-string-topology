"""Read only drawing-side facts, preserving gaps and the original identifiers."""
from collections import Counter, defaultdict
import re

from .access_order import access_inverters, connection_orders


def _number(code, prefix):
    match = re.fullmatch(rf"(?:{prefix})?[-_ ]*0*([1-9]\d*)", (code or "").strip(), re.I)
    return int(match[1]) if match else None


def _target(link):
    return link["target_uid"] if link["status"] == "confirmed" else None


def _parents(relations, name):
    return {item["source_uid"]: _target(item["target"]) for item in relations[name]}


def _observations(snapshot, observations):
    known = {row["uid"] for row in snapshot.evidence["evidence"]}
    if observations.keys() - {"orders", "labels", "inverter_scopes", "string_scopes", "reviews"}:
        raise ValueError("Unknown association observation")
    for kind, findings in observations.items():
        if kind == "reviews":
            continue
        for finding in findings:
            refs = finding["evidence_uids"]
            if not refs or not set(refs) <= known or not finding["basis"].strip():
                raise ValueError("Missing original drawing evidence")
    result = {}
    for kind in ("orders", "labels"):
        rows = observations.get(kind, [])
        index = {item["string_uid"]: item for item in rows}
        if len(index) != len(rows) or not index.keys() <= {s["uid"] for s in snapshot.topology["strings"]}:
            raise ValueError("Duplicated or unknown drawing observation")
        if any(type(item["number"]) is not int or item["number"] < 1 for item in rows):
            raise ValueError("Invalid drawing position or label")
        result[kind] = index
    return result


def drawing_rows(snapshot, observations):
    findings = _observations(snapshot, observations)
    orders = connection_orders(snapshot)
    access = access_inverters(snapshot)
    topology = snapshot.topology
    relations = topology["relations"]
    terminals = _parents(relations, "terminal_mppts")
    parents = _parents(relations, "mppt_inverters")
    mppts = {row["uid"]: _number(row["original_code"], "MPPT") for row in topology["mppts"]}
    strings = {row["uid"]: row for row in topology["strings"]}
    series = {row["string_uid"]: row for row in relations["series"]}
    by_inverter: dict[str | None, dict] = defaultdict(dict)
    for link in relations["string_connections"]:
        sid = link["string_uid"]
        string = strings[sid]
        track = _target(link["mppt"]) or terminals.get(_target(link["terminal"]))
        inverter = _target(link["inverter"]) or parents.get(track)
        if inverter and parents.get(track) not in (None, inverter):
            track = None
        label = _number(string["original_code"], "S|PV|组串")
        label_status = string.get("label_status", "observed" if label else "unknown")
        refs = set(string["evidence_uids"])
        for level in ("inverter", "mppt", "terminal"):
            refs.update(link[level]["evidence_uids"])
        if inverter and (sid in orders or any(link[level]["basis"] == "access_table"
                                              for level in ("inverter", "mppt", "terminal"))):
            access.add(inverter)
        if sid in orders:
            refs.update(link["connection_order"]["evidence_uids"])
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
        by_inverter[inverter][sid] = dict(
            drawing_string_uid=sid, drawing_inverter_uid=inverter, drawing_mppt_no=mppts.get(track),
            drawing_string_no=label, original_code=string["original_code"], label_status=label_status,
            connection_order=orders.get(sid), mppt_connection_order=None,
            evidence_refs=sorted(refs | set(series[sid]["membership"]["evidence_uids"])),
            membership_status=series[sid]["membership"]["status"],
        )
    for rows in by_inverter.values():
        _local_ranks(rows)
    return by_inverter, access, series


def _local_ranks(rows):
    counts = Counter(row["connection_order"] for row in rows.values() if row["connection_order"])
    if any(n > 1 for n in counts.values()):
        raise ValueError("Duplicate connection order on inverter")
    positions = {row["connection_order"]: row for row in rows.values() if row["connection_order"]}
    ranks: Counter[int] = Counter()
    for position in range(1, len(rows) + 1):
        row = positions.get(position)
        if not row or row["drawing_mppt_no"] is None:
            break
        number = row["drawing_mppt_no"]
        ranks[number] += 1
        row["mppt_connection_order"] = ranks[number]
