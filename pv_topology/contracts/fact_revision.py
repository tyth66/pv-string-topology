"""Bind an association discrepancy to a published drawing and its original string."""
from dataclasses import dataclass

from .association_drawing import drawing_discrepancy, drawing_rows
from .drawing import uid
from .facts import facts_digest


def _string(snapshot, target):
    groups, _, series = drawing_rows(snapshot, {})
    row = next((group[target] for group in groups.values() if target in group), None)
    return row, series.get(target)


@dataclass(frozen=True)
class FactParent:
    version: str
    namespace: str
    facts: dict
    target: str
    local_id: str
    discrepancy: dict
    locations: tuple[dict, ...]
    members: frozenset[str]

    @classmethod
    def load(cls, job_id, snapshot, baseline, finding):
        proof, = snapshot.evidence["source_reviews"]
        facts = baseline["facts"]
        namespace = proof.get("revision", {}).get("namespace", job_id)
        target, = finding["drawing_uids"]
        row, series = _string(snapshot, target)
        refs = set(finding["evidence_uids"])
        difference = finding["discrepancy"]
        if (not row or drawing_discrepancy(row, difference) != difference
                or facts_digest(facts) != proof["facts_digest"]
                or baseline["receipt"]["review_id"] != proof["review_id"]):
            raise ValueError("REVISION_SOURCE_MISMATCH")
        locations = tuple(e for e in snapshot.evidence["evidence"]
                          if e["uid"] in refs and e["uid"] in row["evidence_refs"])
        if not locations or not {e["unit_uid"] for e in locations} <= set(finding["unit_uids"]):
            raise ValueError("REVISION_EVIDENCE_MISMATCH")
        local_id, = (o["id"] for o in facts["objects"] if o["kind"] == "string"
                     and uid("string", namespace, o["id"]) == target)
        return cls(finding["source_version"], namespace, facts, target, local_id, difference,
                   locations, frozenset(series["module_uids"]))

    def verify(self, snapshot, basis):
        row, series = _string(snapshot, self.target)
        field = self.discrepancy["field"]
        if (not row or row[field] != self.discrepancy["observed"]
                or self.members != set(series["module_uids"])):
            raise ValueError("REVISION_TARGET_MISMATCH")
        if not basis.strip():
            raise ValueError("REVISION_BASIS_REQUIRED")
        if field in {"original_code", "drawing_string_no"}:
            item = next(s for s in snapshot.topology["strings"] if s["uid"] == self.target)
        else:
            links = snapshot.topology["relations"]["string_connections"]
            link = next(c for c in links if c["string_uid"] == self.target)
            item = link["mppt" if field == "drawing_mppt_no" else "connection_order"]

        def same_location(evidence):
            x, y, right, bottom = evidence["bbox"]
            for original in self.locations:
                a, b, c, d = original["bbox"]
                if (evidence["unit_uid"] == original["unit_uid"]
                        and x < c and a < right and y < d and b < bottom):
                    return True
            return False

        refs = sorted(e["uid"] for e in snapshot.evidence["evidence"]
                      if e["uid"] in item["evidence_uids"] and same_location(e))
        if not refs:
            raise ValueError("REVISION_EVIDENCE_MISMATCH")
        return dict(parent=self.version, namespace=self.namespace, drawing_uid=self.target,
                    discrepancy=self.discrepancy, evidence_uids=refs, basis=basis)
