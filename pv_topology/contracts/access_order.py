"""Read verified access-table order carried by a compiled station snapshot."""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .snapshot import StationSnapshot


def connection_orders(snapshot: StationSnapshot) -> dict[str, int]:
    """Return confirmed 1-based drawing connection positions by string UID."""
    strings = {row["uid"] for row in snapshot.topology.get("strings", [])}
    result: dict[str, int] = {}
    for link in snapshot.topology.get("relations", {}).get("string_connections", []):
        string_uid = link.get("string_uid")
        inverter = link.get("inverter") or {}
        order = link.get("connection_order")
        value = order.get("value") if isinstance(order, Mapping) else None
        if (
            not isinstance(string_uid, str)
            or string_uid not in strings
            or inverter.get("status") != "confirmed"
            or not inverter.get("target_uid")
            or not isinstance(order, Mapping)
            or order.get("status") != "confirmed"
            or type(value) is not int
            or value < 1
        ):
            continue
        result[string_uid] = value
    return result


def access_inverters(snapshot: StationSnapshot) -> set[str]:
    """Return drawing inverter UIDs backed by an access table or terminal diagram."""
    return {
        row["uid"]
        for row in snapshot.topology.get("inverters", [])
        if isinstance(row.get("access_diagram"), Mapping)
        and row["access_diagram"].get("status") == "present"
    }
