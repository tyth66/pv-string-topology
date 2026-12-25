"""Build complete drawing facts from an empty workspace using only the original PDF and inventory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import pymupdf

from pv_topology.engineering import access, facts, wiring, workspace


def _id(prefix: str, *parts: object) -> str:
    payload = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}-{hashlib.sha256(payload.encode()).hexdigest()[:12]}"


def _rect(rect) -> list[float]:
    return [float(value) for value in rect]


def _rect_key(rect) -> tuple[float, ...]:
    return tuple(round(float(value), 6) for value in rect)


def _polygon(rect) -> list[list[float]]:
    left, top, right, bottom = _rect(rect)
    return [[left, top], [right, top], [right, bottom], [left, bottom]]


def _union(boxes) -> list[float]:
    values = list(boxes)
    return [
        min(box[0] for box in values), min(box[1] for box in values),
        max(box[2] for box in values), max(box[3] for box in values),
    ]


def _write_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def build(inventory: str | Path = "/inputs/inventory.json", destination: str | Path = "."):
    """Return ``(draft, replay_outputs)`` and write both JSON files to ``destination``."""
    ws = workspace.Workspace(inventory)
    draft = facts.new(ws.inventory_path)
    outputs: dict[str, object] = {}
    observed = []

    for unit_id in ws.unit_ids():
        unit = ws.page(unit_id)
        if unit.kind != "pdf":
            raise ValueError(f"The standalone PDF builder cannot compose CAD layout {unit_id}")
        with pymupdf.open(unit.path) as document:
            page = document[unit.page_number - 1]
            observed.append((unit_id, unit.page_number, wiring.inspect(page), access.observe(page)))

    with draft.batch():
        strings_by_code: dict[str, list[str]] = {}
        modules_by_outline: dict[tuple[object, ...], str] = {}
        premise_refs: dict[str, list[str]] = {}
        access_refs: dict[str, list[str]] = {}

        for unit_id, page_number, inspection, rows in observed:
            for route in inspection.routes:
                route_ref = draft.add_evidence(
                    unit_id,
                    route.bbox,
                    f"observed route for {route.code}; panels={len(route.panels)}; directed={route.directed}",
                    seqnos=route.seqnos,
                    key=f"route:{route.code}:{_rect_key(route.bbox)}",
                )
                premise_refs.setdefault(unit_id, []).append(route_ref)
                label_refs = []
                if route.label_bbox is not None:
                    label_refs.append(draft.add_evidence(
                        unit_id,
                        route.label_bbox,
                        f"observed string label {route.code} beside its route",
                        key=f"label:{route.code}:{_rect_key(route.label_bbox)}",
                    ))
                members = []
                for panel in route.panels:
                    cache_key = (unit_id, *_rect_key(panel))
                    module_id = modules_by_outline.get(cache_key)
                    if module_id is None:
                        module_evidence = draft.add_evidence(
                            unit_id,
                            _rect(panel),
                            f"observed module outline {_rect(panel)}",
                            key=f"module:{unit_id}:{_rect_key(panel)}",
                        )
                        module_id = draft.add_module(
                            _polygon(panel),
                            refs=[module_evidence],
                            identifier=_id("M", unit_id, _rect_key(panel)),
                        )
                        modules_by_outline[cache_key] = module_id
                    members.append(module_id)

                string_id = draft.add_string(
                    route.code,
                    refs=[*label_refs, route_ref],
                    identifier=_id("S", unit_id, route.code, _rect_key(route.bbox)),
                )
                strings_by_code.setdefault(route.code, []).append(string_id)
                ordered = members if route.directed else None
                series_id = draft.add_series(
                    string_id,
                    membership=members,
                    order=ordered,
                    refs=[route_ref],
                    basis=(
                        f"wiring.inspect route at original seqno(s) {list(route.seqnos)}; "
                        f"directed={route.directed}"
                    ),
                    method="observed",
                )
                identity = {
                    "unit_id": unit_id,
                    "code": route.code,
                    "seqnos": list(route.seqnos),
                    "outlines": {mid: _rect(rect) for mid, rect in zip(members, route.panels, strict=True)},
                }
                outputs[draft.path("relations", series_id, "membership")] = {
                    "value": members, "identity": identity,
                }
                if ordered is not None:
                    outputs[draft.path("relations", series_id, "order")] = {
                        "value": ordered, "identity": identity,
                    }
                    outputs[draft.path("relations", series_id, "edges")] = {
                        "value": [[left, right] for left, right in zip(ordered, ordered[1:])],
                        "identity": identity,
                    }
                else:
                    draft.add_gap(
                        series_id,
                        "order",
                        [route_ref],
                        members,
                        [route_ref],
                        "原图未提供可核验的串联方向",
                    )

            if rows:
                table_ref = draft.add_evidence(
                    unit_id,
                    _union(row.bbox for row in rows),
                    f"observed access table with {len(rows)} row(s)",
                    key=f"access-table:{unit_id}:{len(rows)}",
                )
                access_refs[unit_id] = [table_ref]
                parents_mppt: dict[str, tuple[str, str]] = {}
                parents_terminal: dict[str, tuple[str, str]] = {}
                for row in rows:
                    row_ref = draft.add_evidence(
                        unit_id,
                        row.bbox,
                        (
                            f"access row: inverter={row.inverter}, string={row.code}, "
                            f"mppt={row.mppt}, terminal={row.terminal}, count={row.count}, order={row.order}"
                        ),
                        key=f"access-row:{unit_id}:{_rect_key(row.bbox)}",
                    )
                    candidates = strings_by_code.get(row.code, [])
                    if len(candidates) > 1:
                        raise ValueError(f"Access row string code is ambiguous in routes: {row.code}")
                    string_id = candidates[0] if candidates else _id("S", unit_id, "access", row.code)
                    draft.add_string(
                        row.code,
                        refs=[row_ref],
                        declared_module_count=row.count,
                        identifier=string_id,
                    )
                    if not candidates:
                        strings_by_code[row.code] = [string_id]
                    inverter_id = _id("INV", row.inverter)
                    mppt_id = _id("MPPT", row.inverter, row.mppt)
                    terminal_id = _id("T", row.inverter, row.mppt, row.terminal)
                    draft.add_device(
                        "inverter", row.inverter, refs=[row_ref], identifier=inverter_id,
                        name=row.inverter, usage_status="used",
                    )
                    draft.add_device("mppt", row.mppt, refs=[row_ref], identifier=mppt_id, usage_status="used")
                    draft.add_device(
                        "terminal", row.terminal, refs=[row_ref], identifier=terminal_id, usage_status="used"
                    )
                    connection_id = draft.connect(
                        string_id,
                        inverter=inverter_id,
                        mppt=mppt_id,
                        terminal=terminal_id,
                        position=row.order,
                        refs=[row_ref],
                        basis=(
                            f"access.observe row under {row.inverter}: string={row.code}, "
                            f"mppt={row.mppt}, terminal={row.terminal}, order={row.order}"
                        ),
                        direction="按接入表端子序号" if row.order is not None else None,
                        method="observed",
                    )
                    identity = {
                        "unit_id": unit_id,
                        "bbox": _rect(row.bbox),
                        "code": row.code,
                        "inverter": row.inverter,
                        "mppt": row.mppt,
                        "terminal": row.terminal,
                    }
                    for field, value in (("inverter", inverter_id), ("mppt", mppt_id), ("terminal", terminal_id)):
                        outputs[draft.path("relations", connection_id, field)] = {
                            "value": value, "identity": identity,
                        }
                    if row.order is not None:
                        outputs[draft.path("relations", connection_id, "connection_order")] = {
                            "value": row.order, "identity": identity,
                        }
                    parents_mppt[mppt_id] = (inverter_id, row_ref)
                    parents_terminal[terminal_id] = (mppt_id, row_ref)

                for mppt_id, (inverter_id, evidence_id) in parents_mppt.items():
                    parent_id = draft.add_parent(
                        mppt_id, "mppt_inverters", target=inverter_id, refs=[evidence_id],
                        basis="接入表列头将 MPPT 列归于该逆变器", method="observed",
                    )
                    outputs[draft.path("relations", parent_id, "target")] = inverter_id
                for terminal_id, (mppt_id, evidence_id) in parents_terminal.items():
                    parent_id = draft.add_parent(
                        terminal_id, "terminal_mppts", target=mppt_id, refs=[evidence_id],
                        basis="接入表格子将端子列归于该 MPPT", method="observed",
                    )
                    outputs[draft.path("relations", parent_id, "target")] = mppt_id
                draft.add_access_claim(
                    "present",
                    refs=[table_ref],
                    basis=f"access.observe 在原图第 {page_number} 页读取到接入表",
                )

        for unit_id in ws.unit_ids():
            roles = []
            refs: list[str] = []
            if unit_id in premise_refs:
                roles.append("wiring")
                refs.extend(premise_refs[unit_id])
            if unit_id in access_refs:
                roles.append("access")
                refs.extend(access_refs[unit_id])
            if roles:
                draft.add_survey(
                    unit_id,
                    roles,
                    "extract",
                    refs,
                    f"直接从原图观察 {' + '.join(roles)}，不依赖已知对象 ID",
                )

        program = Path(__file__).name
        draft.adopt_program(program, outputs="computed.json", fields=outputs, scripts=[program])

    directory = Path(destination)
    directory.mkdir(parents=True, exist_ok=True)
    _write_json(directory / "computed.json", outputs)
    draft.save(directory / "facts.json")
    return draft, outputs


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", default="/inputs/inventory.json")
    parser.add_argument("--destination", default=".")
    args = parser.parse_args(argv)
    build(args.inventory, args.destination)


if __name__ == "__main__":
    main()
