"""Regression tests for original-drawing association review."""

from __future__ import annotations

from hashlib import sha256
import json
from types import SimpleNamespace

import pymupdf
import pytest

from pv_agent import association_review as review
from pv_service import association as association_service


@pytest.fixture(autouse=True)
def _no_page_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review, "_original", lambda data, filename, unit, boxes: b"png")


class _Response:
    def __init__(self, payload=None, *, text: str | None = None) -> None:
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)


def _investigate(*args, **kwargs):
    import asyncio
    return asyncio.run(review.investigate(*args, **kwargs))


class _Model:
    def __init__(self, handler) -> None:
        pytest.importorskip("langchain_core")
        self.handler = handler
        self.calls: list[list[dict]] = []

    async def __call__(self, blocks):
        self.calls.append(blocks)
        return self.handler(blocks).text


def _json_objects(text: str, prefix: str) -> list:
    assert text.startswith(prefix)
    rest = text[len(prefix):]
    decoder = json.JSONDecoder()
    values = []
    while rest.strip():
        value, end = decoder.raw_decode(rest.lstrip())
        values.append(value)
        rest = rest.lstrip()[end:]
    return values


def _candidate_facts(blocks: list[dict], *, followup: bool = False) -> tuple[dict, dict | None]:
    if followup:
        missing, facts = _json_objects(blocks[0]["text"], review._CANDIDATE_FOLLOWUP_PROMPT)
        return facts, missing
    return _json_objects(blocks[0]["text"], review._CANDIDATE_PROMPT)[0], None


def _order_facts(blocks: list[dict]) -> list[dict]:
    return _json_objects(blocks[0]["text"], review._ORDER_PROMPT)[0]


def _retain_reviews(facts: dict) -> dict:
    reviews = []
    for task in facts["tasks"]:
        evidence = next(row["evidence_refs"][0] for row in task["rows"] if row["evidence_refs"])
        reviews.append({
            "task_id": task["task_id"],
            "decision": "retain",
            "evidence_uids": [evidence],
            "basis": "原图与设备差异不足以唯一绑定，保留候选集合",
            "revision": None,
        })
    return {"reviews": reviews}


def _path(
    device_inverter_id: str,
    device_string_id: str,
    *,
    parent_pair: list[str] | None = None,
    string_no: int = 1,
    component_count: int = 15,
) -> dict:
    return {
        "parent_pair": parent_pair or ["inv-1", device_inverter_id],
        "device_inverter_id": device_inverter_id,
        "device_mppt_id": f"{device_inverter_id}-m1",
        "device_mppt_no": 1,
        "device_string_id": device_string_id,
        "stringNo": string_no,
        "active_rank": string_no,
        "mppt_active_rank": string_no,
        "configured_component_count": component_count,
        "drawing_count": 2,
        "active_count": 2,
        "method": "inferred",
        "status": "candidate",
        "mppt_check": "matched",
    }


def _row(
    sid: str,
    candidates: list[dict],
    *,
    drawing_inverter_uid: str | None = None,
    evidence_refs: tuple[str, ...] = ("ev-1",),
    status: str = "candidate",
    connection_order: int | None = None,
    drawing_string_no: int | None = None,
    membership_status: str = "confirmed",
    group_id: str | None = None,
    original_code: str | None = None,
) -> dict:
    return {
        "drawing_string_uid": sid,
        "drawing_inverter_uid": drawing_inverter_uid,
        "drawing_mppt_no": 1,
        "drawing_string_no": drawing_string_no,
        "original_code": original_code or f"S{sid}",
        "label_status": "observed" if drawing_string_no is not None else "unknown",
        "connection_order": connection_order,
        "membership_status": membership_status,
        "status": status,
        "group_id": group_id,
        "evidence_refs": list(evidence_refs),
        "candidates": candidates,
        "count_basis": "drawing",
        "mppt_check": "matched",
    }


def _device_inverter(
    inverter_id: str,
    strings: list[tuple[str, int, bool, int]],
    *,
    name: str = "1号逆变器",
    sn: str = "SN1",
    model: str = "M1",
) -> dict:
    return {
        "id": inverter_id,
        "name": name,
        "sn": sn,
        "model": model,
        "mppts": [{
            "id": f"{inverter_id}-m1",
            "mpptNo": 1,
            "strings": [
                {
                    "id": sid,
                    "stringNo": number,
                    "isMain": is_main,
                    "componentCount": count,
                }
                for sid, number, is_main, count in strings
            ],
        }],
    }


def _snapshot(
    *,
    units: list[dict] | None = None,
    evidence: list[dict] | None = None,
    inverters: list[dict] | None = None,
    strings: list[dict] | None = None,
    claims: list[dict] | None = None,
) -> SimpleNamespace:
    units = units or [{
        "uid": "unit-1",
        "source_uid": "source-1",
        "kind": "pdf_page",
        "page": 1,
        "layout": None,
    }]
    evidence = evidence or [{
        "uid": "ev-1",
        "unit_uid": units[0]["uid"],
        "bbox": [0, 0, 10, 10],
    }]
    inverters = inverters or [{
        "uid": "inv-1",
        "original_code": "INV01",
        "name": "1号逆变器",
        "sn": "SN1",
        "model": "M1",
    }]
    return SimpleNamespace(
        topology={
            "inverters": [
                dict(item, evidence_uids=list(item.get("evidence_uids", [])))
                for item in inverters
            ],
            "mppts": [],
            "terminals": [],
            "relations": {"string_connections": []},
            "strings": list(strings or []),
        },
        report={"claims": list(claims or [])},
        evidence={
            "units": units,
            "sources": [{
                "uid": "source-1",
                "filename": "drawing.pdf",
                "sha256": sha256(b"pdf").hexdigest(),
            }],
            "evidence": evidence,
        },
    )


def _context(
    rows: list[dict],
    devices: list[dict],
    *,
    groups: list[dict] | None = None,
    units: list[dict] | None = None,
    evidence: list[dict] | None = None,
    inverters: list[dict] | None = None,
    claims: list[dict] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        run_id="run-1",
        review_checkpoint={},
        save_review=lambda state: None,
        snapshot=_snapshot(
            units=units,
            evidence=evidence,
            inverters=inverters,
            strings=[{
                "uid": row["drawing_string_uid"],
                "evidence_uids": list(row["evidence_refs"]),
            } for row in rows],
            claims=claims,
        ),
        devices=SimpleNamespace(inverters=devices),
        mapping={
            "device_version": "device-v1",
            "strings": {row["drawing_string_uid"]: row for row in rows},
            "groups": list(groups or []),
        },
        drawing_version="v1",
        original_files={"drawing.pdf": b"pdf"},
    )


def _single_candidate_context(*, with_idle: bool = True) -> SimpleNamespace:
    strings = [("dev-s1", 1, True, 16), ("dev-s2", 2, True, 16)]
    if with_idle:
        strings.append(("dev-idle", 7, False, 15))
    device = _device_inverter("dev-inv-1", strings)
    row = _row("s1", [
        _path("dev-inv-1", "dev-s1"),
        _path("dev-inv-1", "dev-s2"),
    ])
    return _context([row], [device])


def test_pi_candidate_review_reuses_only_accepted_responses(monkeypatch):
    import asyncio
    pytest.importorskip("opensandbox")
    from pv_agent import pi_association
    from pv_agent.settings import AgentSettings

    context = _single_candidate_context()
    context.mapping["inverters"] = {}
    monkeypatch.setattr(pi_association, "access_tables", lambda snapshot: [])
    context.save_review = lambda state: setattr(context, "review_checkpoint", state)
    settings = AgentSettings(_env_file=None, max_model_calls=1)
    calls = []

    async def read(config, blocks, *, role):
        assert config is settings and role == "association-reviewer"
        assert any(block["type"] == "image_url" for block in blocks)
        facts, _ = _candidate_facts(blocks)
        calls.append(facts)
        return json.dumps(_retain_reviews(facts))

    monkeypatch.setattr(pi_association, "read_blocks", read)
    first = asyncio.run(pi_association.review(context, settings))
    assert first["reviews"][0]["candidate_device_strings"] == ["dev-s1", "dev-s2"]
    assert asyncio.run(pi_association.review(context, settings)) == first
    assert len(calls) == context.review_checkpoint["model_calls"] == 1


def test_pi_association_model_failure_leaves_review_incomplete(monkeypatch):
    import asyncio
    pytest.importorskip("opensandbox")
    from pv_agent import pi_association
    from pv_agent.model_errors import PiModelError
    from pv_agent.settings import AgentSettings

    context = _single_candidate_context()
    context.mapping["inverters"] = {}
    monkeypatch.setattr(pi_association, "access_tables", lambda snapshot: [])

    async def read(*args, **kwargs):
        raise PiModelError("401: secret", 1)

    monkeypatch.setattr(pi_association, "read_blocks", read)
    with pytest.raises(review.ReviewIncomplete, match="model_authentication_failed") as error:
        asyncio.run(pi_association.review(context, AgentSettings(_env_file=None)))
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("change", [
    None, "text", "count", "device_count", "moved", "same_anchor", "order", "unchecked",
])
def test_repeated_native_label_check_only_retains_distinct_fully_verified_occurrences(change):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 60), "S01(15)")
        page.insert_text((80, 110), "S02(15)" if change == "text" else "S01(15)")
        page.set_rotation(90)
        data = doc.tobytes()
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        boxes = [list(pymupdf.Rect(w[:4]) * page.rotation_matrix) for w in page.get_text("words")]
    if change == "moved":
        boxes[1][0] += 1
    elif change == "same_anchor":
        boxes[1] = boxes[0]
    refs = [dict(uid=f"e{i}", unit_uid="unit-1", bbox=b) for i, b in enumerate(boxes)]
    paths = [_path("d", "one"), _path("d", "two", string_no=2)]
    if change == "device_count":
        paths[1]["configured_component_count"] = 14
    rows = [dict(_row(f"s{i}", paths, drawing_string_no=1, original_code="S01",
                      evidence_refs=(f"e{i}",)), drawing_mppt_no=None) for i in range(2)]
    if change == "order":
        rows[0]["connection_order"] = 1
    device = _device_inverter("d", [("one", 1, True, 15), ("two", 2, True, 15)])
    context = _context(rows, [device], evidence=refs)
    context.original_files = {"drawing.pdf": data}
    context.snapshot.evidence["sources"][0]["sha256"] = sha256(data).hexdigest()
    top = context.snapshot.topology
    for s in top["strings"]:
        s.update(original_code="S01", declared_module_count=14 if change == "count" else 15)
    top["relations"]["series"] = [
        dict(string_uid=s["uid"], module_uids=list(range(15)), source_checks=dict(membership="supported"),
             membership_reverse_status="insufficient" if change == "unchecked" else "supported")
        for s in top["strings"]
    ]
    calls = []

    async def model(blocks):
        calls.append(blocks)
        facts, _ = _candidate_facts(blocks)
        return json.dumps(_retain_reviews(facts))

    result = _investigate(context, model, max_calls=1)
    entry, = result["reviews"]
    assert entry["decision"] == "retain"
    assert entry["candidate_device_strings"] == ["one", "two"]
    assert len(calls) == int(change is not None)
    if change is None:
        assert entry["evidence_uids"] == ["e0", "e1"]
        assert "PDF" in entry["basis"]


def test_candidate_retain_keeps_set_and_idle_string_is_only_context() -> None:
    device = _device_inverter("dev-inv-1", [
        ("dev-s1", 1, True, 16),
        ("dev-s2", 2, True, 16),
        ("dev-idle", 7, False, 15),
    ])
    rows = [
        _row("s1", [_path("dev-inv-1", "dev-s1"), _path("dev-inv-1", "dev-s2")]),
        _row("s2", [_path("dev-inv-1", "dev-s1"), _path("dev-inv-1", "dev-s2")]),
    ]
    group = {
        "id": "group-1",
        "kind": "string",
        "drawing_uids": ["s1", "s2"],
        "set_status": "confirmed",
        "member_status": "unresolved",
        "basis": "原图共享候选集合",
    }
    context = _context(rows, [device], groups=[group])
    seen: list[str] = []

    def handler(blocks):
        text = blocks[0]["text"]
        seen.append(text)
        facts, _ = _candidate_facts(blocks)
        return _Response(_retain_reviews(facts))

    findings = _investigate(context, _Model(handler), max_calls=5)
    assert findings is not None
    assert len(findings["reviews"]) == 1
    entry = findings["reviews"][0]
    assert entry["decision"] == "retain"
    assert entry["candidate_device_strings"] == ["dev-s1", "dev-s2"]
    assert "dev-idle" not in entry["candidate_device_strings"]
    assert "dev-s1" not in seen[0] and "dev-idle" not in seen[0]
    facts, _ = _candidate_facts([{"type": "text", "text": seen[0]}])
    idle = [
        item
        for inverter in facts["device_inverters"].values()
        for item in inverter["idle_strings"]
    ]
    assert len(idle) == 1
    assert idle[0]["device_string"].startswith("DS")
    assert {key: value for key, value in idle[0].items() if key != "device_string"} == {
        "stringNo": 7,
        "mpptNo": 1,
        "componentCount": 15,
        "isMain": False,
        "exclusion_reason": "idle_device_string",
    }


def test_candidate_revision_returns_targeted_drawing_revision() -> None:
    context = _single_candidate_context()
    group = {
        "id": "group-1",
        "kind": "string",
        "drawing_uids": ["s1"],
        "set_status": "unresolved",
        "member_status": "unresolved",
        "basis": "原图候选",
    }
    context.mapping["groups"] = [group]
    context.mapping["strings"]["s1"]["group_id"] = "group-1"

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        task = facts["tasks"][0]
        row = task["rows"][0]
        return _Response({"reviews": [{
            "task_id": task["task_id"],
            "decision": "revise",
            "evidence_uids": [row["evidence_refs"][0]],
            "basis": "原图接入端与设备差异需要定向修订",
            "revision": {
                "field": "drawing_mppt_no", "observed": 2,
                "drawing_uids": [task["drawing_uids"][0]],
                "drawing_inverter_uids": [task["drawing_inverter_uids"][0]],
                "group_id": task["group_id"],
                "target_uids": [task["drawing_uids"][0]],
                "candidate_device_strings": [task["candidate_device_strings"][0]],
                "reason": "原图接入端与设备差异需要定向修订",
            },
        }]})

    with pytest.raises(review.DrawingRevision) as caught:
        _investigate(context, _Model(handler), max_calls=5)
    finding = caught.value.finding
    assert finding["inverter_uid"] == "inv-1"
    assert finding["unit_uids"] == ["unit-1"]
    assert finding["drawing_uids"] == ["s1"]
    assert finding["drawing_inverter_uids"] == ["inv-1"]
    assert finding["group_id"] == "group-1"
    assert finding["target_uids"] == ["s1"]
    assert finding["candidate_device_strings"] == ["dev-s1"]
    assert finding["evidence_uids"] == ["ev-1"]
    assert finding["source_version"] == "v1"
    assert finding["discrepancy"] == {"field": "drawing_mppt_no", "extracted": 1, "observed": 2}


def test_missing_answer_empty_evidence_and_blank_basis_trigger_targeted_followup() -> None:
    device = _device_inverter("dev-inv-1", [
        (f"dev-s{index}", index, True, 16) for index in range(1, 7)
    ])
    rows = [
        _row("s1", [_path("dev-inv-1", "dev-s1"), _path("dev-inv-1", "dev-s2")]),
        _row("s2", [_path("dev-inv-1", "dev-s3"), _path("dev-inv-1", "dev-s4")]),
        _row("s3", [_path("dev-inv-1", "dev-s5"), _path("dev-inv-1", "dev-s6")]),
    ]
    context = _context(rows, [device])
    followups: list[dict] = []

    def handler(blocks):
        text = blocks[0]["text"]
        if text.startswith(review._CANDIDATE_FOLLOWUP_PROMPT):
            facts, missing = _candidate_facts(blocks, followup=True)
            followups.append(missing)
            return _Response(_retain_reviews(facts))
        facts, _ = _candidate_facts(blocks)
        tasks = facts["tasks"]
        first, second, third = tasks
        return _Response({"reviews": [
            {
                "task_id": second["task_id"],
                "decision": "retain",
                "evidence_uids": [],
                "basis": "有依据",
            },
            {
                "task_id": third["task_id"],
                "decision": "retain",
                "evidence_uids": [third["rows"][0]["evidence_refs"][0]],
                "basis": "   ",
            },
        ]})

    model = _Model(handler)
    findings = _investigate(context, model, max_calls=5)
    assert findings is not None and len(findings["reviews"]) == 3
    assert len(model.calls) == 2
    assert len(followups) == 1
    assert {tuple(value) for value in followups[0].values()} == {
        ("missing answer",),
        ("missing evidence",),
        ("missing basis",),
    }
    assert len(followups[0]) == 3


def test_followup_still_incomplete_blocks_formal_delivery() -> None:
    context = _single_candidate_context()

    def handler(blocks):
        text = blocks[0]["text"]
        if text.startswith(review._CANDIDATE_FOLLOWUP_PROMPT):
            return _Response({"reviews": []})
        return _Response({"reviews": []})

    with pytest.raises(review.ReviewIncomplete, match="Association review incomplete"):
        _investigate(context, _Model(handler), max_calls=5)


@pytest.mark.parametrize("case", ["error", "invalid_json", "confirm", "bind", "idle"])
def test_model_errors_and_binding_attempts_are_never_confirmed(case: str) -> None:
    context = _single_candidate_context()

    def handler(blocks):
        if case == "invalid_json":
            return _Response(text="not json")
        if case == "error":
            return _Response({"error": "gateway timeout"})
        facts, _ = _candidate_facts(blocks)
        task = facts["tasks"][0]
        evidence = task["rows"][0]["evidence_refs"][0]
        item = {
            "task_id": task["task_id"],
            "decision": "retain",
            "evidence_uids": [evidence],
            "basis": "原图依据",
        }
        if case == "confirm":
            item["decision"] = "confirm"
        elif case == "bind":
            item["device_string_id"] = task["candidate_device_strings"][0]
        elif case == "idle":
            idle = next(
                string["device_string"]
                for inverter in facts["device_inverters"].values()
                for string in inverter["idle_strings"]
            )
            item["candidate_device_strings"] = [idle]
        return _Response({"reviews": [item]})

    with pytest.raises(review.ReviewIncomplete) as caught:
        _investigate(context, _Model(handler), max_calls=5)
    assert not isinstance(caught.value, review.DrawingRevision)


@pytest.mark.parametrize("invalid", [None, "wrong_source", "same_value", "bool", "blank", "empty"])
def test_order_review_requires_specific_discrepancy_or_accounted_fields(invalid):
    row = _row("s1", [], drawing_inverter_uid="inv-1", status="confirmed", drawing_string_no=1)
    context = _context([row], [])

    def handler(blocks):
        item, = _order_facts(blocks)
        revision = dict(drawing_uids=[item["drawing_string_uid"]], field="drawing_mppt_no",
                        observed=2, evidence_uids=item["evidence_refs"], reason="接入图第二行标注 MPPT2")
        if invalid == "empty":
            return _Response({"orders": [], "labels": [], "unresolved": []})
        if invalid == "wrong_source":
            revision["evidence_uids"] = ["unseen"]
        if invalid == "same_value":
            revision["observed"] = 1
        if invalid == "bool":
            revision["observed"] = True
        if invalid == "blank":
            revision["reason"] = " "
        return _Response(dict(revision=revision))

    with pytest.raises(review.ReviewIncomplete) as caught:
        _investigate(context, _Model(handler), max_calls=2)
    if invalid:
        assert not isinstance(caught.value, review.DrawingRevision)
    else:
        assert isinstance(caught.value, review.DrawingRevision)
        assert caught.value.finding["discrepancy"] == dict(field="drawing_mppt_no", extracted=1, observed=2)
        assert caught.value.finding["target_uids"] == ["s1"]


def _no_order(item):
    return _Response({"orders": [], "labels": [], "unresolved": [
        dict(string_uid=item["drawing_string_uid"], fields=["order"], basis="接入位置被遮挡",
             evidence_uids=item["evidence_refs"]),
    ]})


def test_confirmed_inverter_missing_order_reviews_candidate_row() -> None:
    device = _device_inverter("dev-inv-1", [
        ("dev-s1", 1, True, 16),
        ("dev-s2", 2, True, 16),
    ])
    row = _row(
        "s1",
        [_path("dev-inv-1", "dev-s1"), _path("dev-inv-1", "dev-s2")],
        drawing_inverter_uid="inv-1",
        status="candidate",
    )
    context = _context([row], [device])

    def handler(blocks):
        text = blocks[0]["text"]
        if text.startswith(review._ORDER_PROMPT):
            facts = _order_facts(blocks)
            item = facts[0]
            return _Response({
                "orders": [{
                    "string_uid": item["drawing_string_uid"],
                    "number": 1,
                    "evidence_uids": [item["evidence_refs"][0]],
                    "basis": "原图接入端第一行",
                }],
                "labels": [],
                "unresolved": [],
            })
        facts, _ = _candidate_facts(blocks)
        return _Response(_retain_reviews(facts))

    findings = _investigate(context, _Model(handler), max_calls=5)
    assert findings is not None
    assert findings["orders"] == [{
        "string_uid": "s1",
        "number": 1,
        "evidence_uids": ["ev-1"],
        "basis": "原图接入端第一行",
    }]
    assert findings["reviews"][0]["inverter_uid"] == "inv-1"
    assert findings["reviews"][0]["reason"] == "new_evidence"


def test_inverter_reason_only_counts_findings_added_in_that_call() -> None:
    rows = [
        _row(
            "s1", [], drawing_inverter_uid="inv-1", status="confirmed",
            drawing_string_no=1, original_code="INV01",
        ),
        _row(
            "s2", [], drawing_inverter_uid="inv-2", status="confirmed",
            drawing_string_no=1, original_code="INV02",
        ),
    ]
    inverters = [
        {"uid": "inv-1", "original_code": "INV01", "name": "1号", "sn": "SN1", "model": "M1"},
        {"uid": "inv-2", "original_code": "INV02", "name": "2号", "sn": "SN2", "model": "M1"},
    ]
    context = _context(rows, [], inverters=inverters)

    def handler(blocks):
        facts = _order_facts(blocks)
        item = facts[0]
        if item["original_code"] == "INV01":
            return _Response({
                "orders": [{
                    "string_uid": item["drawing_string_uid"],
                    "number": 1,
                    "evidence_uids": [item["evidence_refs"][0]],
                    "basis": "原图接入端第一行",
                }],
                "labels": [],
                "unresolved": [],
            })
        return _no_order(item)

    findings = _investigate(context, _Model(handler), max_calls=5)
    assert findings is not None
    assert [item["reason"] for item in findings["reviews"]] == [
        "new_evidence",
        "sources_exhausted",
    ]


def test_confirmed_position_context_row_keeps_only_code_and_order() -> None:
    rows = [
        _row(
            "s1", [], drawing_inverter_uid="inv-1", status="confirmed",
            connection_order=1, drawing_string_no=1, original_code="S01",
        ),
        _row(
            "s2", [], drawing_inverter_uid="inv-1", status="confirmed",
            drawing_string_no=2, original_code="S02",
        ),
    ]
    context = _context(rows, [])
    seen: list[list[dict]] = []

    def handler(blocks):
        seen.append(_order_facts(blocks))
        return _no_order(seen[-1][1])

    findings = _investigate(context, _Model(handler), max_calls=5)
    assert findings is not None
    assert seen[0][0] == {"original_code": "S01", "connection_order": 1}
    assert seen[0][1]["requested_fields"] == ["order"]


def test_candidate_batches_group_by_roof_page_not_shared_system_page() -> None:
    units = [{
        "uid": "unit-system",
        "source_uid": "source-1",
        "kind": "pdf_page",
        "page": 4,
        "layout": None,
    }] + [{
        "uid": f"unit-roof-{index}",
        "source_uid": "source-1",
        "kind": "pdf_page",
        "page": page,
        "layout": None,
    } for index, page in enumerate((5, 6, 8, 11), 1)]
    evidence = [{
        "uid": "ev-system",
        "unit_uid": "unit-system",
        "bbox": [0, 0, 10, 10],
    }] + [{
        "uid": f"ev-roof-{index}",
        "unit_uid": f"unit-roof-{index}",
        "bbox": [0, 0, 10, 10],
    } for index in range(1, 5)]
    device = _device_inverter("dev-inv-1", [
        (f"dev-s{index}", index, True, 16) for index in range(1, 9)
    ])
    rows = [
        _row(
            f"s{index}",
            [
                _path("dev-inv-1", f"dev-s{index * 2 - 1}"),
                _path("dev-inv-1", f"dev-s{index * 2}"),
            ],
            evidence_refs=("ev-system", f"ev-roof-{index}"),
        )
        for index in range(1, 5)
    ]
    context = _context(rows, [device], units=units, evidence=evidence)
    refs = {item["uid"]: item for item in evidence}

    batches = review._candidate_batches(context, refs)
    assert len(batches) == 4
    assert all(len(batch["tasks"]) == 1 for batch in batches)
    assert all("unit-system" in batch["unit_uids"] for batch in batches)
    for batch in batches:
        encoded = json.dumps(batch["facts"], ensure_ascii=False)
        assert "dev-s1" not in encoded and "dev-inv-1" not in encoded


@pytest.mark.parametrize("status_code", [502, 504, None])
def test_transport_or_truncated_json_splits_multi_task_candidate_batch(status_code: int | None) -> None:
    device = _device_inverter("dev-inv-1", [
        (f"dev-s{index}", index, True, 16) for index in range(1, 9)
    ])
    rows = [
        _row(
            f"s{index}",
            [
                _path("dev-inv-1", f"dev-s{index * 2 - 1}"),
                _path("dev-inv-1", f"dev-s{index * 2}"),
            ],
        )
        for index in range(1, 5)
    ]
    context = _context(rows, [device])
    task_counts: list[int] = []

    class GatewayError(Exception):
        def __init__(self) -> None:
            self.status_code = status_code

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        task_counts.append(len(facts["tasks"]))
        if len(task_counts) == 1:
            if status_code is None:
                return _Response(text='{"reviews":[{"task_id":"T1","decision":"retain",')
            raise GatewayError()
        return _Response(_retain_reviews(facts))

    findings = _investigate(context, _Model(handler), max_calls=10)
    assert findings is not None and len(findings["reviews"]) == 4
    assert task_counts[0] == 4
    assert sum(task_counts[1:]) == 4
    assert all(count < 4 for count in task_counts[1:])


class _AssociationRepository:
    def __init__(self, drawing_job: dict) -> None:
        self.drawing_job = drawing_job
        self.progress_calls: list[tuple] = []
        self.finished: list[dict] = []

    def get(self, job_id: str, *, owner: str | None = None):
        return self.drawing_job if job_id == self.drawing_job["id"] else None

    def progress(self, run_id: str, attempt: str, phase: str, data: dict) -> None:
        self.progress_calls.append((run_id, attempt, phase, data))

    def get_association_devices(self, run_id: str, *, owner: str) -> dict:
        return {"devices": []}

    def finish_association(self, run_id, attempt, status, data, *, mapping=None, index=None) -> bool:
        self.finished.append({
            "run_id": run_id,
            "attempt": attempt,
            "status": status,
            "data": dict(data),
            "mapping": mapping,
            "index": index,
        })
        return True


class _AssociationStorage:
    def published_snapshot(self, job_id: str, index: dict):
        return SimpleNamespace(plant_id="819", drawing_id=job_id)

    def original_inputs(self, job_id: str) -> dict[str, bytes]:
        return {"drawing.pdf": b"pdf"}


def _service_fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[_AssociationRepository, _AssociationStorage, dict]:
    drawing_job = {
        "plant_id": "819",
        "id": "drawing-1",
        "owner": "alice",
        "status": "completed",
        "index": {"schema_version": "2.0", "version": "v1"},
    }
    run_job = {
        "id": "run-1",
        "owner": "alice",
        "inputs": {"kind": "association", "plant_id": "819", "drawing_job_id": "drawing-1"},
    }
    monkeypatch.setattr(association_service, "read_device_snapshot", lambda payload, plant_id: SimpleNamespace())
    monkeypatch.setattr(association_service, "bind_components", lambda *args: {})
    monkeypatch.setattr(
        association_service,
        "associate_mapping",
        lambda snapshot, devices, *, drawing_version, component_ids=None, observations=None: {
            "mapping_id": "mapping-1",
            "device_version": "device-v1",
            "status": "completed_with_unresolved",
            "plant_id": "819",
            "drawing_version": drawing_version,
            "issues": [],
        },
    )
    monkeypatch.setattr(association_service, "validate_mapping_contract", lambda *args: None)
    return _AssociationRepository(drawing_job), _AssociationStorage(), run_job


def test_run_association_persists_and_returns_drawing_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    repository, storage, run_job = _service_fixture(monkeypatch)

    def investigator(context):
        raise review.DrawingRevision(
            "inv-1",
            ["unit-1"],
            "原图接入端需要定向修订",
            drawing_uids=["s1"],
            drawing_inverter_uids=["inv-1"],
            group_id="group-1",
            target_uids=["s1"],
            candidate_device_strings=["dev-s1"],
            evidence_uids=["ev-1"],
            source_version="v1",
        )

    result = association_service.run_association(
        "run-1", "attempt-1", repository=repository, storage=storage,
        job=run_job, investigator=investigator,
    )
    assert result["status"] == "incomplete"
    assert result["drawing_version"] == "v1"
    assert result["drawing_revision"]["source_version"] == "v1"
    assert result["drawing_revision"]["drawing_uids"] == ["s1"]
    assert repository.finished[0]["status"] == "incomplete"
    assert repository.finished[0]["data"]["drawing_revision"] == result["drawing_revision"]


def test_run_association_keeps_stale_drawing_revision_version_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, storage, run_job = _service_fixture(monkeypatch)

    def investigator(context):
        raise review.DrawingRevision(
            "inv-1", ["unit-1"], "旧版本修订", source_version="v0",
        )

    result = association_service.run_association(
        "run-1", "attempt-1", repository=repository, storage=storage,
        job=run_job, investigator=investigator,
    )
    assert result["status"] == "incomplete"
    assert result["error"] == "Drawing revision finding belongs to another drawing version"
    assert repository.finished[0]["status"] == "incomplete"


def test_run_association_review_incomplete_blocks_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    repository, storage, run_job = _service_fixture(monkeypatch)

    def investigator(context):
        raise review.ReviewIncomplete("candidate evidence missing")

    result = association_service.run_association(
        "run-1", "attempt-1", repository=repository, storage=storage,
        job=run_job, investigator=investigator,
    )
    assert result["status"] == "incomplete"
    assert "drawing_revision" not in result
    assert repository.finished[0]["status"] == "incomplete"


@pytest.mark.parametrize("revision", [
    {"reason": "原图本身存在重复编号，无法唯一修订"},
    {"field": "drawing_mppt_no", "observed": 1, "reason": "模型重复了现有值"},
])
def test_ambiguous_printing_requires_a_new_answer_before_retaining_candidates(revision):
    context = _single_candidate_context()

    def handler(blocks):
        if blocks[0]["text"].startswith(review._CANDIDATE_FOLLOWUP_PROMPT):
            facts, missing = _candidate_facts(blocks, followup=True)
            assert list(missing) == ["T1"]
            return _Response(_retain_reviews(facts))
        facts, _ = _candidate_facts(blocks)
        answer = _retain_reviews(facts)
        answer["reviews"][0].update(decision="revise", revision=revision)
        return _Response(answer)

    model = _Model(handler)
    result = _investigate(context, model, max_calls=2)
    assert len(model.calls) == 2
    assert result["reviews"][0]["decision"] == "retain"
    with pytest.raises(review.ReviewIncomplete):
        _investigate(context, _Model(handler), max_calls=1)


@pytest.mark.parametrize("text", [
    '{"orders":[{"number":2,"number":3}]}',
    '{"orders":[],"orders":[]}',
    '{"orders":[{"number":NaN}]}',
])
def test_association_json_never_overwrites_a_decision_or_uses_nonfinite_values(text):
    with pytest.raises(review.ReviewIncomplete):
        review._parse_json(_Response(text=text))


@pytest.mark.parametrize("correct", [True, False])
def test_cross_task_citation_requires_a_new_answer_for_only_the_affected_path(correct):
    device = _device_inverter("dev-inv-1", [(f"d{i}", i, True, 16) for i in range(1, 5)])
    rows = [_row(f"s{n}", [_path("dev-inv-1", f"d{i}") for i in ids], evidence_refs=(f"ev-{n}",))
            for n, ids in [(1, (1, 2)), (2, (3, 4))]]
    context = _context(rows, [device], evidence=[
        dict(uid=f"ev-{n}", unit_uid="unit-1", bbox=[n, 0, n + 2, 2]) for n in (1, 2)])
    other = []

    def handler(blocks):
        followup = bool(other)
        facts, _ = _candidate_facts(blocks, followup=followup)
        answer = _retain_reviews(facts)
        reviews = answer["reviews"]
        if followup:
            assert len(reviews) == 1 and reviews[0]["task_id"] == "T1"
            if not correct:
                reviews[0]["evidence_uids"] = other
        else:
            other.extend(reviews[1]["evidence_uids"])
            reviews[0]["evidence_uids"].extend(other)
        return _Response(answer)

    model = _Model(handler)
    if correct:
        findings = _investigate(context, model, max_calls=2)
        assert len(findings["reviews"]) == 2
        assert all(len(row["evidence_uids"]) == 1 for row in findings["reviews"])
    else:
        with pytest.raises(review.ReviewIncomplete, match="evidence"):
            _investigate(context, model, max_calls=2)
    assert len(model.calls) == 2


@pytest.mark.parametrize("limit", [3, 4])
def test_gateway_error_on_last_single_task_preserves_first_half_and_budget(limit):
    device = _device_inverter("dev-inv-1", [(f"d{i}", i, True, 16) for i in range(1, 5)])
    rows = [_row(f"s{n}", [_path("dev-inv-1", f"d{i}") for i in ids])
            for n, ids in [(1, (1, 2)), (2, (3, 4))]]
    context = _context(rows, [device])
    seen = []

    class GatewayError(Exception):
        status_code = 502

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        seen.append([task["task_id"] for task in facts["tasks"]])
        if len(seen) in (1, 3):
            raise GatewayError()
        return _Response(_retain_reviews(facts))

    if limit == 3:
        with pytest.raises(review.ReviewIncomplete, match="budget"):
            _investigate(context, _Model(handler), max_calls=limit)
    else:
        result = _investigate(context, _Model(handler), max_calls=limit)
        assert len(result["reviews"]) == 2
    assert seen == [["T1", "T2"], ["T1"], ["T2"], ["T2"]][:limit]


def test_retry_resumes_only_validated_groups_and_charges_all_attempts():
    device = _device_inverter("dev-inv-1", [(f"d{i}", i, True, 16) for i in range(1, 5)])
    rows = [_row(f"s{n}", [_path("dev-inv-1", f"d{i}") for i in ids])
            for n, ids in [(1, (1, 2)), (2, (3, 4))]]
    context = _context(rows, [device])
    states = []
    context.save_review = lambda state: states.append(json.loads(json.dumps(state)))
    seen = []

    class GatewayError(Exception):
        status_code = 502

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        seen.append([task["task_id"] for task in facts["tasks"]])
        if len(seen) in (1, 3, 4):
            raise GatewayError()
        return _Response(_retain_reviews(facts))

    with pytest.raises(GatewayError):
        _investigate(context, _Model(handler), max_calls=5)
    context.review_checkpoint = states[-1]
    assert context.review_checkpoint["model_calls"] == 4
    assert "image_url" not in json.dumps(states)
    actual = _investigate(context, _Model(handler), max_calls=5)
    assert seen == [["T1", "T2"], ["T1"], ["T2"], ["T2"], ["T2"]]
    assert len(actual["reviews"]) == 2
    context.review_checkpoint = states[-1]
    assert _investigate(context, _Model(handler), max_calls=5) == actual
    assert len(seen) == 5
    context.mapping["device_version"] = "device-v2"
    with pytest.raises(review.ReviewIncomplete, match="budget"):
        _investigate(context, _Model(handler), max_calls=5)


@pytest.mark.parametrize("changed", ["run", "drawing", "model", "prompt", "image", "evidence"])
def test_checkpoint_matches_exact_review_and_rechecks_evidence(changed, monkeypatch):
    context = _single_candidate_context()
    states = []
    context.save_review = lambda state: states.append(json.loads(json.dumps(state)))
    model = _Model(lambda blocks: _Response(_retain_reviews(_candidate_facts(blocks)[0])))
    _investigate(context, model, max_calls=3, model_identity="model-a")
    context.review_checkpoint = states[-1]
    if changed == "run":
        context.run_id = "another-run"
    elif changed == "drawing":
        context.drawing_version = "another-version"
    elif changed == "prompt":
        monkeypatch.setattr(review, "_CANDIDATE_PROMPT", review._CANDIDATE_PROMPT + " ")
    elif changed == "image":
        monkeypatch.setattr(review, "_original", lambda *args: b"changed")
    elif changed == "evidence":
        response = next(iter(context.review_checkpoint["responses"].values()))
        response["reviews"][0]["evidence_uids"] = ["E9999"]
        with pytest.raises(review.ReviewIncomplete):
            _investigate(context, model, max_calls=3, model_identity="model-a")
        assert len(model.calls) == 1
        return
    identity = "model-b" if changed == "model" else "model-a"
    _investigate(context, model, max_calls=3, model_identity=identity)
    assert len(model.calls) == 2


def test_truncated_order_review_resumes_only_unanswered_rows_within_budget():
    from pv_agent.review_json import ReviewTruncated

    rows = [dict(_row(f"s{i}", []), declared_drawing_inverter_uid="inv") for i in range(4)]
    context = _context(rows, [])
    context.save_review = lambda state: setattr(context, "review_checkpoint", json.loads(json.dumps(state)))
    seen = []

    def handler(blocks):
        facts = _order_facts(blocks)
        assert len(facts) == 4
        focus = [item for item in facts if item.get("requested_fields")]
        seen.append([item["drawing_string_uid"] for item in focus])
        if len(focus) > 2:
            raise ReviewTruncated("output limit")
        return _Response(dict(orders=[], labels=[], unresolved=[
            dict(string_uid=item["drawing_string_uid"], fields=["revision"],
                 evidence_uids=item["evidence_refs"], basis="原图不足以判定归属")
            for item in focus
        ]))

    with pytest.raises(review.ReviewIncomplete, match="budget"):
        _investigate(context, _Model(handler), max_calls=2)
    findings = _investigate(context, _Model(handler), max_calls=3)
    assert seen == [["S1", "S2", "S3", "S4"], ["S1", "S2"], ["S3", "S4"]]
    assert context.review_checkpoint["model_calls"] == 3
    result, = findings["reviews"]
    assert [r["string_uid"] for r in result["unresolved"]] == ["s0", "s1", "s2", "s3"]


@pytest.mark.parametrize("failure", ["repeated_position", "wrong_target", "truncated"])
def test_split_order_review_keeps_global_positions_and_rejects_out_of_scope_results(failure):
    from pv_agent.review_json import ReviewTruncated

    context = _context([_row(sid, [], drawing_inverter_uid="inv") for sid in ("a", "b")], [])

    def handler(blocks):
        focus = [item for item in _order_facts(blocks) if item.get("requested_fields")]
        if len(focus) > 1 or failure == "truncated":
            raise ReviewTruncated("output limit")
        item, = focus
        return _Response(dict(orders=[dict(
            string_uid="S2" if failure == "wrong_target" else item["drawing_string_uid"],
            number=1, evidence_uids=item["evidence_refs"], basis="接入表首行",
        )], labels=[], unresolved=[]))

    model = _Model(handler)
    with pytest.raises(review.ReviewIncomplete, match={
        "wrong_target": "unrequested", "repeated_position": "position", "truncated": "output limit",
    }[failure]):
        _investigate(context, model, max_calls=3)
    assert len(model.calls) == (3 if failure == "repeated_position" else 2)


def test_order_review_resolves_unique_printed_code_with_matching_evidence():
    rows = []
    for index, (sid, code) in enumerate((("s3", "S01"), ("s2", "S02"), ("s1", "S03"))):
        row = _row(sid, [], original_code=code)
        row.update(declared_drawing_inverter_uid="inv-1", declared_drawing_mppt_no=index + 1)
        rows.append(row)
    context = _context(rows, [])
    facts_seen = []

    def handler(blocks):
        facts = _order_facts(blocks)
        facts_seen.extend(facts)
        return _Response({"orders": [], "labels": [], "unresolved": [
            dict(string_uid=item["original_code"], fields=["revision"],
                 evidence_uids=item["evidence_refs"], basis="原图无法确认MPPT归属")
            for item in facts if item.get("requested_fields")
        ]})

    findings = _investigate(context, _Model(handler), max_calls=2)
    assert findings is not None
    assert {item["original_code"]: item["drawing_string_uid"] for item in facts_seen} == {
        "S01": "S3", "S02": "S2", "S03": "S1",
    }
    unresolved = findings["reviews"][0]["unresolved"]
    assert sorted(item["string_uid"] for item in unresolved) == ["s1", "s2", "s3"]
    assert all(item["fields"] == ["revision"] for item in unresolved)


@pytest.mark.parametrize("corrected", [True, False])
def test_revision_only_review_rechecks_wrong_field_and_never_replaces_verified_position(corrected):
    row = _row("s1", [], drawing_inverter_uid="inv", status="confirmed",
               drawing_string_no=3, connection_order=3)
    row["mppt_check"] = "different"
    context = _context([row], [])
    context.save_review = lambda state: setattr(context, "review_checkpoint", json.loads(json.dumps(state)))

    def handler(blocks):
        item, = _order_facts(blocks)
        assert item["requested_fields"] == ["revision"]
        retry = context.review_checkpoint["model_calls"] == 2
        if retry:
            assert 'fields=["revision"]' in blocks[1]["text"]
        return _Response(dict(orders=[], labels=[], unresolved=[
            dict(string_uid=item["drawing_string_uid"], fields=["revision" if corrected and retry else "order"],
                 evidence_uids=item["evidence_refs"], basis="接入表和走线标注一致")
        ]))

    model = _Model(handler)
    if corrected:
        findings = _investigate(context, model, max_calls=2)
        assert not findings["orders"]
        assert findings["reviews"][0]["unresolved"][0]["fields"] == ["revision"]
    else:
        with pytest.raises(review.ReviewIncomplete, match="revision"):
            _investigate(context, model, max_calls=2)
    assert len(model.calls) == context.review_checkpoint["model_calls"] == 2
    assert len(context.review_checkpoint["responses"]) == int(corrected)


def test_order_review_rejects_ambiguous_printed_code():
    rows = []
    for sid in ("s1", "s2"):
        row = _row(sid, [], original_code="S01")
        row.update(declared_drawing_inverter_uid="inv-1", declared_drawing_mppt_no=1)
        rows.append(row)
    context = _context(rows, [])

    def handler(blocks):
        facts = _order_facts(blocks)
        return _Response({"orders": [], "labels": [], "unresolved": [
            dict(string_uid="S01", fields=["revision"],
                 evidence_uids=item["evidence_refs"], basis="原图无法确认MPPT归属")
            for item in facts if item.get("requested_fields")
        ]})

    with pytest.raises(review.ReviewIncomplete, match="unrequested"):
        _investigate(context, _Model(handler), max_calls=2)


@pytest.mark.parametrize("correct", [True, False])
def test_order_evidence_outside_row_requires_a_new_answer(correct):
    rows = [
        _row("s1", [], drawing_inverter_uid="inv-1", evidence_refs=("ev-1",),
             status="confirmed", drawing_string_no=1),
        _row("s2", [], drawing_inverter_uid="inv-1", evidence_refs=("ev-2",),
             status="confirmed", drawing_string_no=1),
    ]
    context = _context(rows, [], evidence=[
        dict(uid="ev-1", unit_uid="unit-1", bbox=[0, 0, 2, 2]),
        dict(uid="ev-2", unit_uid="unit-1", bbox=[3, 0, 5, 2]),
    ])
    seen = []

    def handler(blocks):
        facts = _order_facts(blocks)
        focus = [item for item in facts if item.get("requested_fields")]
        seen.append(blocks)
        wrong = len(seen) == 1 or not correct
        return _Response({"orders": [], "labels": [], "unresolved": [
            dict(string_uid=item["drawing_string_uid"], fields=["order"],
                 evidence_uids=[focus[0]["evidence_refs"][0]] if wrong else item["evidence_refs"],
                 basis="原图接入顺序无法确认")
            for item in focus
        ]})

    model = _Model(handler)
    if correct:
        findings = _investigate(context, model, max_calls=2)
        assert findings is not None
        assert len(findings["reviews"][0]["unresolved"]) == 2
        assert any("上次回复被拒绝" in block.get("text", "") for block in seen[1])
    else:
        with pytest.raises(review.ReviewIncomplete, match="evidence"):
            _investigate(context, model, max_calls=2)
    assert len(model.calls) == 2

def test_order_review_splits_batch_when_model_times_out():
    context = _context([
        _row("a", [], drawing_inverter_uid="inv"),
        _row("b", [], drawing_inverter_uid="inv"),
    ], [])
    seen = []

    def handler(blocks):
        focus = [item for item in _order_facts(blocks) if item.get("requested_fields")]
        seen.append([item["drawing_string_uid"] for item in focus])
        if len(focus) > 1:
            raise TimeoutError("model timeout")
        item, = focus
        return _Response(dict(orders=[], labels=[], unresolved=[
            dict(string_uid=item["drawing_string_uid"], fields=["order"],
                 evidence_uids=item["evidence_refs"], basis="接入位置被遮挡")
        ]))

    findings = _investigate(context, _Model(handler), max_calls=3)
    assert findings is not None
    assert seen == [["S1", "S2"], ["S1"], ["S2"]]
    assert sorted(item["string_uid"] for item in findings["reviews"][0]["unresolved"]) == ["a", "b"]

@pytest.mark.parametrize("case", ["unknown", "duplicate", "omitted"])
def test_order_answer_mismatch_is_reasked_once(case):
    rows = [
        _row("s1", [], drawing_inverter_uid="inv-1", evidence_refs=("ev-1",),
             status="confirmed", drawing_string_no=1),
        _row("s2", [], drawing_inverter_uid="inv-1", evidence_refs=("ev-2",),
             status="confirmed", drawing_string_no=1),
    ]
    context = _context(rows, [], evidence=[
        dict(uid="ev-1", unit_uid="unit-1", bbox=[0, 0, 2, 2]),
        dict(uid="ev-2", unit_uid="unit-1", bbox=[3, 0, 5, 2]),
    ])
    seen = []

    def answer(item):
        return dict(string_uid=item["drawing_string_uid"], fields=["order"],
                    evidence_uids=item["evidence_refs"], basis="原图接入顺序无法确认")

    def handler(blocks):
        facts = _order_facts(blocks)
        focus = [item for item in facts if item.get("requested_fields")]
        seen.append(blocks)
        if len(seen) == 1:
            if case == "unknown":
                items = [dict(answer(item), string_uid="S07") for item in focus]
            elif case == "duplicate":
                items = [answer(focus[0]), answer(focus[0])]
            else:
                items = [answer(focus[0])]
        else:
            items = [answer(item) for item in focus]
        return _Response({"orders": [], "labels": [], "unresolved": items})

    model = _Model(handler)
    findings = _investigate(context, model, max_calls=2)
    assert findings is not None
    assert len(findings["reviews"][0]["unresolved"]) == 2
    assert len(model.calls) == 2
    assert any("上次回复被拒绝" in block.get("text", "") for block in seen[1])

def test_order_revision_must_match_pdf_text_layer():
    import pymupdf

    document = pymupdf.open()
    page = document.new_page(width=300, height=300)
    page.insert_text((100, 100), "S17(12)", fontsize=12)
    rect = page.search_for("S17(12)")[0]
    pdf = document.tobytes()
    row = _row("s1", [], drawing_inverter_uid="inv-1", status="confirmed", drawing_string_no=1)
    context = _context([row], [])
    context.snapshot.evidence["sources"][0]["sha256"] = sha256(pdf).hexdigest()
    context.snapshot.evidence["evidence"][0]["bbox"] = [rect.x0, rect.y0, rect.x1, rect.y1]
    context.original_files = {"drawing.pdf": pdf}
    seen = []

    def handler(blocks):
        item, = _order_facts(blocks)
        seen.append(blocks)
        if len(seen) == 1:
            return _Response(dict(revision=dict(
                drawing_uids=[item["drawing_string_uid"]], field="original_code", observed="S07(12)",
                evidence_uids=item["evidence_refs"], reason="原图字形辨认为S07",
            )))
        return _Response({"orders": [], "labels": [], "unresolved": [
            dict(string_uid=item["drawing_string_uid"], fields=["order"],
                 evidence_uids=item["evidence_refs"], basis="PDF文字层为S17")
        ]})

    model = _Model(handler)
    findings = _investigate(context, model, max_calls=2)
    assert findings is not None
    assert len(model.calls) == 2
    assert len(findings["reviews"][0]["unresolved"]) == 1
    assert any("does not match printed PDF text S17" in block.get("text", "") for block in seen[1])

def test_candidate_malformed_revision_is_reasked_with_feedback():
    context = _single_candidate_context()
    seen = []

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        task = facts["tasks"][0]
        evidence = task["rows"][0]["evidence_refs"][0]
        seen.append(blocks)
        if len(seen) == 1:
            return _Response({"reviews": [{
                "task_id": task["task_id"], "decision": "revise",
                "evidence_uids": [evidence], "basis": "尝试修订",
                "revision": {"drawing_uids": "S1", "field": "original_code",
                             "observed": "S07", "reason": "字形"},
            }]})
        return _Response({"reviews": [{
            "task_id": task["task_id"], "decision": "retain",
            "evidence_uids": [evidence], "basis": "保留候选", "revision": None,
        }]})

    model = _Model(handler)
    findings = _investigate(context, model, max_calls=3)
    assert findings is not None
    assert len(model.calls) == 2
    assert findings["reviews"][0]["decision"] == "retain"
    assert any("上次回复被拒绝" in block.get("text", "") for block in seen[1])


def test_candidate_revision_must_match_pdf_text_layer():
    import pymupdf

    document = pymupdf.open()
    page = document.new_page(width=300, height=300)
    page.insert_text((100, 100), "S17(12)", fontsize=12)
    rect = page.search_for("S17(12)")[0]
    pdf = document.tobytes()
    context = _single_candidate_context()
    context.mapping["strings"]["s1"]["original_code"] = "S17"
    context.snapshot.topology["strings"][0]["original_code"] = "S17"
    context.snapshot.evidence["sources"][0]["sha256"] = sha256(pdf).hexdigest()
    context.snapshot.evidence["evidence"][0]["bbox"] = [rect.x0, rect.y0, rect.x1, rect.y1]
    context.original_files = {"drawing.pdf": pdf}
    seen = []

    def handler(blocks):
        followup = blocks[0]["text"].startswith(review._CANDIDATE_FOLLOWUP_PROMPT)
        facts, _ = _candidate_facts(blocks, followup=followup)
        task = facts["tasks"][0]
        row = task["rows"][0]
        evidence = row["evidence_refs"][0]
        seen.append(blocks)
        if len(seen) == 1:
            return _Response({"reviews": [{
                "task_id": task["task_id"], "decision": "revise",
                "evidence_uids": [evidence], "basis": "字形辨认为S07",
                "revision": {"drawing_uids": [row["drawing_string_uid"]],
                             "field": "original_code", "observed": "S07(12)",
                             "evidence_uids": [evidence], "reason": "原图字形辨认为S07"},
            }]})
        return _Response({"reviews": [{
            "task_id": task["task_id"], "decision": "retain",
            "evidence_uids": [evidence], "basis": "PDF文字层为S17", "revision": None,
        }]})

    model = _Model(handler)
    findings = _investigate(context, model, max_calls=3)
    assert findings is not None
    assert len(model.calls) == 2
    assert findings["reviews"][0]["decision"] == "retain"
    assert any("does not match printed PDF text S17" in block.get("text", "") for block in seen[1])


def test_candidate_batch_limit_caps_calls():
    device = _device_inverter("dev-inv-1", [(f"d{i}", i, True, 16) for i in range(1, 12)])
    rows = [_row(f"s{i}", [_path("dev-inv-1", f"d{i}")]) for i in range(1, 12)]
    context = _context(rows, [device])
    batches = []

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        batches.append(len(facts["tasks"]))
        return _Response(_retain_reviews(facts))

    result = _investigate(context, _Model(handler), max_calls=3)
    assert len(result["reviews"]) == 11
    assert sorted(batches) == [1, 10]

def test_candidate_budget_counts_complete_answers_not_rows():
    device = _device_inverter("dev-inv-1", [(f"d{i}", i, True, 16) for i in range(1, 8)])
    rows = [_row(f"s{i}-{j}", [_path("dev-inv-1", f"d{i}")]) for i in range(1, 8) for j in range(3)]
    context = _context(rows, [device])
    batches = []

    def handler(blocks):
        facts, _ = _candidate_facts(blocks)
        batches.append(len(facts["tasks"]))
        assert all(len(item["rows"]) == 3 for item in facts["tasks"])
        return _Response(_retain_reviews(facts))

    result = _investigate(context, _Model(handler), max_calls=2)
    assert len(result["reviews"]) == 7 and batches == [7]
    assert {sid for item in result["reviews"] for sid in item["drawing_uids"]} == set(context.mapping["strings"])

@pytest.mark.parametrize("status", ["confirmed", "unmatched"])
def test_source_checked_access_keeps_device_differences_without_redrawing(status):
    row = _row("s", [], drawing_inverter_uid="inv", status=status, drawing_string_no=7, connection_order=7)
    row.update(mppt_check="different", mppt_connection_order=2)
    context = _context([row], [])
    checks = dict(inverter="supported", mppt="supported", connection_order="supported")
    context.snapshot.topology["relations"]["string_connections"] = [dict(string_uid="s", source_checks=checks)]
    model = _Model(lambda _: pytest.fail("independently verified drawing must be preserved"))
    assert _investigate(context, model, max_calls=1) is None
    assert not model.calls and row["mppt_check"] == "different" and row["status"] == status

    def handler(blocks):
        item, = _order_facts(blocks)
        assert item["requested_fields"] == ["revision"]
        return _Response(dict(orders=[], labels=[], unresolved=[
            dict(string_uid=item["drawing_string_uid"], fields=["revision"],
                 evidence_uids=item["evidence_refs"], basis="核验尚未完成")
        ]))

    for field in checks:
        checks[field] = "not_checked"
        assert _investigate(context, _Model(handler), max_calls=1)["reviews"]
        checks[field] = "supported"
    if status == "confirmed":
        row["count_basis"] = "conflict"
    else:
        row["mppt_connection_order"] = None
    assert _investigate(context, _Model(handler), max_calls=1)["reviews"]


def test_no_access_plan_surplus_stays_unmatched_when_every_active_rank_is_attached():
    first = _row("s1", [], drawing_inverter_uid="inv", status="confirmed", drawing_string_no=1)
    first.update(method="drawing_string_no", active_count=1, drawing_mppt_no=None)
    extra = _row("s2", [], drawing_inverter_uid="inv", status="unmatched", drawing_string_no=2)
    extra["drawing_mppt_no"] = None
    context = _context([first, extra], [], inverters=[dict(uid="inv", access_diagram=dict(status="absent"))])
    checks = dict(inverter="supported")
    context.snapshot.topology["relations"]["string_connections"] = [
        dict(string_uid=sid, source_checks=checks) for sid in ("s1", "s2")]
    assert _investigate(context, _Model(lambda _: pytest.fail("no access sheet to reopen")), max_calls=1) is None
    assert extra["status"] == "unmatched" and extra["connection_order"] is None

    def handler(blocks):
        focus, = [r for r in _order_facts(blocks) if r.get("requested_fields")]
        assert focus["requested_fields"] == ["order", "revision"]
        return _Response(dict(orders=[], labels=[], unresolved=[
            dict(string_uid=focus["drawing_string_uid"], fields=focus["requested_fields"],
                 evidence_uids=focus["evidence_refs"], basis="需核对缺号与有效串")]))

    diagram = context.snapshot.topology["inverters"][0]["access_diagram"]
    for row, field, value in [(diagram, "status", "pending"), (checks, "inverter", "not_checked"),
                              (first, "active_count", 2), (extra, "label_status", "inferred"),
                              (extra, "drawing_string_no", 3), (extra, "membership_status", "unresolved")]:
        before = row[field]
        row[field] = value
        assert _investigate(context, _Model(handler), max_calls=1)["reviews"]
        row[field] = before
