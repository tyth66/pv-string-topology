"""Device coverage and independent labels for the published device tree."""

from collections import Counter, defaultdict


def validate_association_truth(truth: dict) -> None:
    if not isinstance(truth, dict):
        raise ValueError("Association truth must be keyed by device string id")
    for device_id, spec in truth.items():
        if not isinstance(device_id, str) or not device_id.strip() or not isinstance(spec, dict):
            raise ValueError("Expected device string id and label object")
        if spec.keys() - {"original_code", "drawing_string_uid"}:
            raise ValueError(f"Unknown fields in association truth for {device_id}")
        if not isinstance(spec.get("original_code"), str) or not spec["original_code"].strip():
            raise ValueError(f"Association truth for {device_id} needs original_code")
        if "drawing_string_uid" in spec and (
                not isinstance(spec["drawing_string_uid"], str) or not spec["drawing_string_uid"].strip()):
            raise ValueError(f"Invalid drawing_string_uid for {device_id}")


def evaluate_association(mapping: dict, projection: dict, truth: dict | None = None) -> dict:
    """Count only independently labeled strings. A repeated code alone cannot prove identity."""
    codes: dict[str, list[str]] = defaultdict(list)
    for uid, row in mapping["strings"].items():
        if row["original_code"]:
            codes[row["original_code"]].append(uid)
    repeated = {code: sorted(ids) for code, ids in codes.items() if len(ids) > 1}
    statuses: Counter[str] = Counter()
    seen: set[str] = set()
    modules: set[str] = set()
    confirmed = {}
    for inverter in projection["inverters"]:
        for mppt in inverter["mppts"]:
            for string in mppt["strings"]:
                key = string["id"]
                if key in seen:
                    raise ValueError(f"Duplicate projected device string {key}")
                seen.add(key)
                link = string["association"]
                status = link["status"]
                if status not in {"confirmed", "candidate", "unmatched", "idle"} or (
                        (status == "idle") != (string["isMain"] is False)):
                    raise ValueError(f"Invalid status on device string {key}")
                statuses[status] += 1
                if status != "confirmed":
                    if any(item.get("module_uids") or item.get("component_ids_by_module_uid")
                           for item in [link, *link["candidates"]]) or link.get("device_string_id") is not None:
                        kind = "Idle" if status == "idle" else "Unconfirmed"
                        raise ValueError(f"{kind} device string {key} has an attachment")
                    continue
                for mid in link["module_uids"] or []:
                    if mid in modules:
                        raise ValueError(f"Duplicate module attachment: {mid}")
                    modules.add(mid)
                confirmed[key] = link
    expected = {row["device_string_id"]: row for row in mapping["strings"].values() if row["status"] == "confirmed"}
    if confirmed != expected or len(expected) != sum(r["status"] == "confirmed" for r in mapping["strings"].values()):
        raise ValueError("Projection confirmations do not match mapping confirmations")
    summary = mapping["summary"]
    counts = dict(active_strings=len(seen) - statuses["idle"], drawing_strings=len(mapping["strings"]),
                  confirmed_strings=len(confirmed), attached_modules=len(modules))
    if any(summary[k] != value for k, value in counts.items()):
        raise ValueError("Association summary does not match projection")
    coverage = dict(summary, idle_strings=statuses["idle"], candidate_strings=statuses["candidate"],
                    unmatched_strings=statuses["unmatched"], repeated_original_codes=repeated)
    if truth is not None:
        validate_association_truth(truth)
    if not truth:
        return dict(coverage=coverage, metrics=None)

    correct = 0
    wrong, missing, ambiguous = [], [], []
    for device, spec in sorted(truth.items()):
        link = confirmed.get(device)
        if link is None:
            missing.append(device)
        elif any(link[field] != value for field, value in spec.items()):
            wrong.append(device)
        elif spec["original_code"] in repeated and "drawing_string_uid" not in spec:
            ambiguous.append(device)
        else:
            correct += 1
    return dict(coverage=coverage, metrics=dict(labeled_strings=len(truth), correct=correct,
                wrong_confirmed=wrong, missing=missing, ambiguous=ambiguous))
