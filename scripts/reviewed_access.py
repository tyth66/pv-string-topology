"""Attach source-located access evidence read by the agent from current drawings."""

from collections import defaultdict
from pathlib import Path
import re
from unicodedata import normalize

from compile_topology import inverter_options
from evidence_refs import is_locator, matches_ref, matches_rounded_pdf_ref, source_locator
from drawing_regions import ordered_box, overlap
from inspect_source import source_info


def access_pattern(pattern):
    if pattern is None:
        return None
    try:
        parsed = re.compile(pattern)
    except (TypeError, re.error) as exc:
        raise ValueError(f"Invalid access_string_pattern: {exc}") from exc
    if not {"id", "inverter"} <= parsed.groupindex.keys():
        raise ValueError("access_string_pattern requires named id and inverter groups.")
    return parsed


def label_key(value):
    return "".join(normalize("NFKC", value).split()).casefold()


def parsed_mppt_gap(manifest, sid, ref):
    """Find a parser-recorded MPPT gap for the same original table row."""
    if not isinstance(ref, dict):
        return None
    for issue in manifest.get("unresolved", []):
        if issue.get("string_id") != sid or "does not uniquely identify an MPPT" not in issue.get("description", ""):
            continue
        table = issue.get("source_ref")
        if not isinstance(table, dict):
            continue
        if table.get("layout") and table.get("layout") == ref.get("layout") and (
                set(table.get("entity_handles", [])) & set(ref.get("entity_handles", []))):
            return issue
        if table.get("page") and table.get("page") == ref.get("page"):
            if set(table.get("seqnos", [])) & set(ref.get("seqnos", [])):
                return issue
            if ordered_box(table.get("bbox")) and ordered_box(ref.get("bbox")) and (
                    overlap(table["bbox"], ref["bbox"]) or all(
                        table["bbox"][i] <= ref["bbox"][i] and ref["bbox"][i + 2] <= table["bbox"][i + 2]
                        for i in (0, 1))):
                return issue
    return None


def verify_reviewed_access(profile, base=None):
    sources = {}
    access_pattern(profile.get("access_string_pattern"))
    rows = profile.get("reviewed_access", [])
    if not isinstance(rows, list):
        raise ValueError("reviewed_access must be a list")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each reviewed access record must be an object")
        if row.get("status") == "unresolved":
            ids = row.get("candidate_string_ids", [])
            if not isinstance(row.get("description"), str) or not row["description"].strip():
                raise ValueError("Unresolved access needs a description of the source evidence.")
            if not isinstance(ids, list) or any(not isinstance(sid, str) or not sid.strip() for sid in ids):
                raise ValueError("Unresolved access candidate_string_ids must be a list of string IDs.")
        elif row.get("status") == "match_label":
            if not all(isinstance(row.get(key), str) and row[key].strip() for key in ("label_text", "inverter_id")):
                raise ValueError("Exact label matching requires original string text and the original inverter heading.")
            if row.get("plan_ref") and not (isinstance(row.get("association_basis"), str)
                                           and row["association_basis"].strip()):
                raise ValueError("A plan_ref needs the original evidence that links the access row to the physical string.")
        elif not all(isinstance(row.get(key), str) and row[key].strip()
                     for key in ("string_id", "inverter_id", "association_basis")):
            raise ValueError("Reviewed access needs a string ID, an inverter ID and its association evidence.")
        if any(row.get(key) is not None and (not isinstance(row[key], str) or not row[key].strip())
               for key in ("mppt", "terminal")):
            raise ValueError("Reviewed MPPT and terminal must be nonempty strings when provided.")
        ref = row.get("source_ref")
        if not isinstance(ref, dict) or not isinstance(ref.get("file"), str) or not ref["file"].strip():
            raise ValueError("Reviewed access needs a source_ref with a file.")
        path = Path(ref["file"])
        if base is not None:
            path = (base / path).resolve()
        if path not in sources:
            sources[path] = source_info(path)
        source_identity = sources[path]
        if base is None and ref.get("sha256") != source_identity["sha256"]:
            raise ValueError(f"Reviewed access original has changed: {path}. Review it and apply --profile again.")
        if not is_locator(ref):
            raise ValueError("Reviewed access needs a PDF page locator, CAD handles, or an image crop.")
        for name in ("plan_ref", "access_ref"):
            candidate = row.get(name)
            if candidate is not None and not is_locator(candidate):
                raise ValueError(f"Reviewed access {name} needs a page/bbox or CAD handles.")
        if "access_block_ref" in row:
            block = row["access_block_ref"]
            if not isinstance(block, dict) or not is_locator(block):
                raise ValueError("Reviewed access block needs its own crop or entity locator.")
        if row.get("count") is not None and (type(row["count"]) is not int or row["count"] < 1):
            raise ValueError("Reviewed access module count must be a positive integer.")
        field_refs = row.get("field_refs", {})
        if not isinstance(field_refs, dict) or any(not is_locator(ref) for ref in field_refs.values()):
            raise ValueError("Reviewed access field_refs need source locators")
        for candidate in (row.get("source_ref"), row.get("plan_ref"), row.get("access_ref"),
                          row.get("access_block_ref"), *field_refs.values()):
            if isinstance(candidate, dict) and "file" in candidate:
                target = Path(candidate["file"])
                if base is not None:
                    target = (base / target).resolve()
                if target not in sources:
                    sources[target] = source_info(target)
                file_identity = sources[target]
                recorded = candidate.get("sha256")
                if base is None and recorded is not None and recorded != file_identity["sha256"]:
                    raise ValueError(f"Reviewed access source has changed: {target}. "
                                     "Review it and apply --profile again.")
                candidate.update(file_identity)

    unresolved_refs = [row["source_ref"] for row in rows if row.get("status") == "unresolved"]
    for row in rows:
        if row.get("status") == "unresolved":
            continue
        ref = row["source_ref"]
        if any(matches_ref(other, ref) or matches_ref(ref, other) for other in unresolved_refs):
            raise ValueError(f"Reviewed access for {row.get('string_id') or row.get('label_text')} confirms the same source row marked "
                             "unresolved. Keep the unresolved row and cite an independent source row "
                             "or drawing locator for any confirmed access.")


def apply_reviewed_access(manifest, evidence, string_pattern=None, *, rounded_pdf_refs=False):
    labels = {label["string_id"]: label for label in manifest["labels"]}
    original_refs = {sid: source_locator(label.get("source_ref"), manifest["source"]) for sid, label in labels.items()}
    labels_by_page = defaultdict(dict)
    if rounded_pdf_refs:
        for sid, ref in original_refs.items():
            if ref and "page" in ref:
                labels_by_page[ref["page"]][sid] = ref

    def matches_plan(ref, sid):
        observed = original_refs[sid]
        if matches_ref(ref, observed):
            return True
        if not rounded_pdf_refs or not matches_rounded_pdf_ref(ref, observed):
            return False
        return all(other == sid or not (matches_ref(ref, location) or matches_rounded_pdf_ref(ref, location))
                   for other, location in labels_by_page[ref["page"]].items())

    by_printed_id = defaultdict(list)
    for sid, label in labels.items():
        original_id = label.get("original_string_id", sid.partition("@")[0])
        by_printed_id[label_key(original_id)].append(sid)
    pattern = access_pattern(string_pattern)
    known_devices = defaultdict(set)
    for entry in manifest["source"].get("inverter_groups", []):
        known_devices[entry["group_id"]].add(entry["inverter_id"])
    counts = {route["string_id"]: len(route["ordered_module_ids"])
              for route in manifest["routes"] if "ordered_module_ids" in route}
    matched = defaultdict(list)
    issues = manifest["unresolved"]
    for row in evidence:
        sid = row.get("string_id")
        status = row.get("status")
        raw = row.get("label_text")
        parsed = pattern.fullmatch("".join(normalize("NFKC", raw).split())) if pattern and isinstance(raw, str) else None
        lookup = (parsed["id"] or raw) if parsed else raw
        printed = by_printed_id.get(label_key(lookup), []) if isinstance(lookup, str) else []
        claimed_device = row.get("inverter_id")
        selected = printed
        if status == "match_label" and row.get("plan_ref"):
            selected = [key for key in printed if matches_plan(row["plan_ref"], key)]
        elif status == "match_label" and len(printed) > 1:
            # An unknown group can still be the printed row's owner.
            compatible = [key for key in printed if (
                not (devices := known_devices.get(labels[key].get("group_id"))) or claimed_device in devices)]
            if len(compatible) == 1 and known_devices.get(labels[compatible[0]].get("group_id")) == {claimed_device}:
                selected = compatible
        candidate = (selected[0] if len(selected) == 1 else None) if status == "match_label" else (
            sid if sid in labels else printed[0] if len(printed) == 1 else None)
        source_devices = known_devices.get(labels[candidate].get("group_id"), set()) if candidate else set()
        device_disagrees = (parsed is not None and parsed["inverter"] and claimed_device
                            and label_key(parsed["inverter"]) != label_key(claimed_device))
        device_disagrees = device_disagrees or (len(source_devices) == 1 and claimed_device not in source_devices)
        label_disagrees = sid in labels and sid not in printed and (bool(printed) or bool(parsed and parsed["id"]))
        if status == "unresolved" or device_disagrees or label_disagrees or (status == "match_label" and candidate is None):
            fields = ("description", "source_ref", "candidate_string_ids", "label_text",
                      "inverter_id", "mppt", "terminal", "count", "field_refs", "access_block_ref")
            issue = {key: row[key] for key in fields if key in row}
            issue["kind"] = "access_evidence"
            if status != "unresolved":
                issue["reason"] = ("conflicting_access_identity" if device_disagrees or label_disagrees
                                   else "ambiguous_access_string")
                if row.get("plan_ref"):
                    issue["plan_ref"] = row["plan_ref"]
                issue.update(description=("Reviewed access row has conflicting printed string or inverter evidence."
                                          if device_disagrees or label_disagrees else
                                          "Printed string does not identify a unique physical string."),
                             candidate_string_ids=list(dict.fromkeys([*printed, *([sid] if sid in labels else [])])))
            if issue not in issues:
                issues.append(issue)
            continue
        if status == "match_label":
            sid = candidate
            row = {"plan_ref": labels[sid].get("source_ref"),
                   "association_basis": ("Printed string and source-confirmed inverter uniquely identify the physical string."
                                         if len(printed) > 1 else
                                         "Printed string uniquely matches a source-plan string."), **row}
        if sid not in labels or not matches_plan(row.get("plan_ref"), sid):
            issues.append({"description": "Reviewed access has no matching source string locator.",
                           "string_id": sid, "source_ref": row["source_ref"]})
            continue
        gap = parsed_mppt_gap(manifest, sid, row.get("source_ref")) if row.get("mppt") else None
        candidates = (gap or {}).get("candidate_mppt") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        if gap is not None and (row["mppt"] not in candidates or not row.get("field_refs", {}).get("mppt")):
            issue = {"description": f"Reviewed access confirms MPPT {row['mppt']} for {sid} without a "
                                    "per-field locator; the parsed table leaves the MPPT unresolved.",
                     "string_id": sid, "source_ref": row["source_ref"],
                     "candidate_mppt": row["mppt"]}
            if issue not in issues:
                issues.append(issue)
            row = {**row, "mppt": None}
        matched[sid].append(row)

    for sid, rows in matched.items():
        label = labels[sid]
        device_claims = label.setdefault("inverter_claims", [])
        devices = {row["inverter_id"] for row in rows} | {claim["inverter_id"] for claim in device_claims}
        known = known_devices[label.get("group_id")]
        plan = label.setdefault("electrical_assignment", {})
        plan.setdefault("status", "unknown")
        plan.setdefault("mppt", None)
        plan.setdefault("terminal", None)
        plan.setdefault("claims", [])
        ports = {row["mppt"] for row in rows if row.get("mppt")}
        existing = {claim["mppt"] for claim in plan["claims"] if claim.get("mppt")}
        incompatible = bool(ports and existing and ports.isdisjoint(existing))
        if plan.get("status") == "confirmed" and plan.get("mppt") is not None:
            ports.add(plan["mppt"])
        conflict = (len(inverter_options(known, devices)) != 1 or len(ports) > 1
                    or incompatible or plan.get("status") == "conflict")
        for row in rows:
            ref = row["source_ref"]
            field_refs = row.get("field_refs", {})
            raw_label = {"label_text": row["label_text"]} if "label_text" in row else {}
            inverter_ref = field_refs.get("inverter_id", ref)
            if not any(claim.get("inverter_id") == row["inverter_id"] and claim.get("source_ref") == inverter_ref
                       for claim in device_claims):
                device_claims.append({"inverter_id": row["inverter_id"], "source_ref": inverter_ref})
            if row.get("mppt"):
                claim = {"mppt": row["mppt"], "terminal": row.get("terminal"), "source_ref": ref,
                         "association_basis": row["association_basis"], **raw_label}
                if block := row.get("access_block_ref"):
                    locator_keys = ("file", "sha256", "page", "layout", "coordinate_frame")
                    block_identity = {key: ref[key] for key in locator_keys if key in ref}
                    block_identity.update({key: block[key] for key in (*locator_keys, "bbox", "entity_handles", "seqnos")
                                           if key in block})
                    claim["access_block_ref"] = block_identity
                if field_refs:
                    claim["field_refs"] = field_refs
                    if "mppt" in field_refs:
                        claim["mppt_source_ref"] = field_refs["mppt"]
                if not any(existing.get("mppt") == claim["mppt"]
                           and existing.get("terminal") == claim["terminal"]
                           and existing.get("source_ref") == claim["source_ref"] for existing in plan["claims"]):
                    plan["claims"].append(claim)
            if row.get("count") is not None:
                count_ref = field_refs.get("count", ref)
                claims = label.setdefault("count_claims", [])
                if not any(existing.get("count") == row["count"] and existing.get("source_ref") == count_ref
                           for existing in claims):
                    claims.append({"count": row["count"], "source_ref": count_ref, **raw_label})
        if conflict:
            plan.update(status="conflict", mppt=None, terminal=None)
            issues.append({"description": "Reviewed and existing access evidence do not uniquely agree.",
                           "string_id": sid, "source_ref": rows[0]["source_ref"]})
        elif ports:
            mppt, = ports
            terminals = {claim["terminal"] for claim in plan["claims"]
                         if claim.get("mppt") == mppt and claim.get("terminal") is not None}
            plan.update(status="confirmed", mppt=mppt, terminal=next(iter(terminals)) if len(terminals) == 1 else None)
        declared = {claim["count"] for claim in label.get("count_claims", []) if claim["count"] is not None}
        if label.get("expected_count") is not None:
            declared.add(label["expected_count"])
        if declared and sid in counts:
            if declared == {counts[sid]}:
                label["expected_count"] = counts[sid]
            else:
                label["expected_count"] = None
                issues.append({"description": "Reviewed access module counts disagree with the traced string.",
                               "string_id": sid, "traced_count": counts[sid], "count_claims": label["count_claims"]})
