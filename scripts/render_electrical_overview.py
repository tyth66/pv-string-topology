#!/usr/bin/env python3
"""Draw the source-supported inverter, MPPT, string and module hierarchy."""

import argparse
from collections import defaultdict
from html import escape
import json
from pathlib import Path


def port_key(entry):
    """Group one card per physical (inverter, MPPT); an unresolved link keeps its own status card."""
    return entry["inverter_id"], entry["mppt"], None if entry["mppt"] else entry["status"]


def render_overview(topology):
    strings = {item["string_id"]: item for item in topology["strings"]}
    graph = topology["electrical_topology"]
    lanes = defaultdict(list)
    for link in graph["string_connections"]:
        lanes[port_key(link)].append(link)
    for port in graph["mppts"]:
        lanes.setdefault(port_key(port), [])
    ordered = sorted(lanes, key=lambda key: tuple(part or "\uffff" for part in key))
    row_height, pad, width = 30, 76, 1050
    height = pad + sum(row_height * max(1, len(lanes[key])) + 12 for key in ordered) + 18
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
             '<title>逆变器、MPPT、组串及组件</title>',
             f'<rect width="{width}" height="{height}" fill="#f7f9fc"/>',
             '<g font-family="sans-serif" font-size="13" fill="#172940">']

    def card(x, y, w, value, tip, confirmed=True):
        fill = "#e3effd" if confirmed else "#eee"
        parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="22" rx="4" fill="{fill}"/>')
        parts.append(f'<text x="{x+9}" y="{y+15}"><title>{escape(tip)}</title>{escape(value)}</text>')

    def edge(x, y, right, y2, tip=None, inferred=False):
        middle = (x + right) // 2
        dash = ' stroke-dasharray="6 4"' if inferred else ""
        label = f"<title>{escape(tip)}</title>" if tip else ""
        parts.append(f'<path d="M{x} {y} H{middle} V{y2} H{right}" stroke="#627f9b" fill="none"{dash}>{label}</path>')

    for x, heading in ((20, "逆变器"), (248, "MPPT"), (490, "组串"), (749, "组件（原顺序见拓扑 JSON）")):
        parts.append(f'<text x="{x}" y="44" font-weight="bold">{heading}</text>')
    y = pad
    status_text = {"conflict": "原图冲突", "ambiguous": "接入待复核",
                   "not_stated": "未标逐串接入", "inverter_unknown": "逆变器待确认"}
    device_rows = {}
    for key in ordered:
        inverter, mppt, status = key
        first = y + 11
        if inverter not in device_rows:
            device_rows[inverter] = first
            card(20, y, 155, inverter or "逆变器待确认", inverter or "待核对原图", bool(inverter))
        card(248, y, 176, mppt or status_text[status], mppt or "灰色项目未连接", bool(mppt))
        if mppt:
            edge(175, device_rows[inverter], 248, first)
            if not lanes[key]:
                parts.append(f'<text x="490" y="{y+15}" fill="#536476">无已确认组串</text>')
                y += row_height
        for link in sorted(lanes[key], key=lambda item: item["string_id"]):
            sid = link["string_id"]
            string = strings[sid]
            candidates = " / ".join(link["candidate_mppts"] + link["candidate_inverter_ids"])
            terminal_conflict = link.get("terminal_status") == "conflict"
            if terminal_conflict:
                candidates = "端子冲突 " + " / ".join(link["candidate_terminals"])
            card(490, y, 180, f"{sid} · 端子待复核" if terminal_conflict else sid,
                 candidates or sid, not terminal_conflict)
            modules = string["ordered_module_ids"] or string["member_ids"]
            card(749, y, 265, f"{len(modules)} 块 · {string['status']}", " → ".join(modules))
            if mppt:
                inferred = link["status"] == "inferred"
                edge(424, first, 490, y + 11, f"{sid} 推断接入" if inferred else sid, inferred)
            if modules:
                edge(670, y + 11, 749, y + 11)
            y += row_height
        y += 12
    parts.extend(("</g>", "</svg>"))
    return "\n".join(parts) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topology", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    topology = json.loads(args.topology.read_text(encoding="utf-8"))
    args.out.write_text(render_overview(topology), encoding="utf-8")


if __name__ == "__main__":
    main()
