"""UID-based station state shared by candidate review, queries and publication."""
from typing import Any

from collections import Counter
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256

from .devices import LEVELS
from .drawing import encode


def delivery_quality(issues):
    return {
        "status": "completed_with_unresolved" if issues else "completed",
        "unresolved_count": len(issues),
    }


def series_edges(series):
    order = series["ordered_module_uids"]
    segments = [order] if order else series["confirmed_segments"]
    for segment in segments:
        yield from zip(segment, segment[1:])


def topology_summary(topology):
    series = topology["relations"]["series"]
    return dict(
        module_count=len(topology["modules"]),
        assigned_module_count=len({mid for row in series for mid in row["module_uids"]}),
        string_count=len(topology["strings"]),
        series_edge_count=sum(1 for row in series for _ in series_edges(row)),
        **{level + "_count": len(topology[level + "s"]) for level in LEVELS},
    )


def connection_fields(relations, devices):
    """Resolve confirmed device references for both compact inspection and scoring."""
    codes = {d["uid"]: d["original_code"] for level in LEVELS for d in devices[level + "s"]}
    result = {}
    for link in relations["string_connections"]:
        row = {}
        for level in LEVELS:
            target = link[level]
            status = target["status"]
            row[level + "_status"] = status
            field = "inverter_id" if level == "inverter" else level
            row[field] = codes[target["target_uid"]] if status == "confirmed" else None
        result[link["string_uid"]] = row
    return result


@dataclass(frozen=True)
class StationSnapshot:
    topology: dict
    evidence: dict
    issues: dict
    report: dict

    def bodies(self):
        return {"topology": self.topology, "issues": self.issues, "evidence": self.evidence, "report": self.report}

    def version(self, job_id, created_at):
        return sha256(encode([job_id, created_at, self.bodies()])).hexdigest()

    @cached_property
    def _index(self):
        relations = self.topology["relations"]
        strings = {s["uid"]: s for s in self.topology["strings"]}
        return {
            "modules": {m["uid"]: m for m in self.topology["modules"]},
            "series": {r["string_uid"]: r for r in relations["series"]},
            "links": {r["string_uid"]: r for r in relations["string_connections"]},
            "evidence": {e["uid"]: e for e in self.evidence["evidence"]},
            "strings": strings,
            "string_order": sorted(strings),
        }

    @cached_property
    def _issues_by_ref(self):
        result: dict[Any, list[int]] = {}
        for index, issue in enumerate(self.issues["issues"]):
            for target in dict.fromkeys((issue["target_uid"], *issue["related_uids"])):
                result.setdefault(target, []).append(index)
        return result

    def warm_indexes(self):
        """Build lazy lookup indexes before the snapshot size is accounted."""
        _ = self._index
        _ = self._issues_by_ref

    def strings(self, page, size, *, string_uid=None):
        strings = self._index["strings"]
        if string_uid is not None:
            if string_uid not in strings:
                raise ValueError("Unknown station string UID")
            return {"item": self._string_item(string_uid)}
        total = len(strings)
        if type(page) is not int or type(size) is not int or page < 1 or size < 1:
            raise ValueError("Invalid station page")
        offset = (page - 1) * size
        if offset and offset >= total:
            raise ValueError("Invalid station page")
        return {"total": total, "page": page, "page_size": size,
                "items": [self._string_item(key) for key in self._index["string_order"][offset:offset + size]]}

    def _string_item(self, key):
        path = self._index["series"][key]
        link = self._index["links"].get(key)
        members = [self._index["modules"][m] for m in path["ordered_module_uids"] or path["module_uids"]]
        targets = [link[k] for k in LEVELS] if link else []
        positions = [link["connection_order"]] if link and link.get("connection_order") else []
        related = {key, path["uid"], *path["module_uids"], *(t["target_uid"] for t in targets)}
        if link:
            related.add(link["uid"])
        issue_indexes = {
            index for ref in related for index in self._issues_by_ref.get(ref, ())
        }
        issues = [self.issues["issues"][index] for index in sorted(issue_indexes)]
        string = self._index["strings"][key]
        refs = {
            e
            for obj in [string, *members, *issues, *targets, *positions, path["order"], path["membership"],
                        *path.get("edge_observations", []), *path.get("unresolved_edges", [])]
            for e in obj["evidence_uids"]
        }
        return dict(
            string=string,
            series=path,
            connection=link,
            modules=members,
            issues=issues,
            evidence=[self._index["evidence"][e] for e in sorted(refs)],
        )


def relation_metrics(relations):
    states = {level: dict(Counter(link[level]["status"] for link in relations["string_connections"]))
              for level in LEVELS}
    return {
        "series_edge_count": sum(1 for path in relations["series"] for _ in series_edges(path)),
        "strings_with_inverter": states["inverter"].get("confirmed", 0),
        "strings_with_mppt": states["mppt"].get("confirmed", 0),
    }, states
