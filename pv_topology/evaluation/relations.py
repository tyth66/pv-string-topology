"""Derive scoring inputs from UID relations. A gap never contributes an edge."""

from pv_topology.contracts.drawing import module_polygon, uid
from pv_topology.contracts.snapshot import connection_fields, series_edges


def scoring_records(topology):
    if "manifest.json" in topology:
        from pv_topology.contracts.bundle import read_bundle
        topology = read_bundle(topology, preview=topology.get("preview") is True).topology
    if "relations" not in topology:
        raise ValueError("Scoring requires station relations. Validate the extraction first.")

    relations = topology["relations"]
    if isinstance(topology["modules"], dict):
        # Match the published drawing frame while retaining explicit compiler map keys.
        regions = {r["region_id"]: r for r in topology["source"]["regions"]}
        modules, module_ids = {}, {}
        for mid, row in topology["modules"].items():
            ref = row["source_ref"]
            region = regions[ref["region_id"]]
            height = region["page_height_pt"] if "page" in ref else None
            modules[mid] = dict(coordinate_frame_uid=uid("frame", ref["unit_id"]),
                                polygon=module_polygon(row, region, height))
            module_ids[row["module_uid"]] = mid
        string_ids = {row["string_uid"]: row["string_id"] for row in topology["strings"]}
        devices = topology["devices"]
    else:
        modules = {row["uid"]: row["geometry"] for row in topology["modules"]}
        module_ids = {}
        string_ids = {row["uid"]: row["uid"] for row in topology["strings"]}
        devices = topology
    strings = []
    for series in relations["series"]:
        order = series["ordered_module_uids"]
        strings.append(dict(string_id=string_ids[series["string_uid"]],
                            member_ids=[module_ids.get(m, m) for m in series["module_uids"]],
                            ordered_module_ids=[module_ids.get(m, m) for m in order] if order else None,
                            order_confirmed=series["order"]["status"] == "confirmed",
                            edges=[[module_ids.get(a, a), module_ids.get(b, b)] for a, b in series_edges(series)]))
    links = [{"string_id": string_ids[key], **fields} for key, fields in connection_fields(relations, devices).items()]
    return dict(modules=modules, strings=strings, connection_observations=links)
