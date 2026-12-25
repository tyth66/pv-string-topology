"""P3 trusted progress extraction for drawing facts results."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from typing import Any

import pytest

from pv_agent.fact_progress import advance_fact_progress, empty_fact_progress, ensure_fact_progress


def _view(
    unit_id: str = "U1",
    *,
    source_id: str = "main",
    bbox: tuple[float, float, float, float] = (0, 0, 100, 100),
    unit_bbox: tuple[float, float, float, float] = (0, 0, 100, 100),
    **extra: Any,
) -> dict[str, Any]:
    return {
        "action": "view",
        "unit_id": unit_id,
        "source_id": source_id,
        "bbox": list(bbox),
        "unit_bbox": list(unit_bbox),
        "scale": 2,
        "effective_scale": 2,
        "can_cite": True,
        "png_sha256": "a" * 64,
        **extra,
    }


def _facts(
    *,
    evidence_id: str = "E1",
    module_ids: tuple[str, ...] = ("M1", "M2"),
    string_id: str = "S1",
    relation_id: str = "R1",
    membership: list[str] | None = None,
    order: list[str] | None = None,
    extra_membership_refs: tuple[str, ...] = (),
    computations: list[dict[str, Any]] | None = None,
    scripts: list[str] | None = None,
) -> dict[str, Any]:
    module_ids = tuple(module_ids)
    membership = list(module_ids if membership is None else membership)
    order = list(module_ids if order is None else order)
    evidence = [{
        "id": evidence_id,
        "unit_id": "U1",
        "bbox": [0.0, 0.0, 100.0, 100.0],
        "seqnos": [1],
        "observation": "original wiring route",
    }]
    for index, extra in enumerate(extra_membership_refs, start=1):
        evidence.append({
            "id": extra,
            "unit_id": "U1",
            "bbox": [float(index * 10), 0.0, float(index * 10 + 10), 10.0],
            "seqnos": [index + 1],
            "observation": "additional original evidence",
        })
    objects: list[dict[str, Any]] = []
    for index, module_id in enumerate(module_ids):
        x = float(10 + 20 * index)
        objects.append({
            "id": module_id,
            "kind": "module",
            "refs": [evidence_id],
            "polygon": [[x, 10.0], [x + 10.0, 10.0], [x + 10.0, 20.0], [x, 20.0]],
        })
    objects.append({
        "id": string_id,
        "kind": "string",
        "refs": [evidence_id],
        "original_code": "S-01",
    })
    judgment_refs = [evidence_id, *extra_membership_refs]
    relation = {
        "id": relation_id,
        "kind": "series",
        "subject": string_id,
        "membership": {
            "status": "confirmed",
            "value": membership,
            "refs": judgment_refs,
            "basis": "原图接线",
        },
        "order": {
            "status": "confirmed",
            "value": order,
            "refs": judgment_refs,
            "basis": "原图极性",
        },
        "edges": [
            {"from": left, "to": right, "refs": [evidence_id]}
            for left, right in zip(order, order[1:])
        ],
    }
    return {
        "schema": "drawing-facts/2",
        "inventory_id": "inventory-test",
        "parent": None,
        "survey": [],
        "evidence": evidence,
        "objects": objects,
        "relations": [relation],
        "claims": [],
        "gaps": [],
        "computations": list(computations or []),
        "scripts": list(scripts or []),
    }


def _raw(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def _result(
    doc: dict[str, Any] | None,
    *,
    action: str = "validate",
    relation_id: str = "R1",
    verification: dict[str, Any] | None = None,
    issues: list[dict[str, Any]] | None = None,
    checked: list[str] | None = None,
    requirements: dict[str, Any] | None = None,
    scope: str | None = None,
    focus: str | None = None,
    replay_id: str | None = None,
    review_id: str | None = None,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw = _raw(doc) if doc is not None else b"not-json"
    result: dict[str, Any] = {
        "action": action,
        "raw": raw,
        "facts_digest": _digest(raw) if doc is not None else "",
        "checked": list(checked or ["contract", "references", "evidence", "electrical", "original_relations"]),
        "verification": verification if verification is not None else {
            relation_id: {"membership": "supported", "order": "supported"}
        },
        "issues": list(issues or []),
        "requirements": requirements if requirements is not None else {
            "total": 16,
            "confirmed": 16,
            "unresolved": 0,
            "missing": 0,
            "contradicted": 0,
        },
    }
    if scope is not None:
        result["scope"] = scope
    if focus is not None:
        result["focus"] = focus
    if replay_id is not None:
        result["replay_id"] = replay_id
    if review_id is not None:
        result["review_id"] = review_id
    if receipt is not None:
        result["receipt"] = receipt
    return result


def _verified(events: list[dict[str, Any]], kind: str | None = None) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("event") == "verified_progress" and (kind is None or event.get("kind") == kind)
    ]


def test_view_coverage_deduplicates_identical_overlap_split_and_rejects_uncitable_views() -> None:
    state = empty_fact_progress()
    first = advance_fact_progress(state, _view())
    assert _verified(first["events"], "coverage") == [{
        "event": "verified_progress",
        "kind": "coverage",
        "unit_id": "U1",
        "source_id": "main",
        "covered_fraction": 1.0,
    }]
    assert first["changed"] is True

    for _ in range(100):
        repeated = advance_fact_progress(state, _view())
        assert repeated["events"] == []
        assert repeated["changed"] is False
    assert state["coverage"]["main:U1"]["events"] == 1

    for bad in (
        _view("U1", can_cite=False),
        _view("U1", overlay=True),
        _view("U1", kind="overlay"),
        _view("U1", scale=0.5),
        _view("U1", effective_scale=0.5),
        _view("U1", scale=None),
        _view("U1", bbox=(-1, 0, 50, 50)),
        _view("U1", bbox=(0, 0, 101, 100)),
    ):
        outcome = advance_fact_progress(state, bad)
        assert outcome["events"] == []
        assert outcome["changed"] is False

    split = empty_fact_progress()
    events: list[dict[str, Any]] = []
    for index in range(100):
        x = float(index % 10)
        y = float(index // 10)
        events.extend(advance_fact_progress(
            split,
            _view("U2", bbox=(x, y, x + 0.01, y + 0.01)),
        )["events"])
    assert len(_verified(events, "coverage")) == 1
    assert split["coverage"]["main:U2"]["events"] == 1

    coverage = advance_fact_progress(state, {
        "action": "coverage",
        "complete": True,
        "missing_units": 0,
        "view_count": 1,
        "coverage_id": "c" * 64,
    })
    assert coverage["changed"] is True
    assert coverage["events"] == []
    assert advance_fact_progress(state, {
        "action": "coverage",
        "complete": True,
        "missing_units": 0,
        "view_count": 1,
        "coverage_id": "c" * 64,
    })["changed"] is False


def test_milestones_are_once_per_scope_and_local_does_not_replace_station() -> None:
    state = empty_fact_progress()
    local = _facts()
    local_events = advance_fact_progress(
        state,
        _result(local, scope="S1", focus="S1"),
    )["events"]
    assert [(e["milestone"], e["scope"]) for e in _verified(local_events, "milestone")] == [
        ("parse", "local"),
        ("electrical", "local"),
    ]

    repeated = advance_fact_progress(state, _result(local, scope="S1", focus="S1"))
    assert _verified(repeated["events"], "milestone") == []

    renamed = _facts(evidence_id="E9", module_ids=("MX1", "MX2"), string_id="SX", relation_id="RX")
    renamed_outcome = advance_fact_progress(
        state,
        _result(renamed, scope="SX", focus="SX", relation_id="RX"),
    )
    assert _verified(renamed_outcome["events"], "milestone") == []
    assert _verified(renamed_outcome["events"], "fact_evidence") == []

    station = advance_fact_progress(state, _result(renamed, relation_id="RX"))["events"]
    assert [(e["milestone"], e["scope"]) for e in _verified(station, "milestone")] == [
        ("parse", "station"),
        ("electrical", "station"),
    ]
    assert len(state["milestones"]["parse"]) == 2
    assert "station" in state["milestones"]["parse"]

    replay = _result(renamed, action="replay", relation_id="RX", replay_id="r1", checked=[
        "contract", "references", "evidence", "electrical", "replay",
    ])
    replay_events = advance_fact_progress(state, replay)["events"]
    assert any(e.get("milestone") == "replay" and e.get("scope") == "station" for e in replay_events)
    assert not any(e.get("milestone") == "replay" for e in advance_fact_progress(
        state, {**replay, "replay_id": "r2"}
    )["events"])


def test_claims_use_physical_subjects_and_do_not_award_id_renames_or_cycles() -> None:
    state = empty_fact_progress()
    base = _facts()
    initial = advance_fact_progress(state, _result(base))["events"]
    evidence = _verified(initial, "fact_evidence")
    assert len(evidence) == 1
    assert evidence[0]["new_supported"] == 2

    renamed = _facts(evidence_id="E2", module_ids=("MX1", "MX2"), string_id="SX", relation_id="RX")
    rename_outcome = advance_fact_progress(state, _result(renamed, relation_id="RX"))
    assert _verified(rename_outcome["events"], "fact_evidence") == []

    changed = _facts(module_ids=("M1", "M2", "M3"), membership=["M1", "M3"], order=["M1", "M2"])
    changed_events = advance_fact_progress(state, _result(changed))["events"]
    assert _verified(changed_events, "fact_evidence")[0]["new_supported"] == 1

    cycle = _facts(module_ids=("M1", "M2", "M3"), membership=["M1", "M2"], order=["M1", "M2"])
    assert _verified(advance_fact_progress(state, _result(cycle))["events"], "fact_evidence") == []
    reordered = _facts(module_ids=("M1", "M2", "M3"), membership=["M2", "M1"], order=["M1", "M2"])
    assert _verified(advance_fact_progress(state, _result(reordered))["events"], "fact_evidence") == []

    withdrawn = _result(
        cycle,
        verification={"R1": {"membership": "insufficient", "order": "supported"}},
    )
    assert _verified(advance_fact_progress(state, withdrawn)["events"], "fact_evidence") == []
    assert _verified(advance_fact_progress(state, _result(cycle))["events"], "fact_evidence") == []

    with_ref = _facts(extra_membership_refs=("E2",))
    ref_events = advance_fact_progress(state, _result(with_ref))["events"]
    assert _verified(ref_events, "fact_evidence")[0]["new_evidence"] >= 1
    assert _verified(advance_fact_progress(state, _result(with_ref))["events"], "fact_evidence") == []


def test_denominator_shrink_does_not_award_or_consume_pending_claims() -> None:
    state = empty_fact_progress()
    first = _facts()
    advance_fact_progress(state, _result(first))

    shrunk = _facts(
        module_ids=("M1", "M2", "M3"),
        membership=["M1", "M3"],
        order=["M1", "M2"],
    )
    shrink_result = _result(
        shrunk,
        requirements={"total": 8, "confirmed": 8, "unresolved": 0, "missing": 0, "contradicted": 0},
    )
    assert _verified(advance_fact_progress(state, shrink_result)["events"], "fact_evidence") == []

    restored_result = _result(shrunk)
    restored = advance_fact_progress(state, restored_result)["events"]
    assert _verified(restored, "fact_evidence")[0]["new_supported"] == 1


def test_blocking_issue_clear_requires_supported_proof_and_is_awarded_once() -> None:
    state = empty_fact_progress()
    doc = _facts()
    issue = {
        "code": "SERIES_OWNER_CONFLICT",
        "severity": "blocking",
        "targets": ["S1", "R1"],
        "fields": ["/relations/R1/membership"],
    }
    advance_fact_progress(state, _result(doc, issues=[issue]))

    unresolved = _result(
        doc,
        issues=[],
        verification={"R1": {"membership": "unresolved", "order": "supported"}},
    )
    assert _verified(advance_fact_progress(state, unresolved)["events"], "fact_evidence") == []
    cleared = _verified(advance_fact_progress(state, _result(doc, issues=[]))["events"], "fact_evidence")
    assert cleared and cleared[0]["cleared_issues"] == 1

    renamed = _facts(evidence_id="E9", module_ids=("MX1", "MX2"), string_id="SX", relation_id="RX")
    renamed_issue = {
        "code": "SERIES_OWNER_CONFLICT",
        "severity": "blocking",
        "targets": ["SX", "RX"],
        "fields": ["/relations/RX/membership"],
    }
    advance_fact_progress(state, _result(renamed, relation_id="RX", issues=[renamed_issue]))
    assert _verified(
        advance_fact_progress(state, _result(renamed, relation_id="RX", issues=[]))["events"],
        "fact_evidence",
    ) == []

    unresolved_renamed = _result(
        renamed,
        relation_id="RX",
        issues=[],
        verification={"RX": {"membership": "unresolved", "order": "supported"}},
    )
    assert _verified(advance_fact_progress(state, unresolved_renamed)["events"], "fact_evidence") == []
    renamed_cleared = _verified(
        advance_fact_progress(state, _result(renamed, relation_id="RX", issues=[]))["events"],
        "fact_evidence",
    )
    assert renamed_cleared == []

    advance_fact_progress(state, _result(renamed, relation_id="RX", issues=[renamed_issue]))
    assert _verified(
        advance_fact_progress(state, _result(renamed, relation_id="RX", issues=[]))["events"],
        "fact_evidence",
    ) == []


def test_replay_and_review_awards_are_semantic_once_not_receipt_once() -> None:
    state = empty_fact_progress()
    computation = {
        "id": "C1",
        "source": "program",
        "fact_paths": ["/relations/R1/membership", "/relations/R1/order"],
    }
    doc = _facts(computations=[computation], scripts=["analysis.py"])
    replay_checked = ["contract", "references", "evidence", "electrical", "replay"]
    replay = _result(doc, action="replay", replay_id="r1", checked=replay_checked)
    replay_events = advance_fact_progress(state, replay)["events"]
    assert len(_verified(replay_events, "replay_passed")) == 1

    renamed_computation = {
        "id": "C9",
        "source": "program",
        "fact_paths": ["/relations/R1/order", "/relations/R1/membership"],
    }
    renamed = _facts(
        evidence_id="E9",
        module_ids=("MX1", "MX2"),
        string_id="SX",
        relation_id="RX",
        computations=[renamed_computation],
        scripts=["renamed.py"],
    )
    replayed = _result(
        renamed,
        action="replay",
        relation_id="RX",
        replay_id="r2",
        checked=replay_checked,
    )
    assert _verified(advance_fact_progress(state, replayed)["events"], "replay_passed") == []

    changed = _facts(
        module_ids=("M1", "M2", "M3"),
        membership=["M1", "M3"],
        order=["M1", "M2"],
        computations=[computation],
        scripts=["analysis.py"],
    )
    changed_events = advance_fact_progress(
        state,
        _result(changed, action="replay", replay_id="r3", checked=replay_checked),
    )["events"]
    assert len(_verified(changed_events, "replay_passed")) == 1

    review = _result(doc, action="review", review_id="v1")
    assert len(_verified(advance_fact_progress(state, review)["events"], "review_passed")) == 1
    resigned = _result(renamed, action="review", relation_id="RX", review_id="v2")
    assert _verified(advance_fact_progress(state, resigned)["events"], "review_passed") == []
    changed_review = _result(changed, action="review", review_id="v3")
    assert len(_verified(advance_fact_progress(state, changed_review)["events"], "review_passed")) == 1


def test_deliverable_reserve_tracks_repair_replay_review_and_submit() -> None:
    state = empty_fact_progress()
    computation = {"id": "C1", "source": "program", "fact_paths": ["/relations/R1/membership"]}
    doc = _facts(computations=[computation], scripts=["analysis.py"])
    blocking = {
        "code": "SERIES_OWNER_CONFLICT",
        "severity": "blocking",
        "targets": ["R1"],
        "fields": ["/relations/R1/membership"],
    }
    draft = advance_fact_progress(state, _result(doc, issues=[blocking]))
    assert draft["deliverable"] == {
        "facts_digest": draft["deliverable"]["facts_digest"],
        "steps": ["repair", "replay", "review", "submit"],
        "blocking": 1,
        "program_jobs": 1,
        "replay_id": None,
        "review_id": None,
        "accepted": False,
        "reserve": {"model_calls": 4, "tool_calls": 5},
    }

    fixed = _result(doc, issues=[])
    repaired = advance_fact_progress(state, fixed)
    assert repaired["deliverable"]["steps"] == ["replay", "review", "submit"]
    assert repaired["deliverable"]["reserve"] == {"model_calls": 3, "tool_calls": 3}

    replay_checked = ["contract", "references", "evidence", "electrical", "replay"]
    replayed = advance_fact_progress(
        state,
        _result(doc, action="replay", issues=[], replay_id="r1", checked=replay_checked),
    )
    assert replayed["deliverable"]["steps"] == ["review", "submit"]
    assert replayed["deliverable"]["replay_id"] == "r1"
    assert replayed["deliverable"]["reserve"] == {"model_calls": 2, "tool_calls": 2}

    after_validate = advance_fact_progress(state, fixed)
    assert after_validate["deliverable"]["replay_id"] == "r1"
    assert after_validate["deliverable"]["steps"] == ["review", "submit"]

    reviewed = advance_fact_progress(state, _result(doc, action="review", issues=[], review_id="v1"))
    assert reviewed["deliverable"]["steps"] == ["submit"]
    assert reviewed["deliverable"]["reserve"] == {"model_calls": 1, "tool_calls": 1}

    rejected = advance_fact_progress(state, {"action": "submit", "accepted": False})
    assert rejected["events"] == []
    assert rejected["deliverable"]["accepted"] is False

    accepted = advance_fact_progress(state, {"action": "submit", "accepted": "station-version-1"})
    assert accepted["events"] == [{"event": "delivery_accepted"}]
    assert accepted["deliverable"]["accepted"] is True
    assert accepted["deliverable"]["steps"] == []
    assert accepted["deliverable"]["reserve"] == {"model_calls": 0, "tool_calls": 0}


def test_receipt_fields_and_errors_do_not_trust_agent_progress_claims() -> None:
    state = empty_fact_progress()
    doc = _facts()
    raw = _raw(doc)
    receipt = {
        "facts_digest": _digest(raw),
        "checked": ["contract", "references", "evidence", "electrical"],
        "verification": {"R1": {"membership": "supported", "order": "supported"}},
        "issues": [],
        "requirements": {"total": 16, "confirmed": 16, "unresolved": 0, "missing": 0, "contradicted": 0},
    }
    payload = {
        "action": "validate",
        "raw": raw,
        "receipt": receipt,
        "progress": True,
    }
    outcome = advance_fact_progress(state, payload)
    assert _verified(outcome["events"], "fact_evidence")
    assert _verified(outcome["events"], "milestone")

    before = deepcopy(state)
    assert advance_fact_progress(state, {"action": "validate", "error": "invalid"})["changed"] is False
    assert advance_fact_progress(state, {"progress": True, "facts_digest": "x"})["changed"] is False
    assert state == before

    legacy = ensure_fact_progress({"coverage": {}, "milestones": {"parse": ["station"]}})
    assert legacy["issues_pending"] == {}
    assert legacy["milestones"]["parse"] == ["station"]


@pytest.mark.parametrize("raw", [b"not-json", b"[]", b"null"])
def test_invalid_raw_does_not_create_claim_progress(raw: bytes) -> None:
    state = empty_fact_progress()
    payload = {
        "action": "validate",
        "raw": raw,
        "facts_digest": "d" * 64,
        "checked": ["contract", "references", "evidence", "electrical"],
        "verification": {"R1": {"membership": "supported", "order": "supported"}},
        "issues": [],
        "requirements": {"total": 16},
    }
    outcome = advance_fact_progress(state, payload)
    assert outcome["events"] == []
    assert _verified(outcome["events"], "fact_evidence") == []
    assert state["claims"] == {}
