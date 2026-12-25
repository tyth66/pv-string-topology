"""Optional adapter for explicitly selected native PDF wiring and access sheets.

Call from an analysis script in the workspace. Only unambiguous one-to-one rows
are accepted here. Edit a draft with engineering.facts for other evidence.
"""
from pathlib import Path
import json
from typing import Any

import pymupdf

from pv_topology.extract.sources import pdf_page

from . import access, facts, wiring, workspace


def from_pages(*, wiring_pages: dict[str, str], access_pages: dict[str, str], program: str,
               inventory="/inputs/inventory.json", output="computed.json"):
    """Return an editable draft and write replay values. Each page maps to the caller's basis."""
    source = workspace.Workspace(inventory)
    draft = facts.new(source)
    values: dict[str, Any] = {}
    strings, devices, cells = {}, {}, {}
    table_refs = []
    blocks = {}
    for uid in access_pages:
        page = source.page(uid)
        if page.page_number is None:
            raise ValueError(f"{uid} requires native PDF observations")
        with pymupdf.open(page.path) as pdf:
            blocks[uid] = access.observe_blocks(pdf_page(pdf[page.page_number - 1], True), unit_id=uid)
    tables = access.resolve_blocks(blocks)
    with draft.batch():
        for uid in dict.fromkeys([*wiring_pages, *access_pages]):
            page = source.page(uid)
            if page.page_number is None:
                raise ValueError(f"{uid} requires native PDF observations")
            roles, refs, observations = [], [], []
            with pymupdf.open(page.path) as pdf:
                original = pdf[page.page_number - 1]
                if uid in wiring_pages:
                    basis = wiring_pages[uid]
                    roles.append("wiring")
                    observations.append(basis)
                    routes = wiring.observe(original)
                    if not routes:
                        raise ValueError(f"No unique wiring routes on {uid}")
                    for route in routes:
                        if route.code in strings or not route.directed:
                            raise ValueError(f"Check repeated identity or polarity at {uid} {route.code}")
                        ref = draft.add_evidence(uid, route.bbox, basis, seqnos=route.seqnos)
                        refs.append(ref)
                        sid = draft.add_string(route.code, refs=[ref])
                        strings[route.code] = sid
                        outlines = {}
                        for x, y, r, b in route.panels:
                            mid = draft.add_module([[x, y], [r, y], [r, b], [x, b]], refs=[ref])
                            outlines[mid] = [x, y, r, b]
                        members = list(outlines)
                        rid = draft.add_series(sid, membership=members, order=members, refs=[ref],
                                               basis=basis, method="computed")
                        identity = dict(unit_id=uid, code=route.code, seqnos=route.seqnos, outlines=outlines)
                        for field, value in (("membership", members), ("order", members),
                                             ("edges", list(zip(members, members[1:])))):
                            values[draft.path("relations", rid, field)] = dict(value=value, identity=identity)
                if uid in access_pages:
                    basis = access_pages[uid]
                    roles.append("access")
                    observations.append(basis)
                    rows = tables[uid]
                    if not rows:
                        raise ValueError(f"No native table rows on {uid}")
                    for row in rows:
                        if row.code in cells or row.order is None or row.order_status != "supported":
                            raise ValueError(f"Check repeated identity or physical order at {uid} {row.code}")
                        ref = draft.add_evidence(uid, row.bbox, basis)
                        cells[row.code] = uid, row, ref
                        table_refs.append(ref)
                        refs.append(ref)
            draft.add_survey(uid, roles, "extract", refs, " / ".join(observations))
        if not cells or cells.keys() != strings.keys():
            raise ValueError(f"Check wiring/access label differences: {sorted(cells.keys() ^ strings.keys())[:10]}")
        draft.add_access_claim("present", refs=table_refs, basis=" / ".join(access_pages.values()))
        for code, (uid, row, ref) in cells.items():
            basis = access_pages[uid]
            path: dict[str, str] = {}
            for kind, parent in (("inverter", None), ("mppt", "inverter"), ("terminal", "mppt")):
                label = getattr(row, kind)
                key = (kind, path[parent] if parent else None, label)
                if key not in devices:
                    devices[key] = draft.add_device(kind, label, refs=[ref])
                    if parent:
                        relation = "mppt_inverters" if kind == "mppt" else "terminal_mppts"
                        pid = draft.add_parent(devices[key], relation, target=path[parent], refs=[ref],
                                               basis=basis, method="computed")
                        values[draft.path("relations", pid, "target")] = path[parent]
                path[kind] = devices[key]
            order_refs = [ref]
            for unit, _, bounds in row.order_scope:
                if unit and unit != uid:
                    order_refs.append(draft.add_evidence(unit, bounds, access_pages[unit]))
            rid = draft.connect(strings[code], **path, position=row.order, direction="物理端子号递增，排除明确空位",
                                refs=order_refs, basis=basis, method="computed")
            identity = dict(unit_id=uid, code=code, bbox=list(row.bbox), inverter=row.inverter,
                            mppt=row.mppt, terminal=row.terminal)
            for field, target in dict(path, connection_order=row.order).items():
                values[draft.path("relations", rid, field)] = dict(value=target, identity=identity)
        draft.adopt_program(program, outputs=output, fields=list(values))
    Path(output).write_text(json.dumps(values, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    return draft
