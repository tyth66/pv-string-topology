"""Task-local region cache reuse, dependency invalidation and full-recompute bypass."""

from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

import pymupdf

from pv_topology import tools
import pv_topology.extract.region_extraction as region_extraction
from pv_topology.tools.regions import run_regions, task_cache_roots


def _two_region_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=180)
        for offset, string_id in ((0, "Q1-01"), (90, "Q1-02")):
            for left in (32, 60):
                page.draw_rect((left, 40 + offset, left + 20, 50 + offset),
                               color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45 + offset), (84, 45 + offset), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41 + offset), f"{string_id}(2)", fontsize=8)
        document.save(path)


def _config(north_distance=12, south_distance=12, **extra):
    def options(distance):
        return {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                      "match_distance_pt": distance, "match_margin_pt": 2},
        }

    config = {"mode": "pdf", "parameters": {
        "north_p": options(north_distance), "south_p": options(south_distance)}}
    config.update(extra)
    return config


def _classify(store, task):
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract", "roles": ["wiring"], "reason": "two arrays", "regions": [
            {"region_id": "north", "role": "wiring", "bounds": [0, 0, 140, 90],
             "parameters": "north_p"},
            {"region_id": "south", "role": "wiring", "bounds": [0, 90, 140, 180],
             "parameters": "south_p"},
        ],
    }})


def _booklet(root: Path):
    _two_region_pdf(root / "book.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "book.pdf")["task_id"]
    _classify(store, task)
    return store, task


def _reused(result):
    return {region_id: entry["reused"] for region_id, entry in result["region_results"].items()}


def _artifacts(store, task):
    return {role: store.read_artifact(task, role) for role in ("manifest", "topology", "issues", "labels")}


def _trial_region_json(store, task, trial_id, region_id):
    path = store.task_directory(task) / "trials" / trial_id / "regions" / region_id / "extraction.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_extract_reuses_regions_and_invalidates_dependencies(tmp_path):
    store, task = _booklet(tmp_path)
    config = _config()
    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        first = tools.extract(store, task, config)
        assert trial.call_count == 2
        assert _reused(first) == {"north": False, "south": False}

        unchanged = tools.extract(store, task, config)
        assert trial.call_count == 2
        assert _reused(unchanged) == {"north": True, "south": True}

        local = tools.extract(store, task, _config(north_distance=13))
        assert trial.call_count == 3
        assert _reused(local) == {"north": False, "south": True}
        local_artifacts = _artifacts(store, task)

        full = tools.extract(store, task, _config(north_distance=13), use_cache=False)
        assert trial.call_count == 5
        assert _reused(full) == {"north": False, "south": False}
        assert _artifacts(store, task) == local_artifacts

        global_config = _config(north_distance=13, glyph_map={"renamed": "kept"})
        global_change = tools.extract(store, task, global_config)
        assert trial.call_count == 7
        assert _reused(global_change) == {"north": False, "south": False}
        assert _artifacts(store, task) == local_artifacts

        cache_file = store.task_directory(task) / "regions" / "north" / "extraction.json"
        cache_file.write_text("{broken", encoding="utf-8")
        recovered = tools.extract(store, task, global_config)
        assert trial.call_count == 8
        assert _reused(recovered) == {"north": False, "south": True}
        assert _artifacts(store, task) == local_artifacts

    plan = tools.prepare_plan(store, task, global_config)
    changed_task = deepcopy(plan.task)
    changed_task["sources"]["main"]["sha256"] = "0" * 64
    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        _, _, results, problems, _ = run_regions(
            tmp_path / "changed-source", changed_task, plan.ledger, plan.regions, plan.config,
            cache_roots=task_cache_roots(store.task_directory(task)),
        )
    assert trial.call_count == 0
    assert "source_changed" in {problem["type"] for problem in problems}
    assert all(entry["status"] == "failed" and not entry["reused"] for entry in results.values())


def test_trial_regions_reuses_task_cache_and_isolates_other_tasks(tmp_path):
    store, task = _booklet(tmp_path)
    config = _config()
    tools.extract(store, task, config)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        reused = tools.trial_regions(store, task, ["north", "south"], config)
        assert trial.call_count == 0
        assert _reused(reused) == {"north": True, "south": True}

        local = tools.trial_regions(store, task, ["north", "south"], _config(north_distance=13))
        assert trial.call_count == 1
        assert _reused(local) == {"north": False, "south": True}

        fresh = tools.trial_regions(store, task, ["north", "south"], config, use_cache=False)
        assert trial.call_count == 3
        assert _reused(fresh) == {"north": False, "south": False}
        for region_id in ("north", "south"):
            assert _trial_region_json(store, task, reused["trial_id"], region_id) == \
                _trial_region_json(store, task, fresh["trial_id"], region_id)

        other = tools.discover(store, "book.pdf")["task_id"]
        _classify(store, other)
        other_result = tools.extract(store, other, config)
        assert trial.call_count == 5
        assert _reused(other_result) == {"north": False, "south": False}


def test_measure_regions_use_cache_false_recomputes_all_regions(tmp_path):
    store, task = _booklet(tmp_path)
    config = _config()
    tools.extract(store, task, config)
    plan = tools.prepare_plan(store, task, config)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial:
        reused = tools.measure_regions(plan, use_cache=True)
        assert trial.call_count == 0
        assert all(entry["reused"] for entry in reused.results.values())

        fresh = tools.measure_regions(plan, use_cache=False)
        assert trial.call_count == 2
        assert all(not entry["reused"] for entry in fresh.results.values())
        assert fresh.manifests == reused.manifests
        assert fresh.tables == reused.tables
        assert {key: {field: value for field, value in entry.items() if field != "reused"}
                for key, entry in fresh.results.items()} == {
            key: {field: value for field, value in entry.items() if field != "reused"}
            for key, entry in reused.results.items()
        }
