"""Validated device snapshot and active string ranking contract."""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .drawing import encode


_DECIMAL_ID = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class DeviceSnapshot:
    plant_id: str
    version: str
    inverters: list[dict[str, Any]]
    raw: dict[str, Any]


def _required(mapping: dict[str, Any], key: str, path: str) -> Any:
    if key not in mapping:
        raise ValueError(f"{path}.{key} is required")
    return mapping[key]


def _object(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    return value


def _array(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be an array")
    return value


def _identifier(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value


def _station_id(value: Any, path: str) -> str:
    if isinstance(value, bool):
        raise ValueError(f"{path} must be an integer or decimal string")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{path} must be a non-negative integer")
        return str(value)
    if isinstance(value, str) and _DECIMAL_ID.fullmatch(value):
        return str(int(value))
    raise ValueError(f"{path} must be an integer or decimal string")


def _positive_int(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{path} must be a positive integer")
    return value


def _optional_text(item: dict[str, Any], key: str, path: str) -> None:
    if key in item and not isinstance(item[key], str):
        raise ValueError(f"{path}.{key} must be a string")


def _optional_count(item: dict[str, Any], path: str) -> None:
    if "componentCount" not in item or item["componentCount"] is None:
        return
    value = item["componentCount"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{path}.componentCount must be a non-negative integer or null")


def _validate_inverter(inverter: Any, path: str) -> tuple[str, set[str], set[str]]:
    item = _object(inverter, path)
    inverter_id = _identifier(_required(item, "id", path), f"{path}.id")
    structure_ids = {inverter_id}
    for key in ("sn", "name", "model"):
        _optional_text(item, key, path)

    mppts = _array(_required(item, "mppts", path), f"{path}.mppts")
    mppt_ids: set[str] = set()
    mppt_numbers: set[int] = set()
    string_ids: set[str] = set()
    for mppt_index, raw_mppt in enumerate(mppts):
        mppt_path = f"{path}.mppts[{mppt_index}]"
        mppt = _object(raw_mppt, mppt_path)
        mppt_id = _identifier(_required(mppt, "id", mppt_path), f"{mppt_path}.id")
        if mppt_id in mppt_ids:
            raise ValueError(f"{mppt_path}.id duplicates an MPPT id in {path}")
        if mppt_id in structure_ids:
            raise ValueError(f"{mppt_path}.id duplicates a physical structure id in {path}")
        mppt_ids.add(mppt_id)
        structure_ids.add(mppt_id)
        _optional_text(mppt, "name", mppt_path)
        mppt_no = _positive_int(_required(mppt, "mpptNo", mppt_path), f"{mppt_path}.mpptNo")
        if mppt_no in mppt_numbers:
            raise ValueError(f"{mppt_path}.mpptNo duplicates an MPPT number in {path}")
        mppt_numbers.add(mppt_no)

        strings = _array(_required(mppt, "strings", mppt_path), f"{mppt_path}.strings")
        for string_index, raw_string in enumerate(strings):
            string_path = f"{mppt_path}.strings[{string_index}]"
            string = _object(raw_string, string_path)
            string_id = _identifier(_required(string, "id", string_path), f"{string_path}.id")
            if string_id in string_ids:
                raise ValueError(f"{string_path}.id duplicates a string id in {path}")
            if string_id in structure_ids:
                raise ValueError(f"{string_path}.id duplicates a physical structure id in {path}")
            string_ids.add(string_id)
            structure_ids.add(string_id)
            _optional_text(string, "name", string_path)
            is_main = _required(string, "isMain", string_path)
            if not isinstance(is_main, bool):
                raise ValueError(f"{string_path}.isMain must be a boolean")
            _positive_int(_required(string, "stringNo", string_path), f"{string_path}.stringNo")
            _optional_count(string, string_path)
    return inverter_id, mppt_ids, string_ids


def _canonical_mppt(mppt: dict[str, Any]) -> dict[str, Any]:
    item = deepcopy(mppt)
    item["strings"] = sorted(item["strings"], key=lambda string: string["id"])
    return item


def _content_version(inverters: list[dict[str, Any]]) -> str:
    canonical = []
    for inverter in inverters:
        item = deepcopy(inverter)
        item["mppts"] = sorted((_canonical_mppt(mppt) for mppt in item["mppts"]),
                                key=lambda mppt: mppt["id"])
        canonical.append(item)
    canonical.sort(key=lambda inverter: inverter["id"])
    try:
        encoded = encode(canonical)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"device structure must contain canonical JSON values: {exc}") from exc
    return hashlib.sha256(encoded).hexdigest()


def read_devices(payload: dict, plant_id: str) -> DeviceSnapshot:
    """Validate one device response and freeze its canonical content digest."""
    raw = deepcopy(_object(payload, "payload"))
    requested_plant = _station_id(plant_id, "plant_id")
    if _station_id(_required(raw, "plant_id", "payload"), "payload.plant_id") != requested_plant:
        raise ValueError("payload.plant_id does not match the requested plant_id")

    result = _object(_required(raw, "result", "payload"), "result")
    code = _required(result, "code", "result")
    if isinstance(code, bool) or not isinstance(code, int) or code != 200:
        raise ValueError("result.code must be 200")
    if _required(result, "message", "result") != "success":
        raise ValueError("result.message must be success")

    data = _object(_required(result, "data", "result"), "result.data")
    if _station_id(_required(data, "ref_plant_id", "result.data"), "result.data.ref_plant_id") != requested_plant:
        raise ValueError("result.data.ref_plant_id does not match the requested plant_id")

    structure = _object(
        _required(data, "electrical_structure", "result.data"),
        "result.data.electrical_structure",
    )
    if _station_id(_required(structure, "plantId", "result.data.electrical_structure"),
                   "result.data.electrical_structure.plantId") != requested_plant:
        raise ValueError("result.data.electrical_structure.plantId does not match the requested plant_id")
    source_version = _required(structure, "version", "result.data.electrical_structure")
    if not isinstance(source_version, str) or not source_version.strip():
        raise ValueError("result.data.electrical_structure.version must be a non-empty string")

    raw_inverters = _array(
        _required(structure, "inverters", "result.data.electrical_structure"),
        "result.data.electrical_structure.inverters",
    )
    inverter_ids: set[str] = set()
    structure_ids: set[str] = set()
    for index, raw_inverter in enumerate(raw_inverters):
        path = f"result.data.electrical_structure.inverters[{index}]"
        inverter_id, current_mppts, current_strings = _validate_inverter(raw_inverter, path)
        if inverter_id in inverter_ids:
            raise ValueError(f"{path}.id duplicates an inverter id in the snapshot")
        if inverter_id in structure_ids:
            raise ValueError(f"{path}.id duplicates a physical structure id in the snapshot")
        if current_mppts.intersection(structure_ids) or current_strings.intersection(structure_ids):
            raise ValueError(f"{path} contains a physical structure id already used in the snapshot")
        inverter_ids.add(inverter_id)
        structure_ids.add(inverter_id)
        structure_ids.update(current_mppts)
        structure_ids.update(current_strings)

    inverters = sorted((deepcopy(inverter) for inverter in raw_inverters),
                       key=lambda inverter: inverter["id"])
    return DeviceSnapshot(
        plant_id=requested_plant,
        version=_content_version(inverters),
        inverters=inverters,
        raw=raw,
    )


def ranked_strings(inverter: dict) -> list[dict]:
    """Return active strings ordered by numeric stringNo with inverter and MPPT ranks."""
    _validate_inverter(inverter, "inverter")
    rows = []
    seen_numbers: set[int] = set()
    for mppt in inverter["mppts"]:
        for string in mppt["strings"]:
            if not string["isMain"]:
                continue
            string_no = string["stringNo"]
            if string_no in seen_numbers:
                raise ValueError(f"duplicate active stringNo {string_no} in inverter")
            seen_numbers.add(string_no)
            rows.append({
                "id": string["id"],
                "stringNo": string_no,
                "mppt_id": mppt["id"],
                "mpptNo": mppt["mpptNo"],
                "componentCount": string.get("componentCount"),
                "active_rank": 0,
                "mppt_active_rank": 0,
            })
    rows.sort(key=lambda row: row["stringNo"])
    mppt_ranks: dict[str, int] = {}
    for active_rank, row in enumerate(rows, 1):
        mppt_active_rank = mppt_ranks.get(row["mppt_id"], 0) + 1
        mppt_ranks[row["mppt_id"]] = mppt_active_rank
        row["active_rank"] = active_rank
        row["mppt_active_rank"] = mppt_active_rank
    return rows
