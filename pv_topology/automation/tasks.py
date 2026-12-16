"""Response parsers and decision values for automatic VLM tasks."""

from __future__ import annotations

import re

from pv_topology.contracts.units import EXTRACTION_ROLES, UNIT_DECISIONS as DECISIONS, UNIT_ROLES
from pv_topology.extract.glyph.runs import normalize_glyph_char


def glyph_payload(response: dict, count: int) -> list[str] | None:
    glyphs = response.get("glyphs")
    if not isinstance(glyphs, list) or len(glyphs) != count:
        return None
    parsed = []
    for item in glyphs:
        if not isinstance(item, str) or len(item.strip()) != 1:
            return None
        parsed.append(normalize_glyph_char(item.strip()))
    return parsed


def outline_payload(response: dict, count: int) -> list[dict] | None:
    items = response.get("items")
    if not isinstance(items, list) or len(items) != count:
        return None
    parsed: list[dict | None] = [None] * count
    for item in items:
        if not isinstance(item, dict):
            return None
        index = item.get("index")
        is_module = item.get("is_module")
        reason = item.get("reason")
        if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= count:
            return None
        if not isinstance(is_module, bool):
            return None
        if not isinstance(reason, str) or not reason.strip():
            return None
        if parsed[index - 1] is not None:
            return None
        parsed[index - 1] = {"is_module": is_module, "reason": reason.strip()}
    if any(entry is None for entry in parsed):
        return None
    return parsed


def access_payload(response: dict) -> tuple[list[str] | None, list]:
    if not isinstance(response, dict):
        raise ValueError("接入表响应不是 JSON 对象")
    rows = response.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("接入表响应没有可转录的行")
    if all(isinstance(row, dict) for row in rows):
        return None, rows
    columns = response.get("columns")
    if not isinstance(columns, list) or not columns:
        raise ValueError("接入表响应缺少 columns")
    if not all(isinstance(row, (list, tuple)) for row in rows):
        raise ValueError("接入表 rows 必须是等长数组")
    if any(len(row) != len(columns) for row in rows):
        raise ValueError("接入表 rows 的列数与 columns 不一致")
    return [str(name) for name in columns], rows


def label_payload(response: dict) -> tuple[str, str | None, int | None] | None:
    if not isinstance(response, dict) or response.get("found") is False:
        return None
    raw_text = response.get("label_text")
    text = raw_text.strip() if isinstance(raw_text, str) and raw_text.strip() else None
    raw_id = response.get("string_id")
    string_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
    count = response.get("count")
    if isinstance(count, str) and count.strip().isdigit():
        count = int(count.strip())
    if not (isinstance(count, int) and not isinstance(count, bool) and count > 0):
        count = None
    if string_id is None and text:
        match = re.fullmatch(r"\s*(.+?)\s*\((\d+)\)\s*", text)
        if match:
            string_id = match.group(1).strip()
            if count is None:
                count = int(match.group(2))
        else:
            string_id = text
    if string_id is None:
        return None
    if count is None and text:
        match = re.search(r"\((\d+)\)\s*$", text)
        if match:
            count = int(match.group(1))
    return string_id, text, count


def electrical_payload(response: dict) -> dict[str, str] | None:
    if not isinstance(response, dict) or response.get("found") is False:
        return None
    fields: dict[str, str] = {}
    for key in ("inverter_id", "mppt", "terminal"):
        value = response.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            value = str(value)
        if isinstance(value, str) and value.strip():
            fields[key] = value.strip()
    return fields or None


def overlap_payload(response: dict, candidates: list[str]) -> dict[str, dict] | None:
    items = response.get("units")
    if not isinstance(items, list):
        return None
    parsed: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        unit_id = item.get("unit_id")
        if unit_id not in candidates or unit_id in parsed:
            continue
        decision = item.get("decision")
        if decision not in DECISIONS:
            continue
        duplicate_of = item.get("duplicate_of")
        if duplicate_of in ("", None):
            duplicate_of = None
        if duplicate_of is not None and (duplicate_of not in candidates or duplicate_of == unit_id):
            continue
        reason = item.get("reason")
        reason = reason.strip() if isinstance(reason, str) and reason.strip() else "重叠页复核"
        parsed[unit_id] = {"decision": decision, "duplicate_of": duplicate_of, "reason": reason}
    if set(parsed) != set(candidates) or not any(entry["decision"] == "extract" for entry in parsed.values()):
        return None
    for entry in parsed.values():
        duplicate_of = entry["duplicate_of"]
        if duplicate_of is not None and parsed[duplicate_of]["decision"] != "extract":
            return None
    return parsed


def triage_payload(response: dict, expected: set[str], *, roles: tuple[str, ...] = UNIT_ROLES,
                   extraction_roles: tuple[str, ...] = EXTRACTION_ROLES) -> tuple[dict[str, dict], list[dict]]:
    """Parse a unit-triage response into unit decisions and reportable errors."""
    errors: list[dict] = []
    items = response.get("units")
    if not isinstance(items, list):
        return {}, [{"error": "triage response has no units array"}]
    parsed: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            errors.append({"error": "triage item is not an object"})
            continue
        unit_id = item.get("unit_id")
        if not isinstance(unit_id, str) or unit_id not in expected or unit_id in parsed:
            continue
        decision = item.get("decision")
        if decision not in DECISIONS:
            errors.append({"unit_id": unit_id, "error": f"invalid decision {decision!r}"})
            continue
        raw_roles = item.get("roles") if isinstance(item.get("roles"), list) else []
        parsed_roles = []
        for role in raw_roles:
            if role in roles and role not in parsed_roles:
                parsed_roles.append(role)
        reason = item.get("reason")
        reason = reason.strip() if isinstance(reason, str) and reason.strip() else "自动分图"
        raw_regions = item.get("regions") if isinstance(item.get("regions"), list) else []
        regions = []
        for raw in raw_regions:
            if not isinstance(raw, dict):
                continue
            role = raw.get("role")
            if role not in extraction_roles:
                continue
            regions.append({"role": role, "bounds": raw.get("bounds", raw.get("bbox"))})
        parsed[unit_id] = {"decision": decision, "roles": parsed_roles, "reason": reason, "regions": regions}
    return parsed, errors


def scan_payload(response: dict, candidates: list[str]) -> tuple[dict[str, dict] | None, str | None]:
    """Parse a scan-review response and return an explicit error message when incomplete."""
    items = response.get("units")
    if not isinstance(items, list):
        return None, "scan review response has no units array"
    parsed: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        unit_id = item.get("unit_id")
        decision = item.get("decision")
        if unit_id not in candidates or unit_id in parsed or decision not in DECISIONS:
            continue
        reason = item.get("reason")
        reason = reason.strip() if isinstance(reason, str) and reason.strip() else "扫描页复核"
        parsed[unit_id] = {"decision": decision, "reason": reason}
    if set(parsed) != set(candidates):
        return None, "scan review omitted candidates"
    return parsed, None
