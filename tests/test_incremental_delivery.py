"""End-to-end regressions for verified incremental formal delivery."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
pytest.importorskip("pydantic_settings")

pytest.importorskip("pydantic")
pytest.importorskip("pymupdf")
pytest.importorskip("ezdxf")

import pv_agent.delivery as delivery_module
from pv_agent.delivery import inspect_delivery
from pv_agent.verified_delivery import VerifiedRegionCache
from pv_topology import tools
import pv_topology.extract.region_extraction as region_extraction
import pv_topology.tools.station as station
import pv_topology.tools.validation as validation
from test_artifact_dependencies import _two_region_booklet, _two_region_config


PROVENANCE = {"tool": "extract", "model": "synthetic-test", "rules": 2}
STATION_CALLS = ("merges", "compiles", "validations")


def _source_reference(store: tools.TaskStore, task: str) -> dict:
    ledger = store.read_artifact(task, "units")
    return next(
        view["source_ref"]
        for view in ledger["views"]
        if view["unit_id"] == "P1" and view["full"] is True and view["overlay"] is False
    )


def _complete_station(root: Path):
    store, task = _two_region_booklet(root)
    config = _two_region_config()
    tools.extract(store, task, config)
    topology = tools.read_artifact(store, task, "topology")
    reference = _source_reference(store, task)
    corrections = [
        {
            "type": "electrical",
            "region_id": string["region_id"],
            "route_id": string["route_id"],
            "inverter_id": "INV-A",
            "mppt": "MPPT1",
            "terminal": f"PV{index}",
            "basis": "read the synthetic device labels",
            "source_ref": reference,
        }
        for index, string in enumerate(topology["strings"], start=1)
    ]
    result = tools.extract(store, task, {**config, "corrections": corrections})
    assert result["status"] == "completed"
    return store, task, config, corrections


def _delivery(store, task, *, use_verified_cache: bool | None = None):
    def run():
        if use_verified_cache is None:
            return inspect_delivery(store, task, 2, "selected verified station", PROVENANCE)
        return inspect_delivery(
            store,
            task,
            2,
            "selected verified station",
            PROVENANCE,
            use_verified_cache=use_verified_cache,
        )

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_topology, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect:
        review = run()
    return review, {
        "trials": trial.call_count,
        "merges": merge.call_count,
        "compiles": compile_topology.call_count,
        "validations": collect.call_count,
    }


def _assert_station_reassembled(counts: dict[str, int]) -> None:
    assert all(counts[name] >= 1 for name in STATION_CALLS), counts


def test_verified_delivery_cold_then_hot_reuses_regions_and_reassembles_station(tmp_path):
    store, task, _, _ = _complete_station(tmp_path)

    cold, cold_counts = _delivery(store, task)
    assert cold.problems == []
    assert cold.delivery is not None
    assert cold_counts["trials"] == 2
    _assert_station_reassembled(cold_counts)
    baseline = cold.delivery.model_dump()

    hot, hot_counts = _delivery(store, task)
    assert hot.problems == []
    assert hot.delivery is not None
    assert hot_counts["trials"] == 0
    _assert_station_reassembled(hot_counts)
    assert hot.delivery.model_dump() == baseline


def test_verified_delivery_recomputes_only_changed_region_and_matches_full_replay(tmp_path):
    store, task, config, corrections = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []

    changed = _two_region_config(north_min_span=14)
    tools.extract(store, task, {**changed, "corrections": corrections})

    incremental, counts = _delivery(store, task)
    assert incremental.problems == []
    assert incremental.delivery is not None
    assert counts["trials"] == 1
    _assert_station_reassembled(counts)

    full, full_counts = _delivery(store, task, use_verified_cache=False)
    assert full.problems == []
    assert full.delivery is not None
    assert full_counts["trials"] == 2
    _assert_station_reassembled(full_counts)
    assert incremental.delivery.model_dump() == full.delivery.model_dump()


def test_verified_delivery_reassembles_downstream_without_region_measurement(tmp_path):
    store, task, config, corrections = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []

    changed_corrections = [dict(item) for item in corrections]
    changed_corrections[0]["terminal"] = "PV9"
    tools.extract(store, task, {**config, "corrections": changed_corrections})

    incremental, counts = _delivery(store, task)
    assert incremental.problems == []
    assert incremental.delivery is not None
    assert counts["trials"] == 0
    _assert_station_reassembled(counts)
    connections = tools.read_artifact(store, task, "topology")["connection_observations"]
    assert "PV9" in {row["terminal"] for row in connections}

    full, full_counts = _delivery(store, task, use_verified_cache=False)
    assert full.problems == []
    assert full.delivery is not None
    assert full_counts["trials"] == 2
    assert incremental.delivery.model_dump() == full.delivery.model_dump()


def test_tampered_delivery_artifact_cannot_self_certify(tmp_path):
    store, task, _, _ = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []
    assert first.delivery is not None
    baseline = first.delivery.model_dump()

    topology_path = store.artifact_path(task, "topology")
    original = topology_path.read_text(encoding="utf-8")
    tampered = json.loads(original)
    tampered["labels"][0]["evidence"] = "changed after verification"
    topology_path.write_text(json.dumps(tampered), encoding="utf-8")

    rejected, counts = _delivery(store, task)
    assert rejected.delivery is None
    assert any(
        item.get("type") == "replay_mismatch" and item.get("artifact") == "topology"
        for item in rejected.problems
    )
    _assert_station_reassembled(counts)

    topology_path.write_text(original, encoding="utf-8")
    restored, _ = _delivery(store, task)
    assert restored.problems == []
    assert restored.delivery is not None
    assert restored.delivery.model_dump() == baseline


def test_failed_verification_does_not_seed_verified_region_cache(tmp_path, monkeypatch):
    store, task, _, _ = _complete_station(tmp_path)
    monkeypatch.setattr(delivery_module, "_VERIFIED_REGIONS", VerifiedRegionCache())
    topology_path = store.artifact_path(task, "topology")
    original = topology_path.read_text(encoding="utf-8")
    tampered = json.loads(original)
    tampered["labels"][0]["evidence"] = "changed before verification"
    topology_path.write_text(json.dumps(tampered), encoding="utf-8")

    rejected, counts = _delivery(store, task)
    assert rejected.delivery is None
    assert counts["trials"] == 2
    assert any(item.get("type") == "replay_mismatch" and item.get("artifact") == "topology"
               for item in rejected.problems)

    topology_path.write_text(original, encoding="utf-8")
    verified, verify_counts = _delivery(store, task)
    assert verified.problems == []
    assert verified.delivery is not None
    assert verify_counts["trials"] == 2
    hot, hot_counts = _delivery(store, task)
    assert hot.problems == []
    assert hot.delivery is not None
    assert hot_counts["trials"] == 0
    assert hot.delivery.model_dump() == verified.delivery.model_dump()


def test_verified_delivery_cold_after_restart_or_rule_version_change(tmp_path, monkeypatch):
    store, task, _, _ = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []
    assert first.delivery is not None
    baseline = first.delivery.model_dump()

    hot, hot_counts = _delivery(store, task)
    assert hot.problems == []
    assert hot_counts["trials"] == 0

    monkeypatch.setattr(delivery_module, "_VERIFIED_REGIONS", VerifiedRegionCache())
    restarted, restart_counts = _delivery(store, task)
    assert restarted.problems == []
    assert restarted.delivery is not None
    assert restart_counts["trials"] == 2
    _assert_station_reassembled(restart_counts)
    assert restarted.delivery.model_dump() == baseline

    monkeypatch.setattr(
        delivery_module,
        "DELIVERY_RULES_VERSION",
        delivery_module.DELIVERY_RULES_VERSION + 1,
    )
    changed_rules, changed_counts = _delivery(store, task)
    assert changed_rules.problems == []
    assert changed_rules.delivery is not None
    assert changed_counts["trials"] == 2
    _assert_station_reassembled(changed_counts)
    assert changed_rules.delivery.model_dump() == baseline


def test_tampered_workspace_region_file_is_not_used_for_verification(tmp_path, monkeypatch):
    store, task, _, _ = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []
    assert first.delivery is not None
    baseline = first.delivery.model_dump()

    region_path = store.task_directory(task) / "regions" / "north" / "extraction.json"
    assert region_path.is_file()
    record = json.loads(region_path.read_text(encoding="utf-8"))
    record["manifest"]["labels"][0]["label_text"] = "Q9-99(9)"
    record["content_digest"] = region_extraction._cache_content_digest(record)
    region_path.write_text(json.dumps(record), encoding="utf-8")

    review, counts = _delivery(store, task)
    assert review.problems == []
    assert review.delivery is not None
    assert review.delivery.model_dump() == baseline
    assert counts["trials"] <= 1
    _assert_station_reassembled(counts)

    monkeypatch.setattr(delivery_module, "_VERIFIED_REGIONS", VerifiedRegionCache())
    cold, cold_counts = _delivery(store, task)
    assert cold.problems == []
    assert cold.delivery is not None
    assert cold.delivery.model_dump() == baseline
    assert cold_counts["trials"] == 2
    _assert_station_reassembled(cold_counts)
    assert "Q9-99(9)" not in json.dumps(cold.delivery.snapshot.topology)


def test_explicit_full_delivery_bypasses_verified_cache(tmp_path):
    store, task, _, _ = _complete_station(tmp_path)
    first, _ = _delivery(store, task)
    assert first.problems == []
    assert first.delivery is not None
    baseline = first.delivery.model_dump()

    full, counts = _delivery(store, task, use_verified_cache=False)
    assert full.problems == []
    assert full.delivery is not None
    assert counts["trials"] == 2
    _assert_station_reassembled(counts)
    assert full.delivery.model_dump() == baseline


def test_clear_verified_regions_resets_process_cache(monkeypatch):
    class Cache:
        cleared = False

        def clear(self):
            self.cleared = True

    cache = Cache()
    monkeypatch.setattr(delivery_module, "_VERIFIED_REGIONS", cache)
    delivery_module.clear_verified_regions()
    assert cache.cleared is True
