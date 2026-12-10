"""Translate task evidence and publish a versioned representation of extractor results."""

from pathlib import Path

from evidence_refs import is_locator, route_ref
from drawing_regions import ordered_box
from inspect_source import source_info
from pdf_access_tables import pdf_access_specs
from source_locators import contains


VERSION = "1.0"
TASK_VERSION = "2.0"
GATES = ("scope", "holdout", "independent_holdout", "dc", "electrical", "source_count")


class TaskError(ValueError):
    def __init__(self, code, message, field=None):
        super().__init__(message)
        self.code = code
        self.field = field


def fields(value, name, allowed, required=()):
    if not isinstance(value, dict):
        raise TaskError("invalid_task", f"{name} must be an object.")
    if unknown := value.keys() - set(allowed):
        raise TaskError("invalid_task", f"{name} has unknown fields: {', '.join(sorted(unknown))}.")
    if missing := set(required) - value.keys():
        raise TaskError("invalid_task", f"{name} needs: {', '.join(sorted(missing))}.")
    return value


def path_from(base, value):
    if not isinstance(value, str) or not value.strip():
        raise TaskError("invalid_task", "A file or directory path must be a nonempty string.")
    return (base / value).resolve()


def expand_parameters(scope, extraction, mode, pages):
    presets = extraction.get("parameters")
    calibration = extraction.get("calibration", {})
    if (not isinstance(presets, dict) or not isinstance(calibration, dict)
            or "regions" in extraction or "regions" in calibration):
        raise TaskError("invalid_task", "Supply named extraction.parameters and keep geometry in scope.regions.")
    frames = {row["page"]: row["bounds_pt"] for row in pages}
    regions = []
    for index, region in enumerate(scope["regions"], 1):
        if region["decision"] != "extract":
            continue
        name = region.get("parameters")
        if not isinstance(name, str) or not isinstance(options := presets.get(name), dict):
            raise TaskError("invalid_task", f"Scope region {index} needs the name of an extraction.parameters entry.")
        if options.keys() & {"region_id", "page", "pages", "bounds_pt", "layout", "bounds"}:
            raise TaskError("invalid_task", f"Parameter set {name!r} must take page, layout and bounds from scope.regions.")
        if mode == "pdf":
            regions.extend({**options, "page": page, "bounds_pt": region.get("bounds_pt", frames[page])}
                           for page in region["pages"])
        else:
            regions.append({**options, "layout": region["layout"], "bounds": region["bounds"]})
    if mode == "pdf":
        return {**extraction, "calibration": {**calibration, "regions": regions}}
    return {**extraction, "regions": regions}


def identity(base, spec):
    fields(spec, "source", ("path", "sha256"), ("path",))
    path = path_from(base, spec["path"])
    actual = source_info(path)
    if "sha256" in spec and spec["sha256"] != actual["sha256"]:
        raise TaskError("source_changed", f"Source fingerprint differs for {path}.")
    return actual


def public_sources(sources):
    return {key: {"path": identity["file"], "sha256": identity["sha256"],
                  "format": Path(identity["file"]).suffix.lower().lstrip(".")}
            for key, identity in sources.items()}


class Evidence:
    def __init__(self, sources, base):
        self.sources = sources
        self.base = base
        self.default = "drawing" if "drawing" in sources else "main"
        self.ids = {data["file"]: key for key, data in sources.items()}

    def source_id(self, ref):
        sid = ref.get("source_id")
        if "source_id" in ref and (not isinstance(sid, str) or not sid):
            raise TaskError("invalid_evidence_source", "source_id must be a nonempty source ID.")
        if "file" in ref:
            path = str((self.base / ref["file"]).resolve())
            if path not in self.ids:
                raise TaskError("unknown_evidence_source", f"Register this original in reference_sources: {path}.")
            if sid is not None and sid != self.ids[path]:
                raise TaskError("invalid_evidence_source", f"Evidence file conflicts with source_id {sid!r}.")
            sid = self.ids[path]
        if sid is None and "sha256" in ref and ref["sha256"] != self.sources[self.default]["sha256"]:
            matches = [key for key, data in self.sources.items() if data["sha256"] == ref["sha256"]]
            if len(matches) != 1:
                raise TaskError("unknown_evidence_source", "Provide a source_id for this evidence fingerprint.")
            sid = matches[0]
        sid = sid if sid is not None else self.default
        if sid not in self.sources or ref.get("sha256", self.sources[sid]["sha256"]) != self.sources[sid]["sha256"]:
            raise TaskError("invalid_evidence_source", f"Evidence identity does not match source_id {sid!r}.")
        return sid

    def input(self, value, *, key=None):
        """Resolve declarative references to the existing extractors' input convention."""
        if isinstance(value, list):
            return [self.input(item, key=key) for item in value]
        if not isinstance(value, dict):
            return value
        entry = {name: self.input(item, key=name) for name, item in value.items()}
        if "declared_module_count" in entry:
            if "expected_count" in entry or "count" in entry:
                raise TaskError("invalid_task", "Provide one declared module count per record.")
            entry["count" if key in ("access", "count_claims") else "expected_count"] = entry.pop("declared_module_count")
        if ("source_id" in entry or is_locator(entry) or (key and key.endswith(("_ref", "_refs"))
                                                       and ("page" in entry or "layout" in entry))):
            sid = self.source_id(entry)
            if sid not in (self.default, "main") and Path(self.sources[sid]["file"]).suffix.lower() == ".dwg":
                raise TaskError("invalid_evidence_source", "DWG entity references require the registered converted DXF.")
            if sid == "main" and self.default == "drawing" and entry.get("entity_handles"):
                raise TaskError("invalid_evidence_source", "Use source_id drawing for DWG entity handles.")
            explicit = ("file" in entry or sid != self.default
                        or self.default == "drawing" and key in ("access_ref", "access_refs", "access_block_ref"))
            for name in ("source_id", "file", "sha256"):
                entry.pop(name, None)
            if explicit:
                entry.update(self.sources[sid])
            if entry.get("layout") and entry.get("coordinate_frame") == "drawing_xy":
                entry.pop("coordinate_frame")
        if key == "access" and "source_ref" in value:
            ref = entry["source_ref"]
            ref.update(self.sources[self.source_id(value["source_ref"])])
            if "block_bbox" in entry and "access_block_ref" not in entry:
                block = entry.pop("block_bbox")
                if "page" not in ref or not ordered_box(block) or not ordered_box(ref.get("bbox")) or not contains(
                        block, ref["bbox"]):
                    raise TaskError("invalid_review_access", "The original PDF table block must contain its cited row.",
                                    "review.access")
                entry["access_block_ref"] = {key: ref[key] for key in ("file", "sha256", "page", "coordinate_frame")
                                             if key in ref}
                entry["access_block_ref"]["bbox"] = block
        return entry

    def table(self, config):
        config = dict(config)
        if "source_id" in config or "source" in config:
            ref = {key: config.pop(key) for key in ("source_id", "source_sha256", "source") if key in config}
            source_ref = {key: ref[old] for old, key in (("source_id", "source_id"), ("source", "file"),
                                                        ("source_sha256", "sha256")) if old in ref}
            sid = self.source_id(source_ref)
            config.update(source=self.sources[sid]["file"], source_sha256=self.sources[sid]["sha256"])
        return config

    def pdf_calibration(self, config):
        calibration = {key: value for key, value in config.items() if key != "access_table"}
        if "access_table" in config or "access_tables" in config:
            calibration["access_tables"] = [self.table(spec) for spec in pdf_access_specs(config)]
        return calibration

    def output(self, value, *, key=None):
        if isinstance(value, list):
            items = [self.output(item, key=key) for item in value]
            if key == "unresolved":
                for item in items:
                    item["code"] = item.pop("reason", "unresolved_source_issue")
                    item["message"] = item.pop("description")
                    if "source_ref" in item:
                        item.setdefault("source_refs", []).append(item.pop("source_ref"))
                    item.setdefault("source_refs", [])
            return items
        if not isinstance(value, dict):
            return value
        rename = {"expected_count": "declared_module_count", "declared_count": "declared_module_count",
                  "raw_label": "label_text"}
        if key == "count_claims":
            rename["count"] = "declared_module_count"
        entry = {rename.get(name, name): self.output(item, key=name) for name, item in value.items()}
        if (is_locator(value) or (key and key.endswith(("_ref", "_refs"))
                                   and ("page" in value or "layout" in value or "file" in value))):
            entry["source_id"] = self.source_id(value)
            entry.pop("file", None)
            entry.pop("sha256", None)
            if "page" in value:
                entry.setdefault("coordinate_frame", "pdf_display_pt")
            elif "layout" in value:
                entry.setdefault("coordinate_frame", "drawing_xy")
        elif key in ("source", "original_source") and "file" in value:
            entry["source_id"] = self.source_id(value)
            entry.pop("file")
            entry.pop("sha256", None)
        elif key == "conversion" and "log" in entry:
            entry.pop("log")
            entry["log_artifact"] = "conversion_log"
        return entry

    def public_document(self, role, data):
        if role == "coverage":
            doc = coverage_document(data)
        else:
            doc = dict(data)
        if role == "manifest":
            doc["routes"] = [{**route, "source_ref": ref} if (ref := route_ref(route, data["source"])) else route
                             for route in data["routes"]]
        doc = self.output(doc)
        document_type = "pv_string_topology" if role == "topology" else f"pv_topology_{role}"
        doc.update(document_type=document_type, schema_version=VERSION, sources=public_sources(self.sources))
        if role == "validation":
            doc["validation_status"] = doc.pop("status")
            doc["diagnostics"] = [
                {"code": code, "message": message} for name, code in (("errors", "structural_error"),
                                                                      ("review_items", "structural_review"))
                for message in doc.pop(name)
            ]
        elif role == "topology":
            graph = doc.setdefault("electrical_topology", {})
            for key in ("inverters", "mppts", "string_connections"):
                graph.setdefault(key, [])
        for row in doc.get("rows", []) if role == "string_review" else ():
            connection = row["connection"]
            for key in ("inverter_id", "mppt", "terminal", "terminal_status"):
                connection.setdefault(key, None)
            for key in ("candidate_inverter_ids", "candidate_mppts", "candidate_terminals", "claims"):
                connection.setdefault(key, [])
        return doc


def coverage_document(data):
    doc = dict(data)
    if "gates" not in doc:
        gates = {}
        for key in GATES:
            passed = doc.pop(f"{key}_pass")
            status = "not_checked" if passed is None else "pass" if passed else "fail"
            gates[key] = {"status": status, "messages": doc.pop(f"{key}_review", [])}
        doc["gates"] = gates
    doc["delivery_status"] = doc.pop("status")
    return doc
