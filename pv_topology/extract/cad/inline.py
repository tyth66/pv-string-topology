"""Project verified wiring frames with inline MPPT designations into the CAD manifest."""
from weakref import WeakKeyDictionary

from ezdxf.math import Matrix44

from pv_topology.engineering import cad, cad_inline
from pv_topology.extract.sources import source_info


# The document cache owns the lifetime of this compact projection, including cold replay.
_by_document: WeakKeyDictionary = WeakKeyDictionary()


def drawing(layout):
    if not layout.is_modelspace:
        return [], []
    doc = layout.doc
    if doc not in _by_document:
        if not any("-MPPT" in e.dxf.text.upper() for e in layout.query("TEXT MTEXT")):
            _by_document[doc] = [], []
        else:
            primitives = [
                p for p in cad._walk(doc, layout, Matrix44(), view_id="main:model")
                if p["unit_to_local"] is not None and (
                    "text" in p or p["entity_type"] in {"LWPOLYLINE", "POLYLINE"} and (
                        not p["closed"] or len(p["points"]) <= 5))
            ]
            sheets = cad_inline.read_sheets(primitives)
            details = list(cad_inline.schematic_frames(primitives, sheets)) if sheets else []
            _by_document[doc] = sheets, details
    return _by_document[doc]


def frame(layout, bounds):
    sheets, _ = drawing(layout)
    return next((s for s in sheets if list(bounds) == s.bounds), None)


def manifest(drawing, region, sheet):
    members = cad_inline.membership(sheet)
    if not members:
        raise ValueError("Inline labels and cable crossings do not uniquely cover the frame")
    source = region["source_id"]
    modules, labels, routes = [], [], []
    for code, label in sheet.labels.items():
        ids = []
        for p in members[code]:
            uid = p["occurrence_id"].replace("cad:main:main:model:", f"cad:{source}:{source}:model:", 1)
            ids.append(uid)
            modules.append(dict(module_id=uid, polygon=p["points"][:4], source_entity_handle=uid))
        ref = dict(layout=region["layout"], layer=label["layer"], bbox=label["bbox"],
                   entity_handles=[label["handle"]])
        labels.append(dict(
            string_id=code, group_id=label["inverter"], expected_count=label["count"], label_text=label["text"],
            source_ref=ref, evidence=label["text"], inverter_id=label["inverter"], inverter_basis="inline_label",
            mppt=label["mppt"], mppt_basis="inline_label",
        ))
        wire = sheet.wires[code]
        routes.append(dict(string_id=code, member_ids=ids, status="membership_only", source_line_handle=wire["handle"],
                           source_polyline_xy=wire["points"], trace_evidence=["逐串标注数量与原生折线穿过的组件唯一对应"]))
    return dict(
        source=dict(name=drawing.name, **source_info(drawing), coordinate_frame="drawing_xy",
                    layout=region["layout"], crop_xy=region["bounds"], geometry_completeness="complete",
                    label_completeness="complete", geometry_evidence=sheet.title, label_evidence=sheet.title),
        inventory=dict(type="explicit", modules=modules), labels=labels, routes=routes, unresolved=[],
    )
