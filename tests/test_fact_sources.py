import asyncio
import base64
from hashlib import sha256
from io import BytesIO
import json
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pymupdf
import pytest

from pv_agent.fact_baseline import freeze_baseline
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from pv_topology.workspace.fact_sources import observe_drawing, review_sources
from test_drawing_facts import explain_access, read_drawing
from test_minimal_pipeline import wiring_pdf


def _prepare_pdf(root, fixture=wiring_pdf):
    from pv_topology import tools

    fixture(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    return store, task


def _independent_observation(store, task, unit_id, source_ref, count, basis, review_session="test-review"):
    from pv_agent import coverage

    coverage.record_reviewer_views(store, task, [{
        "role": "reviewer", "unit_id": unit_id, "source_ref": source_ref,
        "full": True, "overlay": False, "review_session": review_session,
    }])
    return coverage.record_independent_observation(
        store, task, unit_ids=[unit_id], count=count, basis=basis, review_session=review_session
    )


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "drawing.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    return inventory, json.dumps(doc)


def confirm(root, context, raw, *views, task_id="task", **kwargs):
    return review_sources(root, context, raw, task_id=task_id, view_ids=[v["view_id"] for v in views],
                          facts_digest=validate(raw, context=context).facts_digest, basis="核对全页与接线", **kwargs)


def test_no_views_wrong_crop_and_overview_do_not_pass(tmp_path, source):
    context, raw = source
    left, image = observe_drawing(tmp_path, context, "task", "U1", bbox=[0, 0, 55, 90], scale=2)
    assert Image.open(BytesIO(image)).size == (110, 180)
    assert left["png_sha256"] == sha256(image).hexdigest()
    overview, _ = observe_drawing(tmp_path, context, "task", "U1", scale=0.5)
    assert not overview["can_cite"]
    for args in ((), (left,), (overview,), (left, overview)):
        result = confirm(tmp_path, context, raw, *args)
        assert "review_id" not in result
        missing = [i for i in result["issues"] if i["code"] == "EVIDENCE_NOT_VIEWED"]
        assert "E2" in {i["targets"][0] for i in missing}
        assert any(i["code"] == "INCOMPLETE_PAGE_VIEW" for i in result["issues"])
    right, _ = observe_drawing(tmp_path, context, "task", "U1", bbox=[55, 0, 140, 90])
    reviewed = confirm(tmp_path, context, raw, left, right)
    assert "source_review" in reviewed["checked"]
    saved = tmp_path / "fact-reviews" / (reviewed["review_id"] + ".json")
    receipt = freeze_baseline(tmp_path / "base.json", raw, context=context, task_id="task", review=saved)
    assert len(receipt["review"]["views"]) == 2
    assert receipt["review_id"] == reviewed["review_id"]
    assert "publication" in reviewed["not_checked"]


def test_review_bound_to_original_task_and_supplied_facts(tmp_path, source):
    context, raw = source
    full, _ = observe_drawing(tmp_path, context, "task", "U1")
    with pytest.raises(ValueError, match="SOURCE_VIEW"):
        confirm(tmp_path, context, raw, full, task_id="other")
    with pytest.raises(ValueError, match="SOURCE_VIEW"):
        confirm(tmp_path, context, raw, {"view_id": "../outside"})
    with pytest.raises(ValueError, match="SOURCE_VIEW"):
        confirm(tmp_path, context, raw, {"view_id": "0" * 64})
    other_path = tmp_path / "other.pdf"
    with pymupdf.open(stream=context.source, filetype="pdf") as pdf:
        pdf[0].insert_text((12, 19), "NEW")
        pdf.save(other_path)
    changed = DrawingInventory.from_bytes(other_path.read_bytes())
    with pytest.raises(ValueError, match="SOURCE_VIEW"):
        confirm(tmp_path, changed, json.dumps(dict(json.loads(raw), inventory_id=changed.inventory_id)), full)
    with pytest.raises(ValueError, match="FACTS_CHANGED"):
        review_sources(tmp_path, context, raw, task_id="task", view_ids=[full["view_id"]],
                       facts_digest="old", basis="先前版本")
    report = confirm(tmp_path, context, raw, full)
    saved = tmp_path / "fact-reviews" / (report["review_id"] + ".json")
    record = json.loads(saved.read_bytes())
    record["views"][0]["png_sha256"] = "0" * 64
    saved.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="SOURCE_REVIEW"):
        freeze_baseline(tmp_path / "baseline.json", raw, context=context, task_id="task", review=saved)
    assert not (tmp_path / "baseline.json").exists()


@pytest.mark.parametrize("bbox", [[-1, 0, 50, 20], [0, 0, 141, 90], [40, 50, 40, 60], [True, 3, 6, 9]])
def test_crop_requires_exact_source_bounds(source, tmp_path, bbox):
    with pytest.raises(ValueError):
        observe_drawing(tmp_path, source[0], "task", "U1", bbox=bbox)
    assert not (tmp_path / "fact-views").exists()


def test_pi_only_accepts_independent_count_from_trusted_ledger(tmp_path):
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools
    from pv_topology import tools
    store, task = _prepare_pdf(tmp_path)
    path = tmp_path / "array.pdf"
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, context.inventory_id)
    explain_access(doc)
    raw = json.dumps(doc).encode()
    from pv_agent.settings import AgentSettings

    gateway = Mock(store=store, expected=2, delivery=None, settings=AgentSettings(_env_file=None))
    gateway._bound_task.return_value = task
    gateway.available.return_value = []
    bridge = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    sandbox = AsyncMock()
    sandbox.read.return_value = raw

    def call(**args):
        return asyncio.run(bridge.invoke("drawing_facts", args, sandbox))

    blocks = call(action="view", unit_id="U1")["content"]
    view = json.loads(blocks[0]["text"])
    assert blocks[1]["type"] == "image"
    assert sha256(base64.b64decode(blocks[1]["data"])).hexdigest() == view["png_sha256"]
    assert not sandbox.read.await_count
    args = dict(action="review", view_ids=[view["view_id"]], basis="图上只有一路",
                facts_digest=validate(raw, context=context).facts_digest, difference_basis="原预期重复统计")
    first = json.loads(call(**args)["content"][0]["text"])
    assert "INDEPENDENT_COUNT_REQUIRED" in [i["code"] for i in first["issues"]]
    assert "review_id" not in first
    assert "error" in call(**args, independent_review_id="invented")
    _, meta = tools.view_unit(store, task, "P1")
    wrong = _independent_observation(store, task, "P1", meta["source_ref"], 3, "三路")
    conflict = json.loads(call(**args, independent_review_id=wrong["observation_id"])["content"][0]["text"])
    assert "INDEPENDENT_COUNT_CONFLICT" in [i["code"] for i in conflict["issues"]]
    right = _independent_observation(store, task, "P1", meta["source_ref"], 1, "一路", "second")
    accepted = json.loads(call(**args, independent_review_id=right["observation_id"])["content"][0]["text"])
    review = tmp_path / "fact-reviews" / (accepted["review_id"] + ".json")
    with pytest.raises(ValueError, match="SOURCE_REVIEW_COUNT_STORE_REQUIRED"):
        freeze_baseline(tmp_path / "base.json", raw, context=context, task_id=task, review=review, expected_count=2)
    with pytest.raises(ValueError, match="SOURCE_REVIEW"):
        freeze_baseline(tmp_path / "base.json", raw, context=context, task_id=task, review=review, expected_count=3,
                        count_store=store)
    receipt = freeze_baseline(tmp_path / "base.json", raw, context=context, task_id=task, review=review, expected_count=2,
                              count_store=store)
    assert receipt["review"]["independent"]["review_session"] == "second"
    assert not gateway.delivery


def test_freeze_reconstructs_pixels_even_if_record_digest_was_rebuilt(tmp_path, source):
    from pv_topology.contracts.artifacts import fingerprint

    context, raw = source
    full, _ = observe_drawing(tmp_path, context, "task", "U1")
    result = confirm(tmp_path, context, raw, full)
    folder = tmp_path / "fact-reviews"
    data = json.loads((folder / (result["review_id"] + ".json")).read_bytes())
    data["views"][0]["png_sha256"] = "1" * 64
    rebuilt = folder / (fingerprint(data) + ".json")
    rebuilt.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="SOURCE_REVIEW_IMAGE_MISMATCH"):
        freeze_baseline(tmp_path / "baseline.json", raw, context=context, task_id="task", review=rebuilt)


def test_rotated_original_uses_display_coordinates(tmp_path):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=100, height=200)
        page.draw_rect((15, 32, 28, 66), fill=(0, 0, 0))
        page.set_rotation(90)
        context = DrawingInventory.from_bytes(pdf.tobytes())
    view, png = observe_drawing(tmp_path, context, "task", "U1", bbox=[134, 15, 168, 28], scale=2)
    image = Image.open(BytesIO(png))
    assert view["bbox"] == [134, 15, 168, 28]
    assert image.size == (68, 26) and image.getpixel((33, 12)) == (0, 0, 0)


def test_unrelated_reviewer_page_cannot_justify_a_changed_count(tmp_path):
    pytest.importorskip("pydantic_settings")
    from pv_agent.coverage import fact_count_evidence, record_count
    from pv_topology import tools
    from test_minimal_pipeline import two_page_pdf

    store, task = _prepare_pdf(tmp_path, two_page_pdf)
    path = tmp_path / "array.pdf"
    ctx = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, ctx.inventory_id)
    explain_access(doc)
    doc["evidence"].append(dict(doc["evidence"][0], id="blank", unit_id="U2"))
    doc["survey"].append(dict(unit_id="U2", decision="ignore", roles=["notes"], refs=["blank"], basis="空白"))
    views = [observe_drawing(tmp_path, ctx, task, unit)[0] for unit in ("U1", "U2")]
    _, meta = tools.view_unit(store, task, "P2")
    obs = _independent_observation(store, task, "P2", meta["source_ref"], 1, "只看空白页")
    expected, independent, _ = fact_count_evidence(store, task, ctx, 2, obs["observation_id"])
    report = confirm(tmp_path, ctx, json.dumps(doc), *views, task_id=task, expected_count=expected,
                     independent=independent, difference_basis="计数差异")
    assert "INDEPENDENT_COUNT_COVERAGE" in {issue["code"] for issue in report["issues"]}
    assert "review_id" not in report
    _, original = tools.view_unit(store, task, "P1")
    record_count(store, task, count=1, unit_id="P1", source_ref=original["source_ref"],
                 basis="图上一路", external_expected=2, independent_review_id=obs["observation_id"],
                 difference_basis="计数差异")
    expected, independent, record = fact_count_evidence(store, task, ctx, 2, None)
    revised = confirm(tmp_path, ctx, json.dumps(doc), *views, task_id=task, expected_count=expected,
                      independent=independent, count_record=record)
    assert "INDEPENDENT_COUNT_COVERAGE" in {issue["code"] for issue in revised["issues"]}
    assert "review_id" not in revised


def test_fractional_pdf_crop_keeps_actual_pixels_within_limit(tmp_path):
    from pv_topology.workflow.pdf_views import PDF_RENDER_MAX_PIXELS

    with pymupdf.open() as pdf:
        pdf.new_page(width=4100, height=1200)
        context = DrawingInventory.from_bytes(pdf.tobytes())
    view, png = observe_drawing(tmp_path, context, "task", "U1", bbox=[.5, .5, 4000.5, 1000.5], scale=1)
    image = Image.open(BytesIO(png))
    assert image.width * image.height <= PDF_RENDER_MAX_PIXELS
    assert not view["can_cite"]


def test_pi_coverage_guides_large_page_before_facts_and_resumes(tmp_path):
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools
    from pv_agent.settings import AgentSettings

    path = tmp_path / "large.pdf"
    wiring_pdf(path)
    with pymupdf.open(path) as pdf:
        pdf[0].set_mediabox(pymupdf.Rect(0, 0, 4100, 1200))
        pdf.saveIncr()
    gateway = Mock(settings=AgentSettings(_env_file=None), delivery=None, expected=None)
    gateway.available.return_value = []
    gateway._bound_task.return_value = "task"
    sandbox = AsyncMock()

    def call(**args):
        # Each invocation reopens the task from disk, without an in-memory ledger.
        bridge = BookletTools(gateway, Mock(), [], path, tmp_path, None)
        result = asyncio.run(bridge.invoke("drawing_facts", args, sandbox))
        assert "error" not in result, result
        return json.loads(result["content"][0]["text"])

    overview = call(action="view", unit_id="U1")
    assert not overview["can_cite"]
    plan = call(action="coverage")
    assert plan["complete"] is False and "coverage_id" not in plan
    left, right = plan["next_views"]
    assert overview["next_views"] == [left, right]
    assert call(**left)["can_cite"]
    assert call(action="coverage")["next_views"] == [right]
    assert call(**right)["can_cite"]
    result = call(action="coverage")
    assert result["complete"] and result["next_views"] == [] and result["view_count"] == 2
    assert result["coverage_id"] == call(action="coverage")["coverage_id"]
    sandbox.read.assert_not_awaited()


def test_review_only_requests_unseen_strips_and_keeps_holes(tmp_path, source):
    context, raw = source
    views = [observe_drawing(tmp_path, context, "task", "U1", bbox=b)[0]
             for b in ([0, 0, 40, 90], [40, 0, 100, 20], [40, 70, 100, 90], [100, 0, 140, 90])]
    report = confirm(tmp_path, context, raw, *views)
    issue, = [i for i in report["issues"] if i["code"] == "INCOMPLETE_PAGE_VIEW"]
    assert issue["locations"] == [dict(unit_id="U1", bbox=[40, 20, 100, 70])]
    request, = issue["next_views"]
    assert request == dict(action="view", unit_id="U1", bbox=[40, 20, 100, 70], scale=1)
    extra, _ = observe_drawing(tmp_path, context, "task", "U1", bbox=request["bbox"], scale=request["scale"])
    assert "review_id" in confirm(tmp_path, context, raw, extra, *views)


def test_coverage_id_binds_current_task_and_never_replaces_pixel_review(tmp_path, source):
    from pv_topology.workspace.fact_sources import source_coverage

    context, raw = source
    view, _ = observe_drawing(tmp_path, context, "task", "U1")
    token = source_coverage(tmp_path, context, "task")["coverage_id"]
    args = dict(task_id="task", coverage_id=token, basis="核对全页与接线",
                facts_digest=validate(raw, context=context).facts_digest)
    proof = review_sources(tmp_path, context, raw, **args)
    assert proof["review_id"] == confirm(tmp_path, context, raw, view)["review_id"]
    with pytest.raises(ValueError, match="either view_ids or coverage_id"):
        review_sources(tmp_path, context, raw, view_ids=[], **args)
    with pytest.raises(ValueError, match="SOURCE_VIEW_MISMATCH"):
        source_coverage(tmp_path, context, "another-task")
    observe_drawing(tmp_path, context, "task", "U1", bbox=[15, 15, 80, 60])
    with pytest.raises(ValueError, match="SOURCE_COVERAGE_CHANGED"):
        review_sources(tmp_path, context, raw, **args)
    (tmp_path / "fact-views" / (view["view_id"] + ".json")).write_text("{}")
    with pytest.raises(ValueError, match="SOURCE_VIEW_MISMATCH"):
        source_coverage(tmp_path, context, "task")


def test_subpixel_gap_gets_renderable_crop_and_invalid_input_is_rejected(tmp_path, source):
    from pv_topology.workspace.fact_sources import source_coverage

    context, raw = source
    full, _ = observe_drawing(tmp_path, context, "task", "U1", bbox=[1e-8, 0, 140, 90])
    request, = source_coverage(tmp_path, context, "task")["next_views"]
    assert request["bbox"] == [0, 0, 1, 90]
    strip, _ = observe_drawing(tmp_path, context, "task", "U1", bbox=request["bbox"], scale=1)
    assert "review_id" in confirm(tmp_path, context, raw, strip, full)
    with pytest.raises(ValueError, match="pixel"):
        observe_drawing(tmp_path, context, "task", "U1", bbox=[0, 0, 1e-8, 90])


def test_large_station_can_fetch_remaining_views_without_skipping_layouts(tmp_path):
    import ezdxf
    from pv_topology.workspace.fact_sources import source_coverage

    path = tmp_path / "drawing.dxf"
    cad = ezdxf.new()
    cad.modelspace().add_line((-10, -5), (20, 80))
    cad.saveas(path)
    with pymupdf.open() as pdf:
        for _ in range(32):
            pdf.new_page(width=10, height=10)
        context = DrawingInventory.from_sources({"main": ("drawing.pdf", pdf.tobytes(), None),
                                                 "ref1": ("ref0.dxf", path.read_bytes(), path)})
    first = source_coverage(tmp_path, context, "task")
    assert first["has_more"] and len(first["next_views"]) == 32
    assert first["missing_units"] == len(context.units())
    for request in first["next_views"]:
        observe_drawing(tmp_path, context, "task", request["unit_id"], bbox=request["bbox"], scale=request["scale"])
    second = source_coverage(tmp_path, context, "task")
    assert not second["has_more"] and not second["complete"]
    assert {r["unit_id"] for r in second["next_views"]} == {k for k in context.units() if k.startswith("ref1-")}
    for request in second["next_views"]:
        observe_drawing(tmp_path, context, "task", request["unit_id"], bbox=request["bbox"])
    assert source_coverage(tmp_path, context, "task")["complete"]


def test_missing_rectangles_partition_unseen_cells_without_overlap():
    from random import Random

    from pv_topology.workflow.fact_sources import coverage_gaps

    def cells(bounds):
        x, y, r, b = map(int, bounds)
        return {(i, j) for i in range(x, r) for j in range(y, b)}

    rng = Random(101)
    page = [0, 0, 20, 20]
    for _ in range(150):
        unseen = cells(page)
        views = []
        for _ in range(rng.randrange(1, 15)):
            x, r = sorted(rng.sample(range(21), 2))
            y, b = sorted(rng.sample(range(21), 2))
            rect = [x, y, r, b]
            cite = rng.choice([True, False])
            views.append(dict(unit_id="U1", bbox=rect, can_cite=cite))
            if cite:
                unseen -= cells(rect)
        _, gaps = coverage_gaps({"U1": {"bbox": page}}, views)
        for bounds in gaps.get("U1", []):
            missing = cells(bounds)
            assert missing and missing <= unseen
            unseen -= missing
        assert not unseen
