"""Compact glyph review, ordered atlas binding and per-region cache behavior."""

import asyncio
import json
import shutil
from unittest.mock import patch

from mcp import ClientSession
from mcp.client.stdio import stdio_client
import pymupdf
import pytest

from pv_topology import tools
import pv_topology.extract.region_extraction as region_extraction
from pv_topology.extract.sources import source_info
from pv_topology.workflow.glyph_evidence import glyph_evidence
from _mcp_stdio import stdio_server_parameters


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "visible module array and labels"}


def _glyph_pdf(path, pages=1):
    with pymupdf.open() as document:
        for _ in range(pages):
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.draw_polyline([(34, 30), (37, 30), (37, 38), (36, 38), (36, 31), (34, 31)],
                               fill=(0, 0, 0), color=None, closePath=True)
            page.draw_polyline([(38.5, 30), (41.5, 30), (41.5, 31), (39.5, 31), (39.5, 38), (38.5, 38)],
                               fill=(0, 0, 0), color=None, closePath=True)
        document.save(path)


def _glyph_config(pages=(1,)):
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": list(pages), "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "outlined_text", "id_pattern": r"(K[79])",
                      "glyph_height_pt": [5, 9], "baseline_tolerance_pt": .5,
                      "character_gap_pt": 2, "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def _booklet(root, pages=1):
    _glyph_pdf(root / "drawing.pdf", pages=pages)
    store = tools.TaskStore(root)
    task = tools.discover(store, "drawing.pdf")["task_id"]
    units = [f"P{index}" for index in range(1, pages + 1)]
    for unit in units:
        tools.view_unit(store, task, unit)
    tools.classify_units(store, task, {unit: {**WIRING} for unit in units})
    return store, task, _glyph_config(range(1, pages + 1))


def _snapshot(directory):
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def test_extract_and_trial_summaries_include_glyph_review_and_pages(tmp_path):
    store, task, config = _booklet(tmp_path, pages=2)
    result = tools.extract(store, task, config)

    review = result["glyph_review"]
    assert review["unread_glyphs"] == 4
    assert set(review["regions"]) == {"P1-R1", "P2-R1"}
    for entry in review["regions"].values():
        assert entry["unread_glyphs"] == 2
        assert entry["glyph_count"] == 2
        assert len(entry["atlas_id"]) == 16
        assert entry["pages"] == [1]
    assert review["inspect"] == "read_artifact(role='glyphs', region_id='P1-R1', page=1)"
    assert review["submit"].startswith("extract(extraction_config=")
    assert "'glyph_chars'" in review["submit"] and "? unread" in review["submit"]
    assert "? keeps a glyph unread" in review["note"]
    assert "merges by region" in review["note"] and "{} clears it" in review["note"]
    assert "extraction_config" in review["note"] and "direct MCP uses config" in review["note"]
    assert "glyph_review" not in result["region_results"]["P1-R1"]

    trial = tools.trial_regions(store, task, ["P1-R1"], config)
    trial_review = trial["glyph_review"]
    assert trial_review["regions"] == {"P1-R1": review["regions"]["P1-R1"]}
    assert trial_review["inspect"] == (
        f"trial_glyphs(trial_id='{trial['trial_id']}', region_id='P1-R1', page=1)")
    assert trial_review["submit"].startswith(
        "trial_regions(region_ids=['P1-R1'], extraction_config=")
    assert "same_trial_config" in trial_review["submit"]
    assert "extract(extraction_config=...)" in trial_review["note"]
    assert "extract(config=...)" in trial_review["note"]
    assert "glyph_review" not in trial["region_results"]["P1-R1"]

    listing = tools.trial_glyphs(store, task, trial["trial_id"], "P1-R1")
    assert listing["glyph_count"] == 2
    assert len(listing["pages"]) == 1
    assert listing["atlas_id"] == review["regions"]["P1-R1"]["atlas_id"]
    page = tools.trial_glyphs(store, task, trial["trial_id"], "P1-R1", 1)
    assert page["meta"]["atlas_id"] == listing["atlas_id"]
    assert page["meta"]["glyph_count"] == 2
    assert page["image"].startswith(b"\x89PNG\r\n\x1a\n")


def test_glyph_chars_merge_by_region_and_empty_object_clears(tmp_path):
    store, task, config = _booklet(tmp_path, pages=2)
    initial = tools.extract(store, task, config)
    reviews = initial["glyph_review"]["regions"]
    first = {"atlas_id": reviews["P1-R1"]["atlas_id"], "chars": "K7"}
    second = {"atlas_id": reviews["P2-R1"]["atlas_id"], "chars": "K9"}

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        result = tools.extract(store, task, {"glyph_chars": {"P1-R1": first}})
        assert trial.call_count == 1
    assert {key: value["reused"] for key, value in result["region_results"].items()} == {
        "P1-R1": False, "P2-R1": True}
    assert set(result["glyph_review"]["regions"]) == {"P2-R1"}
    labels = tools.read_artifact(store, task, "manifest")["labels"]
    assert any(label["label_text"] == "K7" for label in labels)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        result = tools.extract(store, task, {"glyph_chars": {"P2-R1": second}})
        assert trial.call_count == 1
    assert {key: value["reused"] for key, value in result["region_results"].items()} == {
        "P1-R1": True, "P2-R1": False}
    assert "glyph_review" not in result
    labels = tools.read_artifact(store, task, "manifest")["labels"]
    assert {label["region_id"]: label["label_text"] for label in labels} == {
        "P1-R1": "K7", "P2-R1": "K9"}
    assert store.read_json(store.task_directory(task) / "settings.json")["glyph_chars"] == {
        "P1-R1": first, "P2-R1": second}

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        cleared = tools.extract(store, task, {"glyph_chars": {}})
        assert trial.call_count == 2
    assert all(not entry["reused"] for entry in cleared["region_results"].values())
    assert cleared["glyph_review"]["unread_glyphs"] == 4
    assert store.read_json(store.task_directory(task) / "settings.json")["glyph_chars"] == {}


def test_question_mark_preserves_unread_glyphs_and_partial_mapping_counts(tmp_path):
    store, task, config = _booklet(tmp_path)
    initial = tools.extract(store, task, config)
    region_id = "P1-R1"
    atlas_id = initial["glyph_review"]["regions"][region_id]["atlas_id"]

    unchanged = tools.extract(store, task, {"glyph_chars": {
        region_id: {"atlas_id": atlas_id, "chars": "??"}}})
    assert unchanged["glyph_review"]["regions"][region_id]["unread_glyphs"] == 2

    partial = tools.extract(store, task, {"glyph_chars": {
        region_id: {"atlas_id": atlas_id, "chars": "K?"}}})
    assert partial["glyph_review"]["regions"][region_id]["unread_glyphs"] == 1

    resolved = tools.extract(store, task, {"glyph_chars": {
        region_id: {"atlas_id": atlas_id, "chars": "K7"}}})
    assert "glyph_review" not in resolved


def test_glyph_binding_errors_are_actionable_and_atomic(tmp_path):
    store, task, config = _booklet(tmp_path)
    initial = tools.extract(store, task, config)
    region_id = "P1-R1"
    atlas_id = initial["glyph_review"]["regions"][region_id]["atlas_id"]
    glyph_ids = glyph_evidence(task, region_id, None, store=store)["pages"][0]["glyph_ids"]
    task_dir = store.task_directory(task)
    before = _snapshot(task_dir)

    bad_cases = [
        ({"glyph_chars": {region_id: {"atlas_id": "0" * 16, "chars": "K7"}}},
         "does not match current atlas"),
        ({"glyph_chars": {region_id: {"atlas_id": atlas_id, "chars": "K"}}},
         "must have 2 characters"),
        ({"glyph_chars": {region_id: {"atlas_id": atlas_id, "chars": "K 7"}}},
         "non-whitespace"),
        ({"glyph_chars": {"other": {"atlas_id": atlas_id, "chars": "K7"}}},
         "not a planned wiring region"),
        ({"glyph_chars": {region_id: {"atlas_id": atlas_id, "chars": "K7", "extra": True}}},
         "atlas_id and chars"),
        ({"glyph_map": {glyph_ids[0]: "X"},
          "glyph_chars": {region_id: {"atlas_id": atlas_id, "chars": "K7"}}},
         "conflicts with existing config.glyph_map"),
    ]
    for config_value, message in bad_cases:
        with pytest.raises(ValueError, match=message):
            tools.extract(store, task, config_value)
    assert _snapshot(task_dir) == before

    fixed = tools.extract(store, task, {"glyph_chars": {
        region_id: {"atlas_id": atlas_id, "chars": "K7"}}})
    assert "glyph_review" not in fixed


def test_cold_cache_and_independent_validation_keep_glyph_review(tmp_path):
    store, task, config = _booklet(tmp_path, pages=2)
    expected = tools.extract(store, task, config)["glyph_review"]
    task_dir = store.task_directory(task)

    shutil.rmtree(task_dir / "regions")
    cold = tools.extract(store, task, config)
    assert all(not entry["reused"] for entry in cold["region_results"].values())
    assert cold["glyph_review"] == expected

    plan = tools.prepare_plan(store, task, config)
    plan.cache_root = tmp_path / "missing-cache"
    shutil.rmtree(task_dir / "regions")
    observations = tools.measure_regions(plan, use_cache=False)
    connected = tools.match_access(plan, tools.merge_wiring(plan, observations))
    validated = tools.validate_station(plan, connected, tools.compile_topology(connected["manifest"]))
    assert validated["result"]["glyph_review"] == expected
    assert all("glyph_review" not in entry for entry in validated["result"]["region_results"].values())
    assert not (task_dir / "regions").exists()


def test_candidate_path_and_old_trial_cache_keep_glyph_review(tmp_path):
    store, task, config = _booklet(tmp_path)
    region_id = "P1-R1"
    trial = tools.trial_regions(store, task, [region_id], config)
    trial_dir = store.task_directory(task) / "trials" / trial["trial_id"]
    record_path = trial_dir / "regions" / region_id / "extraction.json"
    record = store.read_json(record_path)
    record.pop("glyph_review", None)
    store.write_json(record_path, record)
    digests_path = trial_dir / "digests.json"
    digests = store.read_json(digests_path)
    digests[region_id] = source_info(record_path)["sha256"]
    store.write_json(digests_path, digests)

    candidate = tools.merge_regions(store, task, {region_id: trial["trial_id"]}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    validated = tools.validate_candidate(store, task, candidate)
    assert validated["glyph_review"]["regions"] == trial["glyph_review"]["regions"]
    assert "glyph_review" not in validated["region_results"][region_id]

    (trial_dir / "regions" / region_id / "prepared.json").unlink()
    with pytest.raises(ValueError, match="cached glyph evidence is missing"):
        tools.merge_regions(store, task, {region_id: trial["trial_id"]}, config)


def test_old_workspace_cache_without_glyph_review_reuses_or_recomputes(tmp_path):
    store, task, config = _booklet(tmp_path)
    region_id = "P1-R1"
    expected = tools.extract(store, task, config)["glyph_review"]
    region_dir = store.task_directory(task) / "regions" / region_id
    record_path = region_dir / "extraction.json"
    record = store.read_json(record_path)
    record.pop("glyph_review", None)
    store.write_json(record_path, record)

    reused = tools.extract(store, task, config)
    assert reused["region_results"][region_id]["reused"] is True
    assert reused["glyph_review"] == expected

    (region_dir / "prepared.json").unlink()
    recomputed = tools.extract(store, task, config)
    assert recomputed["region_results"][region_id]["reused"] is False
    assert recomputed["glyph_review"] == expected
    assert "glyph_review" in store.read_json(record_path)


def test_mismatched_calibration_candidate_does_not_block_matching_atlas(tmp_path, monkeypatch):
    store, task, config = _booklet(tmp_path)
    region_id = "P1-R1"
    atlas_id = tools.extract(store, task, config)["glyph_review"]["regions"][region_id]["atlas_id"]

    other_task = tools.discover(store, "drawing.pdf")["task_id"]
    tools.view_unit(store, other_task, "P1")
    tools.classify_units(store, other_task, {"P1": {**WIRING}})
    glyph_options = _glyph_config()["parameters"]["view"]
    no_glyphs = {**glyph_options, "label": {
        "style": "native_text", "id_pattern": r"(K[79])",
        "match_distance_pt": 12, "match_margin_pt": 2}}
    monkeypatch.setattr(region_extraction.calibration, "candidates",
                        lambda drawing, region: [no_glyphs, glyph_options])

    result = tools.extract(store, other_task, {"glyph_chars": {
        region_id: {"atlas_id": atlas_id, "chars": "K7"}}})
    assert "glyph_review" not in result
    assert tools.read_artifact(store, other_task, "manifest")["labels"][0]["label_text"] == "K7"
    calibration = store.read_json(
        store.task_directory(other_task) / "regions" / region_id / "calibration.json")
    assert "no glyph atlas" in calibration["trials"][0]["error"]
    assert calibration["selected"]["parameters"]["label"]["style"] == "outlined_text"


def test_direct_mcp_glyph_entry_and_compact_submission(tmp_path):
    _glyph_pdf(tmp_path / "drawing.pdf")

    async def exercise():
        server = stdio_server_parameters(tmp_path, "--professional")
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()

            async def call(name, **arguments):
                response = await session.call_tool(name, arguments)
                assert not response.is_error, response.content[0].text
                return json.loads(response.content[0].text)

            task = (await call("discover", source="drawing.pdf"))["task_id"]
            await call("view_unit", task_id=task, unit_id="P1")
            await call("classify_units", task_id=task, units={"P1": WIRING})
            result = await call("extract", task_id=task, config=_glyph_config())
            assert "issue_groups" in result
            review = result["glyph_review"]
            region_id = next(iter(review["regions"]))
            atlas_id = review["regions"][region_id]["atlas_id"]
            assert review["submit"].startswith("extract(extraction_config=")
            assert "direct MCP uses config" in review["note"]

            listing = await call("read_artifact", task_id=task, role="glyphs", region_id=region_id)
            assert listing["atlas_id"] == atlas_id
            assert listing["glyph_count"] == 2
            response = await session.call_tool("read_artifact", {
                "task_id": task, "role": "glyphs", "region_id": region_id, "page": 1})
            assert not response.is_error
            assert response.content[1].mime_type == "image/png"
            assert json.loads(response.content[0].text)["atlas_id"] == atlas_id

            trial = await call("trial_regions", task_id=task, region_ids=[region_id], config=_glyph_config())
            assert trial["glyph_review"]["regions"] == review["regions"]
            trial_listing = await call("trial_glyphs", task_id=task,
                                       trial_id=trial["trial_id"], region_id=region_id)
            assert trial_listing["atlas_id"] == atlas_id
            trial_response = await session.call_tool("trial_glyphs", {
                "task_id": task, "trial_id": trial["trial_id"], "region_id": region_id, "page": 1})
            assert not trial_response.is_error
            assert trial_response.content[1].mime_type == "image/png"
            assert json.loads(trial_response.content[0].text)["atlas_id"] == atlas_id

            task_dir = tmp_path / "runs" / task
            before = _snapshot(task_dir)
            bad = await session.call_tool("extract", {"task_id": task, "config": {
                "glyph_chars": {region_id: {"atlas_id": "0" * 16, "chars": "K7"}}}})
            assert bad.is_error
            assert "does not match current atlas" in bad.content[0].text
            assert _snapshot(task_dir) == before

            fixed = await call("extract", task_id=task, config={
                "glyph_chars": {region_id: {"atlas_id": atlas_id, "chars": "K7"}}})
            assert "glyph_review" not in fixed
            manifest = await call("read_artifact", task_id=task, role="manifest")
            assert manifest["labels"][0]["label_text"] == "K7"

    asyncio.run(exercise())
