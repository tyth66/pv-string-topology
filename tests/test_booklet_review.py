import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("litellm")

from pv_agent.booklet_review import BookletReview, _batches, _note_bounds, _pack, _read_json, _survey_basis
from pv_topology.contracts.artifacts import fingerprint


def test_reference_findings_preserve_per_page_basis():
    answer = {"missed_wiring": [], "basis": {"1": "目录", "2": "材料表"}}
    assert json.loads(_survey_basis(answer)) == answer["basis"]
    assert _survey_basis({"missed_wiring": ["P1"], "basis": "可能漏页"}) is None
    assert _survey_basis({"missed_wiring": [], "basis": {"1": None}}) is None
    report = {"missed_wiring": [5, "P7"], "basis": "目录引用已提取的接线页"}
    assert _survey_basis(report, {"5", "7"}) == report["basis"]
    assert _survey_basis(report, {"5"}) is None


@pytest.mark.parametrize("answer", [["PV02"], ["PV01"], [], ["PV02", "PV02"]])
def test_access_counts_printed_port_without_assuming_disputed_device(answer):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    ref = dict(unit_id="T", bbox=[10, 12, 18, 30])
    rows = [dict(terminal="PV01", source_ref=ref, usage_source_ref=ref, usage_status="unused", usage_marker="blank"),
            dict(terminal="PV02", source_ref=ref, usage_source_ref=ref, usage_status="unknown", usage_marker="B ZC01")]
    reviewer.crop = AsyncMock(return_value=[dict(type="text", text=json.dumps(dict(source_ref=ref)))])
    reviewer.ask = AsyncMock(return_value=dict(ports=answer))
    result = asyncio.run(reviewer.read_ports("T", "A", rows))
    assert result == (["PV02"] if answer == ["PV02"] else None)
    assert rows[1]["usage_status"] == "unknown"


def test_duplicate_decision_keys_are_rejected():
    assert not _read_json('{"decision":"conflict", "decision":"verified"}')


def test_transcribed_blocks_must_have_distinct_inverters():
    assert _read_json('[{"A":["S1"]},{"B":["S2"]}]') == {"A": ["S1"], "B": ["S2"]}
    assert not _read_json('[{"A":["S1"]},{"A":["S2"]}]')


def test_physical_inventory_is_reviewed_separately_from_ambiguous_wiring():
    inventory = [(["MPPT1", name], [({}, "target")]) for name in ("INV1", "INV2")]
    roof = [(["S01", None], [({}, "membership"), ({}, "inverter")])]
    assert list(_batches({"W": roof + inventory})) == [("W", inventory), ("W", roof)]


def test_resuming_keeps_reviewed_fields_and_still_requests_missing_relations():
    parent = dict(uid="track")
    link = dict(uid="link")
    pages = {"W": [(["MPPT1", "I"], [(parent, "target")]),
                   (["S01"], [(link, "inverter"), (link, "mppt")])]}
    covered = {("track", "target"), ("link", "inverter")}
    assert list(_batches(pages, covered)) == [("W", [(["S01"], [(link, "mppt")])])]
    assert not list(_batches(pages, covered | {("link", "mppt")}))


def test_connection_note_crop_includes_heading_and_continuation_on_current_sheet_only():
    def device(unit, right):
        return dict(source_refs=[dict(unit_id=unit), dict(bbox=[20, 40, 50, 52])],
                    tracks=[dict(source_ref=dict(bbox=[52, 40, right, 52])),
                            dict(source_ref=dict(bbox=[52, 65, 95, 78]))])
    bounds = _note_bounds([device("A", 126), device("B", 540)], "A")
    assert bounds[0] <= 20 and bounds[1] <= 40 and 126 <= bounds[2] < 540 and bounds[3] >= 78


@pytest.mark.parametrize("transient", [False, True])
def test_completed_reviews_survive_another_batch_timing_out(transient):
    import httpx
    gateway = Mock()
    gateway.confirm_booklet = AsyncMock(return_value={})
    gateway.request_delivery = AsyncMock()
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    systems, devices, parents = [], [], []
    for name in ("A", "B", "C", "D"):
        systems.append(dict(inverter_id=name, source_refs=[{"unit_id": name}]))
        devices.extend([dict(uid=name, original_code=name), dict(uid=name+"m", original_code="MPPT1")])
        parents.append(dict(uid=name+"p", source_uid=name+"m", target=dict(target_uid=name, status="confirmed")))
    top = dict(system_inverters=systems, strings=[], devices={"inventory": devices},
               relations=dict(series=[], string_connections=[], mppt_inverters=parents))

    async def review(uid, *_):
        if uid == "B":
            await asyncio.sleep(0)
            assert gateway.confirm_booklet.await_count == 2
            if transient:
                raise httpx.ReadTimeout("provider timeout")
            raise TimeoutError("delayed review")
        return [uid], "核对本页设备"

    reviewer.review_batch = review
    review = reviewer.confirm_pages(top, {"regions": []}, {}, ["目录"], ["index"])
    saved = [["A", "index"], ["C"]]
    if transient:
        asyncio.run(review)
        saved.append(["D"])
        assert reviewer.finding["rejected"][0]["unit_id"] == "B"
    else:
        with pytest.raises(TimeoutError, match="delayed review"):
            asyncio.run(review)
    assert [call.kwargs["unit_ids"] for call in gateway.confirm_booklet.await_args_list] == saved
    gateway.request_delivery.assert_not_awaited()


def _verified(rows):
    return dict(batch_id=fingerprint(dict(unit="W", rows=rows))[:12],
                decisions=[dict(row=i, decision="verified", observed=row) for i, row in enumerate(rows, 1)])


@pytest.mark.parametrize("case", ["contradiction", "missing", "duplicate", "wrong_value", "uncertain",
                                  "unknown_row", "extra_reason", "boolean", "wrong_batch"])
def test_batch_never_accepts_unverified_objects(case):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    rows = [["MPPT1", "I"], ["MPPT2", "I"]]
    answer = _verified([row.copy() for row in rows])
    items = answer["decisions"]
    if case == "contradiction":
        answer = dict(accept=answer["batch_id"], observation="原图与本批接入顺序冲突，不能确认")
    elif case == "missing":
        items.pop()
    elif case == "duplicate":
        items[1] = items[0]
    elif case == "wrong_value":
        items[1]["observed"][0] = "MPPT3"
    elif case == "uncertain":
        items[1]["decision"] = "insufficient"
    elif case == "unknown_row":
        items[1]["row"] = 3
    elif case == "extra_reason":
        items[1]["reason"] = "原图有误"
    elif case == "boolean":
        items[0]["row"] = True
    else:
        answer["batch_id"] = "old"
    reviewer.ask = AsyncMock(return_value=answer)
    records = [(row, [({}, "target")]) for row in rows]
    assert asyncio.run(reviewer.review_batch("W", records, [], {})) is None


@pytest.mark.parametrize("size", [2, 4, 8])
def test_gateway_failure_splits_before_repeating_the_same_request(size, monkeypatch):
    import httpx

    model, gateway = Mock(), Mock()
    gateway.settings.model_retries = 2
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reviewer = BookletReview(gateway, model, [], Mock())
    rows = [[f"MPPT{i}", "INV1"] for i in range(size)]
    error = httpx.HTTPStatusError("gateway", request=httpx.Request("POST", "https://test.invalid"),
                                  response=httpx.Response(502))
    answers = [SimpleNamespace(text=json.dumps(_verified(part))) for part in (rows[:size//2], rows[size//2:])]
    model.ainvoke = AsyncMock(side_effect=[error, *answers])
    records = [(row, [({}, "target")]) for row in rows]
    result = asyncio.run(reviewer.review_batch("W", records, [], {"W": []}))
    assert result[0] == ["W"] and all(code in result[1] for code, _ in rows)
    assert model.ainvoke.await_count == 3


@pytest.mark.parametrize("last_accepts", [True, False])
def test_dispute_is_carried_to_smaller_batches_and_requires_both_answers(last_accepts):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    rows = [[f"MPPT{i}", "INV1"] for i in range(1, 9)]
    records = [(row, [({}, "target")]) for row in rows]
    first, second = _verified(rows[:4]), _verified(rows[4:])
    rejection = dict(batch_id=_verified(rows)["batch_id"],
                     decisions=[dict(row=8, decision="conflict", reason="MPPT8归属存疑")])
    reviewer.ask = AsyncMock(side_effect=[
        rejection, first, second if last_accepts else rejection,
    ])
    result = asyncio.run(reviewer.review_batch("W", records, [], {"W": []}))
    assert all("MPPT8归属存疑" in call.args[0] for call in reviewer.ask.await_args_list[1:])
    if last_accepts:
        assert result[0] == ["W"] and all(code in result[1] for code, _ in rows)
    else:
        assert result is None
        assert reviewer.finding["batch_id"] == second["batch_id"]


def test_temporary_gateway_failure_retries_only_current_batch_and_charges_budget(monkeypatch):
    import httpx

    model, gateway, budget = Mock(), Mock(), Mock()
    gateway.settings.model_retries = 1
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    reviewer = BookletReview(gateway, model, [], budget)
    model.ainvoke = AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), SimpleNamespace(text='{"accepted":true}')])
    assert asyncio.run(reviewer.ask("prompt", ["P1"])) == {"accepted": True}
    assert budget.begin_model_call.call_count == 2
    model.ainvoke = AsyncMock(side_effect=ValueError("wrong input"))
    with pytest.raises(ValueError, match="wrong input"):
        asyncio.run(reviewer.ask("prompt", ["P1"]))
    assert model.ainvoke.await_count == 1


def test_partial_issue_answer_requires_separate_observations():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.ask = AsyncMock(side_effect=[
        {"defer": {"Q1": reason}, "fix": []} for reason in ("不完整", "无穿越", "无共同点")
    ])
    groups = {("P7", kind): [dict(issue_id=kind, description=kind)] for kind in ("axis", "registration")}
    answers = asyncio.run(reviewer.review_issues("P7", groups))
    assert [r["reason"] for r in answers] == ["无穿越", "无共同点"]


@pytest.mark.parametrize("decision", [True, None, False])
def test_registration_requires_explicit_negative_and_basis_to_defer(decision):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.ask = AsyncMock(return_value={"can_register": decision, "basis": "仅有局部间距"})
    groups = {("P9", "registration_unresolved"): [dict(issue_id="reg", description="配准控制点")]}
    answers = asyncio.run(reviewer.review_issues("P9", groups))
    assert bool(answers) is (decision is False)


@pytest.mark.parametrize("key", ["Q1", "cable_axis"])
def test_issue_replies_are_bound_to_question_numbers(key):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.ask = AsyncMock(return_value={"defer": {key: "原图没有接入标记"}, "fix": []})
    groups = {("P7", "unresolved"): [dict(description="unidentified axis", issue_id="u")]}
    answers = asyncio.run(reviewer.review_issues("P7", groups))
    if key == "Q1":
        assert answers[0]["issue_id"] == "u"
    else:
        assert answers is None and reviewer.finding["unit_id"] == "P7"


def test_tool_decision_preserves_explicit_views_and_rejects_boolean_order():
    pytest.importorskip("deepagents")
    from pv_agent.runtime import ConfirmationDecisionInput

    fields = dict(target_object="relation", field="connection_order", status="confirmed",
                  evidence_class="direct", reason="original row")
    assert ConfirmationDecisionInput(**fields).model_dump(exclude_unset=True) == fields
    item = ConfirmationDecisionInput(**fields, value=2, source_refs=[dict(unit_id="P1")])
    assert item.model_dump(exclude_unset=True)["source_refs"] == [{"unit_id": "P1"}]
    with pytest.raises(ValueError):
        ConfirmationDecisionInput(**fields, value=True)


@pytest.mark.parametrize("reply", ["wrong_order", "wrong_batch", "no_reason", "accepted"])
def test_model_must_read_actual_order_then_explicitly_accept_current_batch(reply):
    wiring = dict(unit_id="W", bbox=[5, 5, 10, 10])
    diagram = dict(unit_id="D", bbox=[5, 10, 100, 20])
    units = [dict(unit_id=name, kind="page", signals=dict(bounds=[0, 0, 100, 100])) for name in ("W", "D")]
    direct = dict(status="confirmed", method="computed")
    topology = dict(
        system_inverters=[dict(inverter_id="INV02", source_refs=[wiring],
                               diagram_rows=[dict(code="S04", source_ref=diagram)])],
        devices={"inverters": [dict(uid="inv", original_code="INV02")]},
        strings=[dict(string_id="S04", string_uid="s", source_ref=wiring, ordered_module_ids=["m"])],
        modules={"m": dict(source_ref=wiring)},
        relations=dict(
            series=[dict(uid="series", string_uid="s", membership=direct, order=direct)],
            mppt_inverters=[],
            string_connections=[dict(uid="connection", string_uid="s", inverter=dict(direct, target_uid="inv"),
                                     mppt=dict(status="unresolved", target_uid=None),
                                     terminal=dict(status="unresolved", target_uid=None),
                                     connection_order=dict(direct, value=1))],
        ),
    )
    artifacts = {"units": dict(units=units, regions=[]), "issues": {"issues": []}, "topology": topology}
    gateway = Mock()
    gateway.store.read_artifact.side_effect = lambda task, role: artifacts[role]
    gateway.confirm_booklet = AsyncMock(return_value={})
    gateway.request_delivery = AsyncMock(return_value={})

    async def view(role, name, args, scope, *, automatic):
        if name == "view_unit":
            meta = dict(scale=1, source_ref=dict(unit_id=args["unit_id"], bbox=args["bbox"]))
            return [dict(type="text", text=json.dumps(meta)), dict(type="image_url")]
        return {"open_issues": 0}

    gateway.invoke = view
    batch = dict(unit="W", rows=[["S04", [5, 5, 10, 10], "INV02", None, None, 1, [[8, 8]]]])
    responses = [
        {"INV02": ["S01" if reply == "wrong_order" else "S04"]},
        {"batch_id": "old" if reply == "wrong_batch" else fingerprint(batch)[:12],
         "decisions": [dict(row=1, decision="verified",
                            observed=[] if reply == "no_reason" else ["S04", "INV02", None, None, 1, [[8, 8]]])]},
    ]
    model = Mock()
    model.ainvoke = AsyncMock(side_effect=[SimpleNamespace(text=json.dumps(r)) for r in responses])
    asyncio.run(BookletReview(gateway, model, [], Mock()).review())
    if reply != "accepted":
        gateway.confirm_booklet.assert_not_awaited()
        gateway.request_delivery.assert_not_awaited()
        return
    gateway.request_delivery.assert_awaited_once()
    decisions = gateway.confirm_booklet.await_args.kwargs["decisions"]
    assert [d["field"] for d in decisions] == ["membership", "order", "inverter", "mppt", "terminal", "connection_order"]
    assert [d["field"] for d in decisions if d["status"] == "unresolved"] == ["mppt", "terminal"]


def test_same_mppt_number_on_two_inverters_preserves_both_physical_targets():
    systems = [dict(inverter_id=name, source_refs=[dict(unit_id="W")]) for name in ("I1", "I2")]
    devices = [dict(uid=key, original_code=name) for key, name in
               [("a", "I1"), ("b", "I2"), ("x", "MPPT3"), ("y", "MPPT3")]]
    parents = [dict(source_uid=mppt, target=dict(target_uid=inv)) for mppt, inv in [("x", "a"), ("y", "b")]]
    string = dict(string_id="S03", string_uid="s", source_ref=dict(unit_id="W", bbox=[0, 0, 1, 1]),
                  ordered_module_ids=[])
    link = dict(string_uid="s", inverter=dict(target_uid=None), terminal=dict(target_uid=None),
                mppt=dict(target_uid=None, candidates=["y", "x"]))
    pages = _pack(dict(strings=[string], devices=dict(all=devices), system_inverters=systems,
                       relations=dict(series=[dict(string_uid="s")], string_connections=[link],
                                      mppt_inverters=parents)))
    row, _ = pages["W"][0]
    assert row[2:6] == [None] * 4
    assert row[7] == [["I1", "MPPT3"], ["I2", "MPPT3"]]


def test_original_review_limits_ambiguity_to_the_investigated_path():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    issues = [dict(string_id="S01@A", source_ref=dict(unit_id="W"), resolution="两台设备可互换"),
              dict(source_ref=dict(unit_id="W"), resolution="跨页配准未决"),
              dict(string_id="S01@A", source_ref=dict(unit_id="X"), resolution="其他页问题")]
    reviewer.gateway.store.read_artifact.return_value = dict(issues=issues)
    reviewer.ask = AsyncMock(return_value=dict(accept="", observation="无法从图中确认"))
    reviewer.gateway.request_delivery = AsyncMock()
    ref = dict(unit_id="W", bbox=[5, 5, 10, 10])
    strings = [dict(string_id="S01@" + name, string_uid=name, source_ref=ref,
                    label_text=f"S01({n})", ordered_module_ids=[]) for name, n in [("A", 15), ("B", 16)]]
    unknown = dict(status="unresolved", target_uid=None)
    top = dict(system_inverters=[], strings=strings, devices={"inverters": [dict(uid="i", original_code="INV")]},
               relations=dict(series=[dict(uid="s" + s, string_uid=s, membership=unknown, order=unknown)
                                      for s in "AB"], mppt_inverters=[],
                              string_connections=[dict(uid="l" + s, string_uid=s, mppt=unknown, terminal=unknown,
                                                       inverter=unknown if s == "A" else dict(target_uid="i"))
                                                  for s in "AB"]))
    asyncio.run(reviewer.confirm_pages(top, {"regions": []}, {}, [], []))
    a, b = [call.args[0] for call in reviewer.ask.await_args_list]
    assert "两台设备可互换" in a and "两台设备可互换" not in b
    assert "S01(15)" in a and "S01(16)" in b
    assert "跨页配准未决" not in a + b and "其他页问题" not in a + b
    reviewer.gateway.confirm_booklet.assert_not_called()
    reviewer.gateway.request_delivery.assert_not_called()


@pytest.mark.parametrize("failure", ["first", "last", "timeout", "pair_gateway"])
def test_split_persists_each_accepted_half_and_never_delivers_partial(failure):
    import httpx

    gateway = Mock()
    gateway.confirm_booklet = AsyncMock(return_value={})
    gateway.request_delivery = AsyncMock()
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    devices = [dict(uid="inv", original_code="I")]
    parents = []
    half = 1 if failure == "pair_gateway" else 4
    for i in range(2 * half):
        devices.append(dict(uid=str(i), original_code=f"MPPT{i+1}"))
        parents.append(dict(uid=f"p{i}", source_uid=str(i), target=dict(target_uid="inv", status="confirmed")))
    systems = [dict(inverter_id="I", source_refs=[dict(unit_id="W")], diagram_rows=[dict(source_ref=dict(unit_id="D"))])]
    top = dict(system_inverters=systems, strings=[], devices={"inventory": devices},
               relations=dict(series=[], string_connections=[], mppt_inverters=parents))
    start = 0 if failure == "last" else half
    rows = [[f"MPPT{i+1}", "I"] for i in range(start, start+half)]
    accepted = _verified(rows)
    rejected = httpx.ReadTimeout("timeout") if failure == "timeout" else dict(accept="stale", observation="错批")
    first = (httpx.HTTPStatusError("gateway", request=httpx.Request("POST", "https://test.invalid"),
                                  response=httpx.Response(502))
             if failure == "pair_gateway" else dict(accept="", observation="有异议"))
    reviewer.ask = AsyncMock(side_effect=[first,
                                         *([accepted, rejected] if start == 0 else [rejected, accepted])])
    asyncio.run(reviewer.confirm_pages(top, {"regions": []}, {"W": []}, [], []))
    gateway.confirm_booklet.assert_awaited_once()
    assert [d["target_object"] for d in gateway.confirm_booklet.await_args.kwargs["decisions"]] == [
        f"p{i}" for i in range(start, start+half)]
    assert len(reviewer.finding["rejected"]) == 1
    gateway.request_delivery.assert_not_awaited()


def test_compressed_overview_is_replaced_with_recorded_detail_tiles():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())

    async def view(name, args):
        bbox = args["bbox"]
        meta = dict(scale=0.995 if bbox[2]-bbox[0] > 500 else 1, source_ref=dict(unit_id="P", bbox=bbox))
        return [dict(type="text", text=json.dumps(meta)), dict(type="image_url")]

    reviewer.tool = view
    assert asyncio.run(reviewer.originals([dict(unit_id="P", signals=dict(bounds=[0, 0, 900, 500]))]))
    assert [r["bbox"] for r in reviewer.refs["P"]] == [[0, 0, 450, 500], [450, 0, 900, 500]]
    assert len(reviewer.views["P"]) == 4


def test_access_inventory_is_reviewed_while_disputed_strings_remain_blocking():
    gateway = Mock()
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    devices = [dict(uid=name, original_code=name) for name in ("I", "M", "T")]
    row = dict(source_ref=dict(unit_id="table"), inverter_id="I", mppt="M")
    top = dict(
        system_inverters=[dict(inverter_id="I", source_refs=[dict(unit_id="roof")])],
        strings=[dict(string_uid="s", string_id="A", source_ref=dict(unit_id="roof", bbox=[1, 2, 3, 4]),
                      ordered_module_ids=[])],
        devices={"inventory": devices},
        source=dict(mppt_inventory=[row], terminal_inventory=[dict(row, terminal="T")], access_tables=[{}]),
        relations=dict(series=[dict(uid="s1", string_uid="s", membership={}, order={})],
                       string_connections=[dict(uid="c", string_uid="s",
                                                **{k: dict(target_uid=None) for k in ["inverter", "mppt", "terminal"]})],
                       mppt_inverters=[dict(uid="m", source_uid="M", target=dict(target_uid="I", status="confirmed"))],
                       terminal_mppts=[dict(uid="t", source_uid="T", target=dict(target_uid="M", status="confirmed"))]),
    )
    gateway.store.read_artifact.return_value = dict(issues=[dict(string_id="A", status="open")])
    gateway.confirm_booklet = AsyncMock(return_value={})
    gateway.request_delivery = AsyncMock()
    reviewer.review_batch = AsyncMock(return_value=(["table"], "表中列出端子及所属MPPT"))
    reviewer.refs["index"].append({"unit_id": "index"})
    asyncio.run(reviewer.review_access(top, {"regions": []}, done={("m", "target")},
                                       observations=["目录页无接线"], references=["index"]))
    gateway.confirm_booklet.assert_awaited_once()
    assert reviewer.partial_access
    assert gateway.confirm_booklet.await_args.kwargs["unit_ids"] == ["table", "index"]
    assert gateway.confirm_booklet.await_args.kwargs["source_refs"] == [{"unit_id": "index"}]
    assert reviewer.review_batch.await_args.args[1][0][0] == ["T", "M", "I"]
    assert reviewer.finding["blocked_strings"] == ["A"]
    gateway.request_delivery.assert_not_awaited()


def test_open_issue_blocks_inferred_string_by_uid_not_display_label():
    async def run(issues):
        gateway = Mock()
        reviewer = BookletReview(gateway, Mock(), [], Mock())
        devices = [dict(uid=name, original_code=name) for name in ("I", "M", "T")]
        row = dict(source_ref=dict(unit_id="table"), inverter_id="I", mppt="M")
        top = dict(
            system_inverters=[dict(inverter_id="I", source_refs=[dict(unit_id="roof")])],
            strings=[dict(
                string_uid="s", string_id="N05ZC02", original_code="N04ZC02",
                label_status="inferred", label_text="N0 4ZC02", route_id="r1",
                source_ref=dict(unit_id="roof", bbox=[1, 2, 3, 4]),
                ordered_module_ids=["m1", "m2"],
            )],
            modules={"m1": {"source_ref": dict(bbox=[0, 0, 1, 1])},
                     "m2": {"source_ref": dict(bbox=[1, 0, 2, 1])}},
            devices={"inventory": devices},
            source=dict(
                mppt_inventory=[row], terminal_inventory=[dict(row, terminal="T")],
                access_tables=[{}],
            ),
            relations=dict(
                series=[dict(
                    uid="s1", string_uid="s", module_uids=["m1", "m2"],
                    ordered_module_uids=["m1", "m2"],
                    reverse_status="supported", membership_reverse_status="supported",
                    label_binding_status="supported", unresolved_edges=[],
                    confirmed_segments=[],
                    membership=dict(status="confirmed", method="computed", evidence_uids=["e1"]),
                    order=dict(status="confirmed", method="computed", evidence_uids=["e1"]),
                    edge_observations=[dict(module_uids=["m1", "m2"], evidence_uids=["e1"])],
                )],
                string_connections=[dict(
                    uid="c", string_uid="s",
                    **{name: dict(status="confirmed", target_uid=target, observed_code=target)
                       for name, target in (("inverter", "I"), ("mppt", "M"), ("terminal", "T"))},
                    connection_order=dict(status="confirmed", value=2, evidence_uids=["e1"]),
                )],
                mppt_inverters=[dict(uid="m", source_uid="M", target=dict(target_uid="I", status="confirmed"))],
                terminal_mppts=[dict(uid="t", source_uid="T", target=dict(target_uid="M", status="confirmed"))],
            ),
        )
        gateway.store.read_artifact.return_value = dict(issues=issues)
        gateway.confirm_booklet = AsyncMock(return_value={})
        gateway.request_delivery = AsyncMock()
        captured = []
        async def batch(uid, records, *args, **kwargs):
            captured.extend(records)
            return ["table"], "表中列出端子及所属MPPT"
        reviewer.review_batch = batch
        reviewer.refs["index"].append({"unit_id": "index"})
        await reviewer.review_access(
            top, {"regions": []}, done={("m", "target")},
            observations=["目录页无接线"], references=["index"],
        )
        return captured, reviewer.finding

    blocked_records, blocked_finding = asyncio.run(run([dict(string_id="N05ZC02", status="open")]))
    assert blocked_finding["blocked_strings"] == ["N05ZC02"]
    assert all(
        all(item.get("string_uid") != "s" for item, _field in fields)
        for _facts, fields in blocked_records
    )
    open_records, open_finding = asyncio.run(run([]))
    assert open_finding["blocked_strings"] == []
    assert any(facts[0] == "N04ZC02@r1" for facts, _fields in open_records)


def test_issue_review_cites_each_original_and_excludes_unrelated_pages():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    for name in ("A", "B", "C"):
        reviewer.views[name].append({"type": "image_url"})
        reviewer.refs[name].append(dict(unit_id=name, bbox=[0, 0, 200, 200]))
    reviewer.ask = AsyncMock(return_value={"defer": {"Q1": "两页均未找到唯一走线路径"}, "fix": []})
    refs = [dict(unit_id=name, bbox=[10, 10, 15, 20]) for name in ("A", "B")]
    issue = dict(description="两块未归串", issue_id="unassigned", source_ref=refs[0], source_refs=refs)
    results = asyncio.run(reviewer.review_issues("A", {("A", "module_membership_unresolved"): [issue]}))
    assert reviewer.ask.await_args.args[1] == ["A", "B"]
    assert [ref["unit_id"] for ref in results[0]["checked_refs"]] == ["A", "B"]
    assert "B" in reviewer.ask.await_args.args[0]


def test_fix_does_not_stop_investigation_or_auto_defer_an_incorrect_path():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    groups = {(key, "axis"): [dict(description="走线", issue_id=key)] for key in "ABCD"}
    reviewer.ask = AsyncMock(side_effect=[
        {"fix": [{"question": "Q1", "basis": "可定位到 S02"}], "defer": {}},
        *[{"fix": [], "defer": {"Q1": "无法唯一归串"}} for _ in range(3)],
    ])
    results = asyncio.run(reviewer.investigate_issues(groups))
    assert reviewer.ask.await_count == 4
    assert [r["issue_id"] for r in results] == ["B", "C", "D"]
    assert reviewer.finding["issues"][0]["unit_id"] == "A"


def test_no_series_proof_requires_the_actual_member_sequence():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    row = ["S01", [0, 0, 10, 10], "I", "MPPT1", "PV1", 1, [[5, 3], [8, 3]]]
    records = [(row, [({}, "membership")])]
    answer = _verified([row])
    item = answer["decisions"][0]
    reviewer.ask = AsyncMock(return_value=answer)
    for reading in (2, [[8, 3], [5, 3]], row[-1]):
        item["observed"] = ["S01", "I", "MPPT1", "PV1", 1, reading]
        assert bool(asyncio.run(reviewer.review_batch("W", records, [], {}))) == (reading == row[-1])


@pytest.mark.parametrize("digest,open_count", [(None, 1), ("current", 2), ("current", 0)])
def test_resume_table_review_reuses_bound_fields_and_rechecks_remaining_pages(
    tmp_path, monkeypatch, digest, open_count,
):
    from pv_agent import booklet_review

    gateway = Mock()
    gateway.units = {"W", "T", "index"}
    gateway.receipt = tmp_path / "receipt.json"
    gateway.receipt.write_text(json.dumps({"string_count_digest": digest}))
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    ledger = dict(units=[dict(unit_id=name, kind="page") for name in gateway.units])
    top = dict(system_inverters=[dict(inverter_id="A")])
    artifacts = dict(topology=top, units=ledger, result=dict(
        open_issues=open_count, reverse_check=dict(strings=2, membership_supported=2)))
    gateway.store.read_artifact.side_effect = lambda task, key: artifacts[key]
    decision = dict(target_object="known", field="target", binding={})
    document = dict(batches=[dict(unit_ids=["T"], decisions=[decision])])
    monkeypatch.setattr(booklet_review.coverage, "selection_digest", lambda *_: digest)
    for name, result in [("load_document", document), ("validate_document", None),
                         ("prune_stale_relation_decisions", document), ("validate_relation_decisions", None),
                         ("unique_decisions", {("known", "target"): decision})]:
        monkeypatch.setattr(booklet_review.confirmations, name, Mock(return_value=result))
    monkeypatch.setattr(booklet_review, "_pack", lambda _: {"W": [(["S1"], [({"uid": "pending"}, "order")])]})
    reviewer.review_tables = AsyncMock(return_value=True)
    reviewer.review_access = AsyncMock()
    reviewer.originals = AsyncMock(return_value=True)
    reviewer.survey = AsyncMock(return_value="目录")
    reviewer.confirm_pages = AsyncMock()
    asyncio.run(reviewer.resume())
    reviewer.review_access.assert_not_awaited()
    if open_count:
        asyncio.run(reviewer.resume(after_investigation=True))
        reviewer.confirm_pages.assert_not_awaited()
        reviewer.review_tables.assert_awaited_once_with(top, ledger)
        assert reviewer.retained_keys(top, ledger) == {("known", "target")}
    else:
        reviewer.review_tables.assert_not_awaited()
        reviewer.confirm_pages.assert_awaited_once_with(top, ledger, {}, ["目录"], ["index"], {("known", "target")})
        reviewer.views["index"].append({"type": "image_url"})
        asyncio.run(reviewer.resume(after_investigation=True))
        assert reviewer.originals.await_args.args[0] == []
        assert reviewer.confirm_pages.await_count == 2


def test_issue_with_table_count_and_drawing_path_reviews_both():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.string_refs["S02"] = dict(unit_id="W", bbox=[2, 3, 7, 8])
    issue = dict(description="表18，走线15", issue_id="count", string_id="S02",
                 source_ref=dict(unit_id="T", bbox=[10, 20, 15, 30]))
    reviewer.ask = AsyncMock(return_value={"defer": {"Q1": "表与走线冲突"}, "fix": []})
    for name in ["T", "W"]:
        reviewer.views[name].append(dict(type="image_url"))
        reviewer.refs[name].append(dict(unit_id=name, bbox=[0, 0, 100, 100]))
    checked = asyncio.run(reviewer.review_issues("T", {("T", "access_table_count_conflict"): [issue]}))
    assert reviewer.ask.await_args.args[1] == ["T", "W"]
    assert [r["unit_id"] for r in checked[0]["checked_refs"]] == ["T", "W"]


@pytest.mark.parametrize("pages", [["P1", "P2"], ["P1"], ["P1", "P1"], ["P1", "P3"]])
def test_survey_normalizes_one_observation_per_requested_page(pages):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.ask = AsyncMock(return_value=dict(
        missed_wiring=[], basis=[dict(page=page, purpose="图纸目录") for page in pages]))
    result = asyncio.run(reviewer.survey(["P1", "P2"], {}, [], {"units": []}))
    if pages == ["P1", "P2"]:
        assert json.loads(result) == {"P1": "图纸目录", "P2": "图纸目录"}
    else:
        assert result is None


@pytest.mark.parametrize("transient", [True, False])
def test_page_transport_error_preserves_peer_observations_without_auto_deferral(transient):
    import httpx
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    groups = {(uid, "axis"): [dict(description="线", issue_id=uid)] for uid in "ABCD"}
    answer = {"fix": [], "defer": {"Q1": "无唯一接入位置"}}
    error = httpx.ReadTimeout("timeout") if transient else ValueError("bad data")
    reviewer.ask = AsyncMock(side_effect=[answer, error, answer, answer])
    if transient:
        results = asyncio.run(reviewer.investigate_issues(groups))
        assert [item["issue_id"] for item in results] == ["A", "C", "D"]
        assert reviewer.finding["issues"][0]["unit_id"] == "B"
    else:
        with pytest.raises(ValueError, match="bad data"):
            asyncio.run(reviewer.investigate_issues(groups))


def test_delivery_resumes_pending_fields_once_per_selected_drawing(tmp_path, monkeypatch):
    from pv_agent.runtime import _request_delivery_tool
    from pv_agent import booklet_review

    gateway = Mock(task="job", delivery=None, receipt=tmp_path / "receipt")
    gateway.receipt.write_text('{"string_count_digest":"a"}')
    gateway.request_delivery = AsyncMock(return_value={"count": 1, "problems": []})
    gateway.store.task_directory.return_value = tmp_path
    (tmp_path / "confirmations.json").write_text("{}")
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    reviewer.partial_access = True
    reviewer.resume = AsyncMock(return_value=None)
    current = {"open_issues": 3}
    gateway.store.read_artifact.side_effect = lambda _, key: current
    monkeypatch.setattr(booklet_review.coverage, "selection_digest", lambda *_: "a")
    tool = _request_delivery_tool(gateway, batch_review=reviewer)

    async def run():
        await tool.ainvoke({"decision": "still blocked"})
        reviewer.resume.assert_not_awaited()
        current["open_issues"] = 0
        await tool.ainvoke({"decision": "selected"})
        await tool.ainvoke({"decision": "unchanged"})
        reviewer.resume.assert_awaited_once_with(after_investigation=True)
        gateway.receipt.write_text('{"string_count_digest":"a","version":"v2"}')
        reviewer.resume.return_value = {"accepted": "version-2"}
        reply = await tool.ainvoke({"decision": "corrected"})
        assert json.loads(reply) == {"accepted": "version-2"}
        assert reviewer.resume.await_count == 2
        assert gateway.request_delivery.await_count == 3

    asyncio.run(run())


def test_transient_review_failure_is_retried_after_same_selection(tmp_path, monkeypatch):
    """A swallowed model timeout must not mark the selection as reviewed."""
    import httpx
    from pv_agent import booklet_review

    gateway = Mock(task="job", delivery=None, receipt=tmp_path / "selection.json")
    gateway.receipt.write_text('{"string_count_digest":"d"}')
    confirmations_file = tmp_path / "confirmations.json"
    confirmations_file.write_text("{}")
    gateway.units = {"W"}
    gateway.record = Mock()
    gateway.confirm_booklet = AsyncMock(return_value={})
    gateway.request_delivery = AsyncMock(return_value={"accepted": "v1"})
    reviewer = BookletReview(gateway, Mock(), [], Mock())
    reviewer.partial_access = True
    top = {"system_inverters": [{"inverter_id": "A"}], "strings": [], "relations": {}, "source": {}, "devices": {}}
    ledger = {"units": [], "regions": []}
    result = {"open_issues": 0, "reverse_check": {
        "strings": 1, "membership_supported": 1, "label_bindings_supported": 1}}
    artifacts = {"topology": top, "units": ledger, "result": result, "issues": {"issues": []}}
    gateway.store.read_artifact.side_effect = lambda task, key: artifacts[key]
    document = {"batches": [{"unit_ids": ["T"], "decisions": [
        {"target_object": "known", "field": "target", "binding": {}}]}]}
    monkeypatch.setattr(booklet_review.coverage, "selection_digest", lambda *_: "d")
    monkeypatch.setattr(booklet_review.confirmations, "record_path", lambda *_: confirmations_file)
    monkeypatch.setattr(booklet_review.confirmations, "load_document", lambda *_: document)
    monkeypatch.setattr(booklet_review.confirmations, "validate_document", lambda *a, **k: None)
    monkeypatch.setattr(booklet_review.confirmations, "prune_stale_relation_decisions",
                        lambda doc, *a, **k: doc)
    monkeypatch.setattr(booklet_review.confirmations, "validate_relation_decisions", lambda *a, **k: None)
    monkeypatch.setattr(booklet_review.confirmations, "unique_decisions",
                        lambda doc: {("known", "target"): doc["batches"][0]["decisions"][0]})
    monkeypatch.setattr(booklet_review, "required_relation_decisions", lambda _: {("u", "order")})
    monkeypatch.setattr(booklet_review, "_pack", lambda _: {
        "W": [(["S1"], [(
            {"uid": "u", "order": {"status": "confirmed", "method": "direct"}}, "order")])]})
    reviewer.review_batch = AsyncMock(side_effect=[
        httpx.ReadTimeout("provider timeout"),
        (["W"], "原图核对"),
    ])

    assert asyncio.run(reviewer.finish_pending()) is None
    assert reviewer.review_batch.await_count == 1
    assert asyncio.run(reviewer.finish_pending()) == {"accepted": "v1"}
    assert reviewer.review_batch.await_count == 2


def test_visual_observation_checks_printed_label_for_inferred_string():
    from pv_agent.booklet_review import _reading, _verified_readings

    facts = ["N04ZC02@P13-R1-B", [0, 0, 10, 10], "N05", "MPPT1", "PV02", 2, 17]
    assert _reading(facts)[0] == "N04ZC02"
    for code, accepted in (("N04ZC02", True), ("N05ZC02", False)):
        observed = _reading(facts)
        observed[0] = code
        answer = {"batch_id": "b", "decisions": [{"row": 1, "decision": "verified", "observed": observed}]}
        assert _verified_readings(answer, "b", [facts]) is accepted


def test_disputed_single_string_reopens_exact_label_and_binds_it_to_the_answer():
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.bounds = {"W": [0, 0, 500, 300]}
    facts = ["N05ZC03", [100, 200, 180, 216], "N05", "MPPT3", "PV06", 3, 18]
    reviewer.local_views = AsyncMock(return_value=(["W", "T"], [dict(type="image_url")]))
    evidence = dict(unit_id="W", bbox=[98, 198, 182, 218])
    crop = [dict(type="text", text=json.dumps(dict(source_ref=evidence))), dict(type="image_url")]
    reviewer.crop = AsyncMock(return_value=crop)
    answer = _verified([facts])
    answer["decisions"][0]["observed"] = [facts[0], *facts[2:]]
    reviewer.ask = AsyncMock(return_value=answer)
    refs = []
    result = asyncio.run(reviewer.review_batch("W", [(facts, [({}, "membership")])], [], {},
                                               dispute="相邻列标注读数冲突", refs=refs))
    assert result and refs == [evidence]
    reviewer.crop.assert_awaited_once_with("W", evidence["bbox"], 8)
    assert reviewer.ask.await_args.args[2][-2:] == crop
    answer["decisions"][0]["observed"][0] = "N04ZC03"
    refs.clear()
    rejected = asyncio.run(reviewer.review_batch("W", [(facts, [({}, "membership")])], [], {},
                                                 dispute="相邻列标注读数冲突", refs=refs))
    assert rejected is None and not refs


@pytest.mark.parametrize("second", [
    {"fix": [], "defer": {"Q1": "原图桥架引线"}},
    {"Q1": "仍缺少处置决定"},
    {"fix": ["修改走线"], "defer": {}},
])
def test_unwrapped_answer_gets_one_original_review_and_never_implies_a_decision(second):
    reviewer = BookletReview(Mock(), Mock(), [], Mock())
    reviewer.refs["P7"] = [dict(unit_id="P7", bbox=[10, 10, 40, 40])]
    reviewer.ask = AsyncMock(side_effect=[{"Q1": "疑似桥架"}, second])
    groups = {("P7", "unexplained_wiring"): [dict(issue_id="a", description="核查重复轮廓")]}
    answers = asyncio.run(reviewer.review_issues("P7", groups))
    assert reviewer.ask.await_count == 2
    assert reviewer.ask.await_args.args[1] == ["P7"]
    if second.get("fix") == []:
        assert answers == [dict(type="unresolved", issue_id="a", reason="原图桥架引线", checked_refs=reviewer.refs["P7"])]
    else:
        assert answers is None and reviewer.issue_findings
