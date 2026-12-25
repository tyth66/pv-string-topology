"""Read verified access-table order carried by a compiled station snapshot."""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .snapshot import StationSnapshot


def confirmed_connection_order(link: Mapping) -> int | None:
    """Only an order on a known inverter identifies an input position."""
    if "source_checks" in link and link["source_checks"].get("connection_order") != "supported":
        return None
    inverter = link.get("inverter") or {}
    order = link.get("connection_order")
    if (inverter.get("status") != "confirmed" or not inverter.get("target_uid")
            or not isinstance(order, Mapping) or order.get("status") != "confirmed"):
        return None
    value = order.get("value")
    return value if type(value) is int and value > 0 else None


def connection_orders(snapshot: StationSnapshot) -> dict[str, int]:
    """Return confirmed 1-based drawing connection positions by string UID."""
    strings = {row["uid"] for row in snapshot.topology.get("strings", [])}
    result: dict[str, int] = {}
    for link in snapshot.topology.get("relations", {}).get("string_connections", []):
        string_uid = link.get("string_uid")
        value = confirmed_connection_order(link)
        if isinstance(string_uid, str) and string_uid in strings and value is not None:
            result[string_uid] = value
    return result


def access_inverters(snapshot: StationSnapshot) -> set[str]:
    """An unread access sheet also precludes label-based confirmation."""
    # Older snapshots do not distinguish access sheets from other reference pages.
    unsurveyed = any(unit["decision"] in {"pending", "reference"} for unit in snapshot.evidence.get("units", ()))
    default = "pending" if unsurveyed else "absent"
    return {
        row["uid"]
        for row in snapshot.topology.get("inverters", [])
        if row.get("access_diagram", {}).get("status", default) != "absent"
    }


def survey_access(scope, drawing, inverters):
    """Record survey coverage independently of whether any positions were decoded."""
    pending = []
    for unit in scope["units"]:
        key = unit["unit_id"]
        decision = scope["decisions"].get(key, {})
        signals = unit["signals"]
        roles = decision.get("roles", ())
        if decision.get("decision", "pending") == "pending" or "access" in roles or "system" in roles and (
            signals.get("mppt_tokens") or signals.get("access_headings")
            or signals.get("access_title_hints") and signals.get("raster_fraction")
        ):
            pending.append(drawing.observe({"unit_id": key}, "接入图仍需逐台核对"))
    for inverter in inverters:
        if "access_diagram" not in inverter:
            inverter["access_diagram"] = dict(
                status="pending" if pending else "absent",
                basis="存在尚未解析的接入图" if pending else "本册未发现该逆变器的接入图",
                evidence_uids=sorted(pending or inverter["evidence_uids"]),
            )
