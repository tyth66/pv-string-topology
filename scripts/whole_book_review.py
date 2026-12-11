"""Verify the original-drawing census for an autonomous MCP task."""

from pathlib import Path

from compile_topology import arr, nonempty
from evidence_refs import is_locator
from mcp_book_review import observation_first_enabled, revision, string_checks
from source_locators import SourceLocators, contains
from topology_contract import TaskError, fields

BOOK_FIELDS = ("pages", "census", "access_checks", "verified", "inferences", "mppt_unresolved",
               "guided", "source_first", "observation_first", "policy_version", "page_checks",
               "string_checks", "view_checks", "blocker")


def string_ids(value):
    ids = arr(value, "string_ids")
    if not all(nonempty(sid) for sid in ids) or len(ids) != len(set(ids)):
        raise TaskError("invalid_book_review", "Use distinct, nonempty physical string IDs.")
    return set(ids)


class WholeBookReview:
    def __init__(self, evidence, inventory, scope):
        self.evidence = evidence
        self.primary = evidence.default
        self.locators = SourceLocators(evidence.sources[self.primary])
        self.regions = scope.get("regions", [])
        self.targets = []
        for sid, source in evidence.sources.items():
            path = Path(source["file"])
            if path.suffix.lower() == ".dwg":
                continue
            if sid == self.primary:
                pages = inventory.get("pages")
                layouts = inventory.get("layouts")
            elif path.suffix.lower() == ".pdf":
                import pymupdf

                with pymupdf.open(path) as doc:
                    pages = [{"page": number} for number in range(1, len(doc) + 1)]
                layouts = None
            elif path.suffix.lower() == ".dxf":
                from ezdxf import recover

                doc, _ = recover.readfile(path)
                pages, layouts = None, [{"layout": name} for name in doc.layout_names()]
            else:
                pages = layouts = None
            if pages is not None:
                self.targets.extend({"source_id": sid, "page": row["page"]} for row in pages)
            elif layouts is not None:
                self.targets.extend({"source_id": sid, "layout": row["layout"]} for row in layouts)
            else:
                self.targets.append({"source_id": sid})

    @staticmethod
    def key(ref):
        return ref["source_id"], ref.get("page"), ref.get("layout")

    def locate(self, ref):
        if not is_locator(ref):
            raise TaskError("invalid_book_evidence", "Use a locator from the current original drawing.")
        return self.locators.resolve(self.evidence.input(ref))

    def anchor(self, ref):
        return self.evidence.source_id(ref), ref.get("page"), ref.get("layout")

    def location_key(self, ref, location=None):
        if location is None:
            location = self.locate(ref)
        return self.anchor(ref), tuple(location["bbox"] or ()), tuple(location["ids"])

    def distinct_pdf_views(self, checks):
        distinct = set()
        for check in arr(checks, "view_checks"):
            fields(check, "view_checks[]", ("source_refs", "reason"), ("source_refs", "reason"))
            targets = []
            for ref in arr(check["source_refs"], "view_checks[].source_refs"):
                location = self.locate(ref)
                sid, page, _ = self.anchor(ref)
                if sid != self.primary or page is None or location["bbox"] is None:
                    raise TaskError("invalid_book_review", "Cite each compared area on the original PDF.",
                                    "review.whole_book.view_checks")
                targets.append((page, tuple(location["bbox"])))
            if len({page for page, _ in targets}) < 2 or not nonempty(check["reason"]):
                raise TaskError("invalid_book_review", "Distinct views need two original pages and a reason.",
                                "review.whole_book.view_checks")
            distinct.add(frozenset(targets))
        return distinct

    def matching_regions(self, ref, location):
        sid, page, layout = self.anchor(ref)
        if sid != self.primary:
            return []
        result = []
        for index, region in enumerate(self.regions):
            if page is not None and page not in region.get("pages", []):
                continue
            if layout is not None and layout != region.get("layout"):
                continue
            bounds = region.get("bounds_pt", region.get("bounds"))
            if not region.get("remainder") and (bounds is None or
                    location["bbox"] is not None and contains(bounds, location["bbox"])):
                result.append(index)
        return result

    def scope_report(self, pages):
        targets = {self.key(target): target for target in self.targets}
        seen, wiring_regions = set(), set()
        sections = {"wiring": [], "access": [], "continuations": []}
        issues = []
        for entry in arr(pages, "whole_book.pages"):
            fields(entry, "whole_book.pages[]", ("source_ref", "reason", *sections), ("source_ref", "reason"))
            ref = entry["source_ref"]
            key = self.anchor(ref)
            if key not in targets or key in seen or not nonempty(entry["reason"]):
                issues.append(f"{key}: record one reasoned original review for each page or layout.")
                continue
            if key[2] is None or is_locator(ref):
                self.locate(ref)
            seen.add(key)
            for kind, output in sections.items():
                for locator in arr(entry.get(kind, []), f"whole_book.pages[].{kind}"):
                    location = self.locate(locator)
                    anchor = self.anchor(locator)
                    if (kind != "continuations" and anchor != key) or anchor not in targets:
                        issues.append(f"{key}: {kind} refers to the wrong page or layout {anchor}.")
                        continue
                    output.append(self.evidence.output(locator))
                    matching = self.matching_regions(locator, location)
                    if kind in ("wiring", "continuations"):
                        extracts = [index for index in matching if self.regions[index]["decision"] == "extract"]
                        if key[1:] == (None, None) and anchor == key and not self.regions:
                            continue  # The primary bitmap is reviewed as one image.
                        if not extracts:
                            issues.append(f"{anchor}: {kind} evidence lies outside the extraction scope.")
                        if kind == "wiring":
                            wiring_regions.update(extracts)
                    elif anchor[0] == self.primary and self.regions and not any(
                            self.regions[index]["decision"] != "exclude" for index in matching):
                        # A reference remainder can include an access table outside explicit regions.
                        remaining = not matching and any(region.get("remainder") and region["decision"] == "reference"
                            and (anchor[1] in region.get("pages", []) or
                                 anchor[2] is not None and anchor[2] == region.get("layout"))
                            for region in self.regions)
                        if not remaining:
                            issues.append(f"{anchor}: an access table lacks a non-excluded scope decision.")
        missing = [target for key, target in targets.items() if key not in seen]
        if missing:
            issues.append(f"{len(missing)} original pages or layouts still need review. Submit one review.whole_book.pages "
                          "entry per page and layout. See missing_pages.")
        for index, region in enumerate(self.regions):
            if region["decision"] == "extract" and index not in wiring_regions:
                issues.append(f"Scope region {index + 1}: no original wiring entered in the whole-book review.")
        if not sections["wiring"] and not missing:
            issues.append("Locate each original wiring area before extraction.")
        return {"targets": self.targets, "missing_pages": missing, **sections, "issues": issues}

    def reconciliation(self, report, review, fingerprint, topology, rows, coverage, scanned_partial,
                       *, manifest=None, configuration=None):
        rows_by_id = {row["string_id"]: row for row in rows}
        review_report = {**report, "draft_sha256": fingerprint, "issues": list(report["issues"])}
        issues = review_report["issues"]
        if review.get("guided"):
            unchecked_pages = [row["target"] for row in report["guided_pages"] if row["status"] != "checked"]
            if unchecked_pages:
                issues.append(f"{len(unchecked_pages)} original pages or layouts still need matched second reads.")
            if report["continuation_gaps"]:
                issues.append("Register the destination wiring areas for continuations. See continuation_gaps.")
        zones = {}
        for ref in report["wiring"]:
            location = self.locate(ref)
            key = self.location_key(ref, location)
            if key in zones:
                issues.append("Register each original wiring area once.")
            zones[key] = (ref, location)
        zone_ids = {key: set() for key in zones}
        string_zones = {}
        outside = []
        for row in rows:
            ref = row["route_ref"]
            if ref is None and observation_first_enabled(review):
                ref = row["label_ref"]
            if not ref:
                outside.append(row["string_id"])
                continue
            location = self.locate(ref)
            matches = [key for key, (zone, bound) in zones.items()
                       if self.anchor(zone) == self.anchor(ref) and
                       (bound["bbox"] is None or location["bbox"] is not None
                        and contains(bound["bbox"], location["bbox"]))]
            if len(matches) != 1:
                outside.append(row["string_id"])
            else:
                zone_ids[matches[0]].add(row["string_id"])
                string_zones[row["string_id"]] = zones[matches[0]][0]
        if outside:
            issues.append(f"Draft strings outside a unique reviewed wiring area: {', '.join(outside)}.")
        census = {}
        for row in arr(review.get("census", []), "whole_book.census"):
            fields(row, "census[]", ("source_ref", "string_ids"), ("source_ref", "string_ids"))
            key = self.location_key(row["source_ref"])
            if key not in zones or key in census:
                issues.append("Census must identify each registered wiring area exactly once.")
                continue
            census[key] = string_ids(row["string_ids"])
        mismatches = []
        for key, (ref, _) in zones.items():
            if key not in census:
                mismatches.append({"source_ref": ref, "status": "needs_census"})
                continue
            missing, extra = sorted(census[key] - zone_ids[key]), sorted(zone_ids[key] - census[key])
            if missing or extra or not census[key]:
                mismatches.append({"source_ref": ref, "original_only": missing, "draft_only": extra,
                                   "status": "recheck"})
        if mismatches:
            affected = sorted({sid for item in mismatches for name in ("original_only", "draft_only")
                               for sid in item.get(name, [])})
            issues.append(f"{len(mismatches)} wiring areas need original-to-draft reconciliation."
                          + (f" Differing strings: {', '.join(affected)}." if affected else ""))
        review_report["census_gaps"] = mismatches
        access = {self.location_key(ref): ref for ref in report["access"]}
        checked = set()
        for row in arr(review.get("access_checks", []), "whole_book.access_checks"):
            fields(row, "access_checks[]", ("source_ref", "reason"), ("source_ref", "reason"))
            key = self.location_key(row["source_ref"])
            if key not in access or key in checked or not nonempty(row["reason"]):
                issues.append("Access recheck needs one reasoned decision per registered original access area.")
            checked.add(key)
        access_gaps = [ref for key, ref in access.items() if key not in checked]
        if access_gaps:
            issues.append(f"{len(access_gaps)} original access areas still need a second check.")
        review_report["access_gaps"] = access_gaps
        access_areas = [(self.anchor(ref), self.locate(ref)) for ref in access.values()]
        known_blocks = {self.location_key(ref): ref for row in rows for claim in row["connection"].get("claims", [])
                        if (ref := claim.get("access_block_ref"))}
        unregistered_blocks = []
        for ref in known_blocks.values():
            location = self.locate(ref)
            if not any(self.anchor(ref) == anchor and
                       (set(location["ids"]) & set(area["ids"]) or
                        location["bbox"] is not None and area["bbox"] is not None
                        and contains(area["bbox"], location["bbox"]))
                       for anchor, area in access_areas):
                unregistered_blocks.append(ref)
        if unregistered_blocks:
            issues.append("Register original access blocks cited by the draft. See unregistered_access_blocks.")
        review_report["unregistered_access_blocks"] = unregistered_blocks

        review_report["mppt"] = self.mppt_decisions(review, topology, rows_by_id, issues)
        if review.get("guided"):
            checks = string_checks(self, review, review_report, topology, rows, manifest, configuration, string_zones)
            review_report["guided_strings"] = checks
            checked_ids = {item["string_id"] for item in checks if item["status"] == "checked"}
            review_report["path_unresolved"] = {item["string_id"]: item["path_unresolved"] for item in checks
                                                if "path_unresolved" in item}
        else:
            verified = fields(review.get("verified", {}), "whole_book.verified", ("draft_sha256", "string_ids"))
            checked_ids = (string_ids(verified.get("string_ids", []))
                           if verified.get("draft_sha256") == fingerprint else set())
        partial = scanned_partial | review_report.get("path_unresolved", {}).keys()

        review_report["scanned_partial_strings"] = sorted(scanned_partial)
        gates = coverage["gates"]
        region_counts = coverage.get("region_module_counts", {}).values()
        bad_counts = gates["source_count"]["status"] == "fail" or any(
            counts["expected"] is not None and counts["expected"] != counts["observed"] for counts in region_counts)
        if (not rows or not topology["modules"] or topology["unassigned_module_ids"]
                or topology["conflicting_module_ids"] or bad_counts or (gates["dc"]["status"] == "fail" and not partial)):
            issues.append("The draft does not give every inventoried module one ordered string membership.")
        count_conflicts = []
        connection_gaps = []
        for row in rows:
            sid = row["string_id"]
            if not row["label_ref"] or (sid not in partial and (not row["route_ref"] or not row["ordered_module_ids"])):
                issues.append(f"{sid}: original label, route and ordered membership must all be resolved.")
            else:
                self.locate(row["label_ref"])
            connection = row["connection"]
            if (sid not in partial and row["declared_module_count"] is not None
                    and row["declared_module_count"] != row["module_count"]):
                issues.append(f"{sid}: resolve the original component-count discrepancy.")
            if row["ordered_module_ids"]:
                differing = [claim for claim in row["count_claims"]
                             if claim["declared_module_count"] != row["module_count"]]
                if differing:
                    count_conflicts.append({"string_id": sid, "traced_count": row["module_count"],
                                            "claims": differing, "route_ref": row["route_ref"]})
            if not connection.get("inverter_id") or not connection["inverter_refs"]:
                decision_refs = review_report["mppt"].get(sid, {}).get("source_refs", [])
                refs = [ref for ref in (row["label_ref"], row["route_ref"],
                                        *(claim.get("source_ref") for claim in connection.get("claims", [])),
                                        *decision_refs)
                        if ref]
                if refs:
                    for ref in refs:
                        self.locate(ref)
                    connection_gaps.append({
                        "string_id": sid, "code": "inverter_unresolved",
                        "message": f"{sid}: inverter attribution is unresolved; the string is delivered without an "
                                   "inverter or MPPT.",
                        "source_refs": list({revision(ref): ref for ref in refs}.values()),
                        "impact": ["inverter", "mppt"],
                    })
                else:
                    issues.append(f"{sid}: inverter attribution needs original evidence.")
            else:
                for ref in connection["inverter_refs"]:
                    self.locate(ref)
        review_report["count_conflicts"] = count_conflicts
        review_report["connection_gaps"] = connection_gaps
        unchecked = sorted(set(rows_by_id) - checked_ids)
        if unchecked or checked_ids - rows_by_id.keys():
            issues.append(f"Verify physical strings against this draft: {', '.join(unchecked) or 'remove unknown IDs'}.")
        review_report["unverified_strings"] = unchecked
        return review_report

    def mppt_decisions(self, review, topology, rows, issues):
        decisions = {}
        graph = topology["electrical_topology"]
        for item in arr(review.get("mppt_unresolved", []), "whole_book.mppt_unresolved"):
            fields(item, "mppt_unresolved[]", ("string_ids", "reason", "source_refs"),
                   ("string_ids", "reason", "source_refs"))
            refs = arr(item["source_refs"], "mppt_unresolved[].source_refs")
            if not refs or not nonempty(item["reason"]):
                raise TaskError("invalid_book_review", "Unresolved MPPT needs a reason and original evidence.")
            for ref in refs:
                self.locate(ref)
            for sid in string_ids(item["string_ids"]):
                if sid not in rows or sid in decisions or rows[sid]["connection"].get("mppt"):
                    issues.append(f"{sid}: only an unconfirmed string can have one unresolved MPPT decision.")
                    continue
                decisions[sid] = {"status": "unresolved", "mppt": None, "reason": item["reason"],
                                  "source_refs": refs, "candidates": rows[sid]["connection"].get("candidate_mppts", [])}
        for item in arr(review.get("inferences", []), "whole_book.inferences"):
            fields(item, "inferences[]", ("string_id", "candidates", "constraints"),
                   ("string_id", "candidates", "constraints"))
            sid, candidates = item["string_id"], item["candidates"]
            if not nonempty(sid) or sid not in rows or sid in decisions or rows[sid]["connection"].get("mppt"):
                issues.append(f"{sid}: inference must target one unconfirmed draft string, once.")
                continue
            connection = rows[sid]["connection"]
            if not connection["inverter_id"]:
                issues.append(f"{sid}: MPPT inference needs an identified inverter; record an unresolved MPPT instead.")
                continue
            if not isinstance(candidates, dict) or not candidates or not all(nonempty(mppt) for mppt in candidates):
                raise TaskError("invalid_book_review", f"{sid}: enumerate original candidate ports and their locators.")
            known = {port["mppt"] for port in graph["mppts"] if port["inverter_id"] == connection.get("inverter_id")}
            known.update(connection.get("candidate_mppts", []))
            if known - candidates.keys():
                issues.append(f"{sid}: inference omits known candidate ports {sorted(known - candidates.keys())}.")
                continue
            for ref in candidates.values():
                self.locate(ref)
            remaining = set(candidates)
            constraints = arr(item["constraints"], "inferences[].constraints")
            excluded = []
            for constraint in constraints:
                fields(constraint, "constraints[]", ("allowed", "source_refs", "reason"),
                       ("allowed", "source_refs", "reason"))
                allowed = string_ids(constraint["allowed"])
                refs = arr(constraint["source_refs"], "constraints[].source_refs")
                if not refs or not nonempty(constraint["reason"]) or allowed - candidates.keys():
                    raise TaskError("invalid_book_review", f"{sid}: each constraint needs original evidence, reason and candidate IDs.")
                for ref in refs:
                    self.locate(ref)
                excluded.extend({"mppt": mppt, "reason": constraint["reason"], "source_refs": refs}
                                for mppt in sorted(remaining - allowed))
                remaining &= allowed
            decision = {"candidates": candidates, "constraints": constraints, "excluded": excluded,
                        "remaining": sorted(remaining)}
            if constraints and len(remaining) == 1:
                decisions[sid] = {**decision, "status": "inferred", "mppt": next(iter(remaining))}
            else:
                decisions[sid] = {**decision, "status": "unresolved", "mppt": None,
                                  "reason": "Original constraints leave no unique MPPT."}
        missing = sorted(sid for sid, row in rows.items() if not row["connection"].get("mppt") and sid not in decisions)
        if missing:
            issues.append(f"Record original inference or a reason for unresolved MPPT: {', '.join(missing)}.")
        return decisions


def apply_mppt_decisions(topology, decisions):
    graph = topology["electrical_topology"]
    ports = {(port["inverter_id"], port["mppt"]) for port in graph["mppts"]}
    for row in graph["string_connections"]:
        if row["string_id"] not in decisions:
            continue
        decision = decisions[row["string_id"]]
        if decision["status"] == "unresolved":
            row["mppt_review"] = decision
            continue
        mppt, inverter = decision["mppt"], row["inverter_id"]
        row.update(mppt=mppt, status="inferred", inference=decision, candidate_mppts=[])
        if (inverter, mppt) not in ports:
            graph["mppts"].append({"inverter_id": inverter, "mppt": mppt,
                                   "source_refs": [decision["candidates"][mppt]]})
            ports.add((inverter, mppt))


def apply_book_review(topology, review):
    apply_mppt_decisions(topology, review["mppt"])
    for gap in review.get("connection_gaps", []):
        topology["unresolved"].append({"code": gap["code"], "string_id": gap["string_id"],
                                       "message": gap["message"], "source_refs": gap["source_refs"],
                                       "impact": gap.get("impact", [])})
    for sid, gap in review.get("path_unresolved", {}).items():
        topology["unresolved"].append({"code": "original_path_unresolved", "string_id": sid,
                                       "field": gap["field"], "description": gap["reason"], "message": gap["reason"],
                                       "source_refs": gap["source_refs"]})
    topology["summary"]["unresolved_issue_count"] = len(topology["unresolved"])
