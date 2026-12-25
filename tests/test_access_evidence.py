from hashlib import sha256

import pymupdf
import pytest

from pv_topology.tools.access_evidence import verify_access
from test_association import drawing, inverter, solve


@pytest.fixture(params=[0, 90])
def gap(request):
    snapshot, _ = drawing({"A": [["S01"], ["S02"], ["S03"], ["S05", "S04"]]})
    snapshot.topology["inverters"][0]["access_diagram"] = {"status": "present"}
    rel = snapshot.topology["relations"]
    links = rel["string_connections"]
    links[0]["connection_order"] = dict(status="confirmed", value=1, evidence_uids=["A"])
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=400)
        page.set_rotation(request.param)
        def write(x, y, label):
            page.insert_text(pymupdf.Point(x, y) * page.derotation_matrix, label, fontsize=8, rotate=request.param)
        for offset, values in enumerate([["01", "/", "03"], ["03", "05", "04"]]):
            y = 40 + 60 * offset
            write(10, y, "Terminal")
            write(10, y+15, "String")
            for n, value in enumerate(values):
                write(100+n*50, y, str(offset*3+n+1))
                write(100+n*50, y+15, value)
        words = page.get_text("words")
        raw = doc.tobytes()
        snapshot.evidence.update(sources=[dict(uid="s", sha256=sha256(raw).hexdigest())],
                                 units=[dict(uid="page", source_uid="s", kind="pdf_page", decision="reference", page=1)])
        for n, (word, track, link) in enumerate(zip([2, 4, 6, 10, 12, 14], [1, 1, 2, 3, 4, 4],
                                                    [0, None, 1, 2, 3, 4]), 1):
            uid = f"port-{n}"
            box = pymupdf.Rect(words[word][:4]) * page.rotation_matrix
            snapshot.evidence["evidence"].append(dict(uid=uid, unit_uid="page", bbox=list(box)))
            snapshot.topology["terminals"].append(dict(uid=uid, original_code=str(n), evidence_uids=[uid],
                                                       usage_status="unused" if link is None else "used"))
            rel["terminal_mppts"].append(dict(source_uid=uid, target=dict(status="confirmed", target_uid=f"A-MPPT{track}")))
            if link in (0, 3, 4):
                links[link]["terminal"].update(status="confirmed", target_uid=uid, basis="access_table")
    return snapshot, {"page.pdf": raw}, dict(inverter_uid="A", unit_uid="page", marker_words=[3, 5, 7, 11, 13, 15])


def test_repeated_marks_consume_positions_without_binding_the_disputed_strings(gap):
    snapshot, files, locator = gap
    orders = verify_access(snapshot, files, [locator])
    assert [(row["string_uid"], row["number"]) for row in orders] == [("A-4", 4), ("A-5", 5)]
    mapping = solve((snapshot, {"orders": orders}), inverter("A", [[1, -2], [3], [4], [5, 6]]))
    assert mapping["strings"]["A-4"]["stringNo"] == 5
    assert mapping["strings"]["A-5"]["stringNo"] == 6
    assert all(mapping["strings"][sid]["status"] == "candidate" for sid in ("A-2", "A-3"))
    assert mapping["summary"]["attached_modules"] == 3


def test_reverse_terminal_printing_keeps_numeric_physical_order():
    snapshot, _ = drawing({"A": [["S01"], ["S02"], ["S03"], ["S05", "S04"]]})
    snapshot.topology["inverters"][0]["access_diagram"] = {"status": "present"}
    relations = snapshot.topology["relations"]
    links = relations["string_connections"]
    links[0]["connection_order"] = dict(status="confirmed", value=1, evidence_uids=["A"])
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=400)
        rows = [
            [("3", "03"), ("2", "/"), ("1", "01")],
            [("6", "04"), ("5", "05"), ("4", "03")],
        ]
        for row, columns in enumerate(rows):
            y = 40 + row * 60
            page.insert_text((10, y), "Terminal", fontsize=8)
            page.insert_text((10, y + 15), "String", fontsize=8)
            for column, (terminal, marker) in enumerate(columns):
                x = 100 + column * 50
                page.insert_text((x, y), terminal, fontsize=8)
                page.insert_text((x, y + 15), marker, fontsize=8)
        words = page.get_text("words")
        raw = pdf.tobytes()
    snapshot.evidence.update(
        sources=[dict(uid="s", sha256=sha256(raw).hexdigest())],
        units=[dict(uid="page", source_uid="s", kind="pdf_page", decision="reference", page=1)],
    )
    markers = {1: "01", 2: "/", 3: "03", 4: "03", 5: "05", 6: "04"}
    tracks = {1: 1, 2: 1, 3: 2, 4: 3, 5: 4, 6: 4}
    printed_links = {1: 0, 2: None, 3: 1, 4: 2, 5: 3, 6: 4}
    marker_indices = []
    for number in range(1, 7):
        terminal, = [word for word in words if word[4] == str(number)]
        x = (terminal[0] + terminal[2]) / 2
        marker, = [word for word in words if word[4] == markers[number]
                   and abs((word[0] + word[2]) / 2 - x) < 6 and word[1] > terminal[1]]
        marker_indices.append(words.index(marker))
        uid = f"port-{number}"
        link = printed_links[number]
        snapshot.evidence["evidence"].append(
            dict(uid=uid, unit_uid="page", bbox=list(terminal[:4])))
        snapshot.topology["terminals"].append(dict(
            uid=uid, original_code=str(number), evidence_uids=[uid],
            usage_status="unused" if link is None else "used"))
        relations["terminal_mppts"].append(dict(
            source_uid=uid, target=dict(status="confirmed", target_uid=f"A-MPPT{tracks[number]}")))
        if link in (0, 3, 4):
            links[link]["terminal"].update(status="confirmed", target_uid=uid, basis="access_table")
    assert marker_indices != sorted(marker_indices)
    locator = dict(inverter_uid="A", unit_uid="page", marker_words=marker_indices)
    orders = verify_access(snapshot, {"page.pdf": raw}, [locator])
    assert [(row["string_uid"], row["number"]) for row in orders] == [("A-4", 4), ("A-5", 5)]
    with pytest.raises(ValueError):
        verify_access(snapshot, {"page.pdf": raw}, [dict(locator, marker_words=list(reversed(marker_indices)))])


@pytest.mark.parametrize("fault", ["omitted", "wrong_row", "shift", "forged", "changed", "occupied", "conflict"])
def test_incomplete_or_conflicting_table_never_reranks(gap, fault):
    snapshot, files, locator = gap
    if fault == "omitted":
        locator["marker_words"].pop(2)
    elif fault == "wrong_row":
        locator["marker_words"][2] = 6
    elif fault == "shift":
        locator["marker_words"].reverse()
    elif fault == "forged":
        locator["orders"] = [1, 2, 3]
    elif fault == "changed":
        files["page.pdf"] += b" "
    elif fault == "occupied":
        snapshot.topology["terminals"][1]["usage_status"] = "used"
    else:
        snapshot.topology["relations"]["string_connections"][0]["connection_order"]["value"] = 2
    with pytest.raises(ValueError):
        verify_access(snapshot, files, [locator])


def test_pi_investigates_access_even_after_inverter_identity_is_known(gap, monkeypatch):
    pytest.importorskip("celery")
    pytest.importorskip("opensandbox")
    from types import SimpleNamespace
    import json
    from unittest.mock import AsyncMock, Mock
    from pv_agent import pi_association
    from pv_agent.settings import AgentSettings
    from pv_service import worker
    from pv_topology.contracts.device_snapshot import read_devices
    from test_device_snapshot import _payload

    snapshot, files, locator = gap
    snapshot.evidence["units"][0]["layout"] = None
    snapshot.topology["inverters"][0]["access_diagram"]["evidence_uids"] = []
    device = inverter("A", [[1, -2], [3], [4], [5, 6]])
    mapping = solve((snapshot, {}), device)
    assert mapping["inverters"]["A"]["status"] == "confirmed"
    ctx = SimpleNamespace(snapshot=snapshot, original_files=files, mapping=mapping,
                          devices=read_devices(_payload([device]), "819"), drawing_version="v", run_id="r",
                          review_checkpoint={}, save_review=Mock(), save_experiment=Mock(return_value={}))
    ctx.preview = lambda facts: solve((snapshot, facts), device)
    settings = AgentSettings(_env_file=None, booklet_runtime="pi")
    monkeypatch.setattr(worker, "_load_settings", lambda: settings)

    async def investigate(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        case = json.loads(references["case"][1])
        assert case["order_gaps"][0]["terminals"] == 6
        assert case["order_gaps"][0]["unresolved_connection_order"] == ["S02", "S03", "S05", "S04"]
        assert "missing" not in case["order_gaps"][0]
        output.mkdir()
        truncated = dict(locator, marker_words=locator["marker_words"][:-1])
        with pytest.raises(ValueError, match="physical terminal order"):
            validate_candidate({"models": [], "access": [truncated]})
        sandbox = SimpleNamespace(read=AsyncMock(), export=AsyncMock(return_value="/workspace/trial.json"))
        for bad in ([], {"inverter_scopes": []}, {"access": [truncated]}):
            sandbox.read.return_value = json.dumps(bad).encode()
            assert "error" in await tools.invoke("preview_association", {}, sandbox)
        sandbox.export.assert_not_awaited()
        for candidate, count in [({"access": [locator]}, 3), ({"access": []}, 1)]:
            sandbox.read.return_value = json.dumps(candidate).encode()
            result = await tools.invoke("preview_association", {}, sandbox)
            summary = json.loads(result["content"][0]["text"])
            assert summary["confirmed_strings"] == count
            assert summary["file"] == "/workspace/trial.json"
            trial = json.loads(sandbox.export.call_args.args[0])
            assert trial["mapping_id"] == summary["mapping_id"]
            assert trial["pending_devices"]["A-s3"]["drawing_uids"] == ["A-2"]
            assert "A-s2" not in trial["pending_devices"]
            assert len(trial["changed_strings"]) == count - 1
        assert ctx.mapping["summary"]["confirmed_strings"] == 1
        ctx.save_experiment.assert_not_called()
        ctx.save_review.assert_not_called()
        validate_candidate({"access": [locator]})
        assert case["evidence_types"]["access"]["targets"] == "order_gaps"
        assert set(case["evidence_types"]["access"]["locator"]) == set(locator)
        return {"model_calls": 1}

    monkeypatch.setattr(pi_association, "run_experiment", investigate)
    findings = worker._investigate_association(ctx)
    assert len(findings["orders"]) == 2
    ctx.review_checkpoint = ctx.save_review.call_args.args[0]
    assert findings == worker._investigate_association(ctx)
    ctx.save_experiment.assert_called_once()
    ctx.review_checkpoint["access"][0]["marker_words"].reverse()
    with pytest.raises(pi_association.ReviewIncomplete, match="physical terminal order"):
        worker._investigate_association(ctx)


def test_accepted_terminal_alone_cannot_confirm_a_repeated_marker(gap):
    snapshot, files, locator = gap
    links = snapshot.topology["relations"]["string_connections"]
    for link, port in zip(links[1:3], ("port-3", "port-4"), strict=True):
        link["terminal"].update(status="confirmed", target_uid=port, basis="access_table")
    assert [row["number"] for row in verify_access(snapshot, files, [locator])] == [4, 5]


def test_accepted_position_on_unresolved_terminal_cannot_be_reused(gap):
    snapshot, files, locator = gap
    links = snapshot.topology["relations"]["string_connections"]
    links[1]["connection_order"] = dict(status="confirmed", value=4, evidence_uids=["A"])
    with pytest.raises(ValueError, match="accepted order"):
        verify_access(snapshot, files, [locator])


@pytest.mark.parametrize("fault", [None, "one_view", "disagree", "wrong_ref", "duplicate", "occupied_twice",
                                   "other_candidate", "unverified", "same_view", "reserved", "same_number"])
def test_cross_page_pair_requires_independent_labels_and_two_unique_occupied_tracks(gap, monkeypatch, fault):
    from pv_topology.extract.glyph import recognition

    snapshot, files, locator = gap
    topology = snapshot.topology
    relations = topology["relations"]
    labels = {2: [], 3: []}
    with pymupdf.open(stream=files["page.pdf"], filetype="pdf") as doc:
        for n in labels:
            doc.new_page()
            snapshot.evidence["units"].append(dict(uid=f"u{n}", kind="pdf_page", source_uid="s",
                                                   decision="extract", page=n))
        files["page.pdf"] = doc.tobytes()
    snapshot.evidence["sources"][0]["sha256"] = sha256(files["page.pdf"]).hexdigest()
    for i in (2, 3):
        code = f"A-0{i}"
        string = topology["strings"][i-1]
        string["original_code"] = code
        link = relations["string_connections"][i-1]
        link["terminal"]["candidates"] = [f"port-{i+1}"]
        relations["series"][i-1].update(membership_reverse_status="supported", label_binding_status="supported")
        for n in labels:
            ref = f"label-{i}-{n}"
            bbox = [i, n if fault != "same_view" else 2, i+1, 5]
            string["evidence_uids"].append(ref)
            snapshot.evidence["evidence"].append(dict(uid=ref, unit_uid=f"u{n}", bbox=bbox, seqnos=[i]))
            labels[n].append(dict(code=code, count=1, mppt=f"MPPT{i}", bbox=bbox, seqnos=[i]))
    if fault == "one_view":
        labels[3].pop()
    elif fault == "disagree":
        labels[3][0]["mppt"] = "MPPT3"
    elif fault == "wrong_ref":
        labels[3][0]["seqnos"] = [8]
    elif fault == "duplicate":
        labels[3].append(dict(labels[3][1], seqnos=[7]))
    elif fault == "occupied_twice":
        relations["terminal_mppts"][4]["target"]["target_uid"] = "A-MPPT2"
        relations["string_connections"][3]["mppt"]["target_uid"] = "A-MPPT2"
    elif fault == "other_candidate":
        relations["string_connections"][1]["terminal"]["candidates"] = ["port-4"]
    elif fault == "unverified":
        relations["series"][1]["label_binding_status"] = "insufficient"
    elif fault == "same_number":
        topology["mppts"][2]["original_code"] = "MPPT2"
        for items in labels.values():
            items[1]["mppt"] = "MPPT2"
    elif fault == "reserved":
        relations["string_connections"][1]["connection_order"] = dict(status="confirmed", value=3, evidence_uids=["A"])
    monkeypatch.setattr(recognition, "original_labels", lambda page: iter(labels[page["page"]]))
    orders = verify_access(snapshot, files, [locator])
    assert [item["number"] for item in orders] == ([2, 3, 4, 5] if not fault else [4, 5])
    if not fault:
        assert all(item["inference"] == "cross_page_mppt" for item in orders[:2])
        assert {item["printed_number"] for item in orders[:2]} == {3}
        assert {"label-2-2", "label-2-3", "label-3-2", "label-3-3"} <= set(orders[0]["evidence_uids"])
        mapping = solve((snapshot, {"orders": orders}), inverter("A", [[1, -2], [3], [4], [5, 6]]))
        assert mapping["summary"]["confirmed_strings"] == 5
        assert relations["string_connections"][1]["terminal"]["status"] == "unresolved"
