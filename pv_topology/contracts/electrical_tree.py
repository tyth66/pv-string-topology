"""Device hierarchy with verified, unordered module footprints from one drawing version."""

from collections import Counter, defaultdict

from .association import project
from .association_drawing import drawing_paths


def project_topology(mapping, snapshot, devices):
    inverters = project(mapping, snapshot, devices)["inverters"]
    drawing = snapshot.topology
    strings = {s["uid"]: s for s in drawing["strings"]}
    series = {s["string_uid"]: s for s in drawing["relations"]["series"]}
    connections = {s["string_uid"]: s for s in drawing["relations"]["string_connections"]}
    parents, paths = drawing_paths(drawing["relations"])
    tracks = {edge["source_uid"]: edge for edge in drawing["relations"]["mppt_inverters"]}
    frame_by_evidence = {e["uid"]: e["coordinate_frame_uid"] for e in snapshot.evidence["evidence"]}
    model_observations = {
        iid: dict(observation, coordinate_frame_uid=frame_by_evidence[observation["evidence_uid"]])
        for iid, observation in mapping["observations"].get("inverter_models", {}).items()
    }
    modules = {
        m["uid"]: dict(module_uid=m["uid"], component_id=mapping["component_ids"].get(m["uid"]),
                       geometry=m["geometry"], original_code=m["original_code"])
        for m in drawing["modules"]
    }

    def compact(row):
        return {k: v for k, v in row.items()
                if k not in {"module_uids", "component_ids_by_module_uid", "evidence_refs"}}

    def frames_for(*facts):
        return sorted({frame_by_evidence[uid] for fact in facts for uid in fact["evidence_uids"]})

    # Index every drawing string once by the verified drawing parents. Geometry
    # stays with the single device attachment or the pending drawing string.
    by_track = defaultdict(list)
    without_track = defaultdict(list)
    for sid, (iid, tid) in paths.items():
        if tid and parents.get(tid) == iid:
            by_track[tid].append(sid)
        else:
            without_track[iid].append(sid)
    by_inverter = defaultdict(list)
    for track in drawing["mppts"]:
        tid = track["uid"]
        edge = tracks[tid]
        by_inverter[parents[tid]].append(dict(
            uid=tid, code=track["code"], original_code=track["original_code"],
            usage_status=track.get("usage_status"), string_uids=by_track[tid],
            parent_check=edge.get("source_checks", {}).get("target"),
            parent_basis=edge["target"]["basis"], source_frame_uids=frames_for(track, edge["target"]),
        ))

    def drawing_string(sid):
        row = mapping["strings"][sid]
        source = strings[sid]
        route = series[sid]
        link = connections[sid]
        iid, tid = paths[sid]
        members = route["module_uids"] if row["membership_status"] == "confirmed" else []
        return dict(
            drawing=dict(
                uid=sid, code=source["code"], original_code=source["original_code"],
                declared_module_count=source.get("declared_module_count"),
                membership_basis=route["membership"]["basis"],
                inverter_uid=iid, mppt_uid=tid, inverter_basis=link["inverter"]["basis"],
                mppt_basis=link["mppt"]["basis"], inverter_candidates=link["inverter"]["candidates"],
                mppt_candidates=link["mppt"]["candidates"],
                source_frame_uids=frames_for(source, route["membership"], link["inverter"], link["mppt"]),
            ),
            components=[modules.pop(mid) for mid in sorted(members)],
        )

    for inverter in inverters:
        inverter["association"] = compact(inverter["association"])
        for mppt in inverter["mppts"]:
            mppt.pop("equivalence_groups", None)
            for slot in mppt["strings"]:
                association = slot["association"] = compact(slot["association"])
                if association["status"] == "confirmed":
                    slot.update(drawing_string(association["drawing_string_uid"]))
                else:
                    slot["components"] = []
    pending = [
        dict(association=compact(row), **drawing_string(sid))
        for sid, row in mapping["strings"].items() if row["status"] != "confirmed"
    ]
    units = {u["frame_uid"]: u for u in snapshot.evidence["units"]}
    frames = []
    for frame in drawing["coordinate_frames"]:
        unit = units[frame["uid"]]
        frames.append(dict(frame, source_uid=unit["source_uid"], page=unit["page"], layout=unit["layout"]))
    confirmed = [s for s in mapping["strings"].values() if s["status"] == "confirmed"]
    active = [s for i in inverters for m in i["mppts"] for s in m["strings"] if s["isMain"]]
    attached = sum(bool(s["module_uids"]) for s in confirmed)
    rooted = sum(len(sids) for tid, sids in by_track.items() if parents[tid] is not None)
    # A configured MPPT can complete a device path even when the drawing only
    # identifies the inverter. Never copy that parent into the drawing index.
    drawing_complete = (bool(strings) and rooted == len(strings) and not modules and not by_inverter[None]
                        and all(row["membership_status"] == "confirmed" and series[sid]["module_uids"]
                                for sid, row in mapping["strings"].items()))
    complete = (bool(active) and mapping["status"] == "completed" and attached == len(active)
                and len(mapping["component_ids"]) == len(drawing["modules"]))
    return dict(
        schema_version="electrical-topology/1", mapping_id=mapping["mapping_id"], plant_id=mapping["plant_id"],
        drawing_version=mapping["drawing_version"], device_version=mapping["device_version"],
        status=mapping["status"], summary=mapping["summary"], issues=mapping["issues"],
        sources=[{k: s[k] for k in ("uid", "filename", "sha256")} for s in snapshot.evidence["sources"]],
        coordinate_frames=frames,
        equivalence_groups=[
            {k: v for k, v in group.items() if k not in {"members_by_drawing_uid", "evidence_refs"}}
            for group in mapping["groups"]
        ],
        coverage=dict(
            four_level_complete=complete, drawing_paths_complete=drawing_complete,
            device_inverters=len(inverters), device_mppts=sum(len(i["mppts"]) for i in inverters),
            active_strings_with_modules=attached,
            configured_active_strings=sum(s.get("componentCount") is not None for s in active),
            idle_strings=sum(not s["isMain"] for i in inverters for m in i["mppts"] for s in m["strings"]),
            drawing_modules=len(drawing["modules"]), drawing_mppts=len(drawing["mppts"]),
            drawing_strings_with_mppt=rooted,
            count_basis=dict(Counter(r["count_basis"] for r in confirmed)),
            mppt_check=dict(Counter(r["mppt_check"] for r in confirmed)),
        ),
        drawing_inverters=[
            dict(uid=i["uid"], code=i["code"], original_code=i["original_code"],
                 mppts=by_inverter[i["uid"]], string_uids_without_mppt=without_track[i["uid"]],
                 source_frame_uids=frames_for(i),
                 name=i.get("name"), model=i.get("model"), model_observation=model_observations.get(i["uid"]),
                 association=compact(mapping["inverters"][i["uid"]]))
            for i in drawing["inverters"]
        ],
        unparented_drawing_mppts=by_inverter[None], unparented_drawing_string_uids=without_track[None],
        inverters=inverters, unassociated_drawing_strings=pending, unassigned_components=list(modules.values()),
    )
