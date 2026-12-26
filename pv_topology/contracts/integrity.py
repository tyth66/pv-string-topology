"""Referential checks for the public projection before the publication pointer changes."""

from collections import Counter

from .confirmations import validate_confirmation_evidence
from .devices import LEVELS
from .fact_snapshot import FACT_RULES, relation_statuses, requirement_counts
from .registration import validate_cross_file_registrations
from .snapshot import series_edges
from .station_registry import validate_station_entity_registry


def _check_source_reviews(topology, evidence):
    proofs = [p for p in evidence.get("source_reviews", [])
              if p["rules"] in {"drawing-facts/station-2", "drawing-facts/station-3", "drawing-facts/station-4",
                                "drawing-facts/station-5", FACT_RULES}]
    rows = [r for group in topology["relations"].values() for r in group]
    if not proofs:
        if any("source_checks" in row for row in rows):
            raise ValueError("Missing source review for verified fields")
        return
    checks = []
    for row in rows:
        states = row.get("source_checks")
        fields = {k for k in ("membership", "order", "inverter", "mppt", "terminal", "connection_order", "target")
                  if row.get(k)}
        if not isinstance(states, dict) or set(states) != fields:
            raise ValueError("Missing field verification")
        for name, state in states.items():
            allowed = ("unresolved",) if row[name]["status"] == "unresolved" else ("supported", "not_checked")
            if state not in allowed:
                raise ValueError("Source check disagrees with assessment")
        if "membership" in states and ((states["membership"] == "supported")
                                       != (row.get("membership_reverse_status") == "supported")):
            raise ValueError("Membership source check disagrees with reverse status")
        checks.append(states)
    totals: Counter = Counter()
    statuses: Counter = Counter()
    for proof in proofs:
        totals.update(proof.get("requirements", {}))
        statuses.update(proof["relation_statuses"])
    if totals != Counter(requirement_counts(checks)) or statuses != relation_statuses(topology):
        raise ValueError("Source review differs from required fields")


def validate_references(bodies):
    topology = bodies["topology"]
    evidence = bodies["evidence"]
    relations = topology["relations"]
    station = topology["station"]
    issues = bodies["issues"]["issues"]
    validate_confirmation_evidence(topology, evidence, bodies["report"])
    _check_source_reviews(topology, evidence)
    objects = [station, *issues]
    for name in ("booklets", "modules", "strings", "inverters", "mppts", "terminals", "coordinate_frames", "coordinate_transforms",
                 "cross_file_registrations"):
        objects.extend(topology.get(name, []))
    for rows in (*relations.values(), evidence["sources"], evidence["units"], evidence["evidence"]):
        objects.extend(rows)
    ids = {obj["uid"] for obj in objects}
    if len(ids) != len(objects) or not all(ids):
        raise ValueError("Missing or repeated object UID")

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    sources = {s["uid"] for s in evidence["sources"]}
    require(sum(s["role"] == "main" for s in evidence["sources"]) >= 1, "Missing main drawing")
    frames = {f["uid"] for f in topology["coordinate_frames"]}
    units = {u["uid"]: u for u in evidence["units"]}
    for unit in units.values():
        require(unit["source_uid"] in sources and unit["frame_uid"] in frames, "Unknown source or frame")
        seen = set()
        while unit:
            require(unit["uid"] not in seen, "Duplicate view cycle")
            seen.add(unit["uid"])
            parent = unit["duplicate_of"]
            require(parent is None or parent in units, "Missing primary view")
            unit = units.get(parent)
    for ev in evidence["evidence"]:
        require(
            ev["unit_uid"] in units and units[ev["unit_uid"]]["frame_uid"] == ev["coordinate_frame_uid"],
            "Evidence does not point to its original frame",
        )
    evidence_ids = {row["uid"] for row in evidence["evidence"]}

    booklet_rows = topology.get("booklets", [])
    booklet_ids = {row["booklet_id"] for row in booklet_rows}
    scoped_booklets = booklet_ids if booklet_rows else None
    if booklet_rows:
        require(len(booklet_ids) == len(booklet_rows) and all(booklet_ids), "Invalid booklet records")
        for row in booklet_rows:
            require(set(row["source_uids"]) <= sources, "Booklet refers to an unknown source")
    registry = topology.get("station_entity_registry")
    source_origins = {}
    if registry is not None:
        validated_registry = validate_station_entity_registry(
            registry,
            booklet_ids=scoped_booklets,
            evidence_ids=evidence_ids,
        )
        graph = validated_registry["candidate_graph"]
        for node in graph["nodes"]:
            source_origins[node["object_uid"]] = node["booklet_id"]
        for source_uid, station_uid in validated_registry["source_to_station_uid"].items():
            require(source_uid in source_origins, "Station registry refers to an unknown source object")
            require(station_uid in ids, "Station registry refers to an unknown station entity")
        for entity in validated_registry["entities"]:
            require(entity["uid"] in ids, "Station registry entity is missing from topology")
        ids.update(validated_registry["source_to_station_uid"])
    registrations = validate_cross_file_registrations(
        topology.get("cross_file_registrations", []),
        booklet_ids=scoped_booklets,
        evidence_ids=evidence_ids,
    )
    for registration in registrations:
        for endpoint in (registration["left"], registration["right"]):
            if endpoint["unit_uid"] is not None:
                require(endpoint["unit_uid"] in units, "Cross-file registration refers to an unknown unit")
                require(
                    units[endpoint["unit_uid"]].get("booklet_id") == endpoint["booklet_id"],
                    "Cross-file registration unit belongs to a different booklet",
                )
            if endpoint["object_uid"] is not None:
                require(endpoint["object_uid"] in ids, "Cross-file registration refers to an unknown object")
                if endpoint["object_uid"] in source_origins:
                    require(
                        source_origins[endpoint["object_uid"]] == endpoint["booklet_id"],
                        "Cross-file registration object belongs to a different booklet",
                    )

    def check_evidence(obj):
        refs = obj["evidence_uids"]
        require(refs and set(refs) <= evidence_ids and len(refs) == len(set(refs)), "Missing drawing evidence")

    for obj in objects:
        if "evidence_uids" in obj and obj is not station:
            check_evidence(obj)
    for transform in topology["coordinate_transforms"]:
        check_evidence(transform["assessment"])
        require({transform["source_frame_uid"], transform["target_frame_uid"]} <= frames, "Unknown frame")
    for claim in bodies["report"]["claims"]:
        require(
            claim["target_uid"] in ids and type(claim["value"]) is int and claim["value"] >= 0, "Invalid count claim"
        )
        if claim["source"] != "external":
            check_evidence(claim)
    for issue in issues:
        require(issue["status"] == "unresolved" and issue["reason"].strip(), "Unreviewed issue")
        require({issue["target_uid"], *issue["related_uids"], *issue["candidate_uids"]} <= ids, "Unknown issue target")
    gaps = {(i["target_uid"], i["field"]) for i in issues}
    for name in ("strings", "modules", "inverters"):
        codes = {obj["code"] for obj in topology[name]}
        require(len(codes) == len(topology[name]) and all(codes), f"Repeated or missing {name} code")
    strings = {s["uid"] for s in topology["strings"]}
    for field in ("series", "string_connections"):
        require(Counter(r["string_uid"] for r in relations[field]) == Counter(strings), f"Incomplete {field}")
    modules = {m["uid"] for m in topology["modules"]}
    assigned: set[str] = set()
    checked = unsupported = 0
    verification = bodies["report"].get("reverse_check")
    for series in relations["series"]:
        members = series["module_uids"]
        require(
            members == sorted(set(members)) and set(members) <= modules and not assigned.intersection(members),
            "Invalid series membership",
        )
        assigned.update(members)
        order = series["ordered_module_uids"]
        segments = series["confirmed_segments"]
        if series["order"]["status"] == "confirmed":
            require(
                series["membership"]["status"] == "confirmed" and order and sorted(order) == members and not segments,
                "Invalid confirmed order",
            )
        else:
            flat = [m for segment in segments for m in segment]
            require(
                order is None
                and len(flat) == len(set(flat))
                and set(flat) <= set(members)
                and all(len(segment) > 1 for segment in segments),
                "Invalid series segments",
            )
        if "membership_reverse_status" in series:
            require((series["membership"]["status"] == "confirmed")
                    == (series["membership_reverse_status"] == "supported"),
                    "Reverse check disagrees with membership")
        if "reverse_status" in series:
            require(verification is not None and "edge_observations" in series,
                    "Reverse check is missing from the delivery")
        if "edge_observations" in series:
            observations = series["edge_observations"]
            require([row["module_uids"] for row in observations] == [list(pair) for pair in series_edges(series)],
                    "Observations differ from series edges")
            require(all(row["evidence_uids"] for row in observations), "Reverse check lacks confirmed edge evidence")
            withheld = series.get("unresolved_edges", [])
            if withheld:
                pairs = [frozenset(edge["module_uids"]) for edge in withheld]
                require(not order and len(pairs) == len(set(pairs))
                        and all(len(edge["module_uids"]) == 2 and len(pair) == 2 and pair <= set(members)
                                for edge, pair in zip(withheld, pairs))
                        and not set(pairs).intersection(map(frozenset, series_edges(series))),
                        "Invalid unresolved edges")
            checked += len(observations) + len(withheld)
            for row in observations + withheld:
                if row["evidence_uids"]:
                    check_evidence(row)
                else:
                    unsupported += 1
        for name in ("membership", "order"):
            require(series[name]["status"] in ("confirmed", "unresolved"), "Pending series assessment")
            check_evidence(series[name])
            if series[name]["status"] != "confirmed":
                require((series["uid"], name) in gaps, "Unexplained series gap")

    if verification is not None:
        # Earlier 2.0 deliveries recorded only the adjacency check.
        membership = Counter(row["membership_reverse_status"] for row in relations["series"]
                             if "membership_reverse_status" in row)
        if membership or "membership_supported" in verification:
            require(sum(membership.values()) == len(strings)
                    and membership == Counter({k: verification.get("membership_" + k, -1)
                                               for k in ("supported", "ambiguous", "insufficient")}),
                    "Reverse check does not cover membership")
        bindings = Counter(row["label_binding_status"] for row in relations["series"] if "label_binding_status" in row)
        if bindings or "label_bindings_supported" in verification:
            require(sum(bindings.values()) == len(strings) and not bindings["conflict"]
                    and bindings == Counter({k: verification.get("label_bindings_" + k, -1)
                                             for k in ("supported", "conflict", "insufficient")}),
                    "Reverse check does not cover label bindings")
        outcomes = Counter(row.get("reverse_status") for row in relations["series"])
        require(all("edge_observations" in row for row in relations["series"])
                and verification["strings"] == len(strings)
                and not verification["conflict"] and not verification["access_conflicts"]
                and outcomes == Counter({k: verification[k] for k in ("supported", "conflict", "insufficient", "ambiguous")})
                and checked == verification["checked_edges"] and unsupported == verification["unsupported_edges"],
                "Reverse check does not cover the selected edges")
    require(all((mid, "membership") in gaps for mid in modules - assigned), "Missing module membership issue")
    device_ids = {level: {d["uid"] for d in topology[level + "s"]} for level in LEVELS}

    def check_target(row, field, level):
        target = row[field]
        require(target["status"] in ("confirmed", "unresolved"), "Pending target")
        check_evidence(target)
        chosen = target["target_uid"]
        if target["status"] == "confirmed":
            require(chosen in device_ids[level] and not target["candidates"], "Invalid confirmed target")
        else:
            require(
                chosen is None and set(target["candidates"]) <= device_ids[level] and (row["uid"], field) in gaps,
                "Invalid unresolved target",
            )
        return chosen

    parents = {}
    for name, child, parent in (("terminal_mppts", "terminal", "mppt"), ("mppt_inverters", "mppt", "inverter")):
        require(
            Counter(r["source_uid"] for r in relations[name]) == Counter(device_ids[child]), "Incomplete device tree"
        )
        for row in relations[name]:
            parents[row["source_uid"]] = check_target(row, "target", parent)
    occupied = set()
    for row in relations["string_connections"]:
        inverter, mppt, terminal = [check_target(row, field, field) for field in LEVELS]
        if terminal:
            require(terminal not in occupied, "Terminal assigned twice")
            occupied.add(terminal)
            if parents[terminal]:
                require(not mppt or parents[terminal] == mppt, "Inconsistent terminal parent")
                mppt = parents[terminal]
        if mppt and parents[mppt]:
            require(not inverter or parents[mppt] == inverter, "Inconsistent MPPT parent")
