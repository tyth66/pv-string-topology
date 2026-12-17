"""Real Gateway regressions for revision invalidation and candidate choice."""

import asyncio
import json

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pytest.importorskip("mcp")
pytest.importorskip("pymupdf")

from pv_agent.gateway import Gateway, client_for
from pv_agent.settings import AgentSettings
from pv_topology import tools
from pv_topology.tools import candidate_versions as versions
from pv_topology.workspace.io import read_json
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "visible string path"}


def _settings():
    return AgentSettings(_env_file=None, otel_enabled=False)


async def _call(gateway, name, args):
    reply = await gateway.invoke("lead", name, args, gateway.units)
    assert not (isinstance(reply, dict) and "error" in reply), reply
    return json.loads(reply) if isinstance(reply, str) else reply


def _view_source_ref(reply):
    assert [block["type"] for block in reply] == ["text", "image_url"]
    return json.loads(reply[0]["text"])["source_ref"]


async def _booklet(gateway):
    await gateway.bind("book.pdf", {})
    view = await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
    source_ref = _view_source_ref(view)
    await _call(gateway, "classify_units", {"units": {"P1": WIRING}})
    config = wiring_config()
    result = await _call(gateway, "extract", {"config": config})
    assert result["status"] == "needs_correction"
    topology = await _call(gateway, "read_artifact", {"role": "topology"})
    return config, source_ref, topology["strings"][0]


def _connection(topology):
    connections = topology["electrical_topology"]["string_connections"]
    assert len(connections) == 1, connections
    return connections[0]


def _electrical_revision(revision_id, string, source_ref, mppt, terminal, *,
                         action="propose", replaces=None, depends_on=None):
    region_id, route_id = string["region_id"], string["route_id"]
    revision = {
        "revision_id": revision_id,
        "action": action,
        "target": {"kind": "electrical", "region_id": region_id, "route_id": route_id},
        "change": {
            "type": "electrical",
            "region_id": region_id,
            "route_id": route_id,
            "inverter_id": "INV-A",
            "mppt": mppt,
            "terminal": terminal,
            "basis": "visible original device labels",
            "source_ref": source_ref,
        },
        "basis": "visible original device labels",
        "source_ref": source_ref,
    }
    if replaces is not None:
        revision["replaces"] = replaces
    if depends_on is not None:
        revision["depends_on"] = depends_on
    return revision


def _route_revision(revision_id, string, source_ref):
    region_id, route_id = string["region_id"], string["route_id"]
    return {
        "revision_id": revision_id,
        "action": "propose",
        "target": {"kind": "route", "region_id": region_id, "route_id": route_id},
        "change": {
            "type": "route",
            "region_id": region_id,
            "route_id": route_id,
            "ordered_module_ids": list(string["ordered_module_ids"]),
            "status": "traced",
            "direction_basis": "verified_polarity",
            "basis": "visible polarity marks on the original drawing",
            "source_ref": source_ref,
        },
        "basis": "visible polarity marks on the original drawing",
        "source_ref": source_ref,
    }


def test_gateway_electrical_overturn_invalidates_old_and_blocks_delivery(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            config, source_ref, string = await _booklet(gateway)
            first_revision = _electrical_revision(
                "rev-electrical-1", string, source_ref, "MPPT1", "PV1")
            first = await _call(gateway, "extract", {
                "config": {**config, "revisions": [first_revision]},
            })
            assert first["status"] == "completed"
            assert not first.get("invalidations")

            task_dir = tmp_path / "runs" / gateway.task
            history = read_json(task_dir / "settings.json")["revision_history"]
            assert any(item["revision_id"] == "rev-electrical-1" and item["status"] == "active"
                       for item in history)
            plan = tools.prepare_plan(gateway.store, gateway.task)
            assert plan.invalidations == []
            assert any(item["revision_id"] == "rev-electrical-1" for item in plan.revisions)
            assert all(isinstance(change, dict) and "type" in change for change in plan.changes)
            topology = await _call(gateway, "read_artifact", {"role": "topology"})
            assert _connection(topology)["mppt"] == "MPPT1"

            overturn = _electrical_revision(
                "rev-electrical-2", string, source_ref, "MPPT2", "PV2")
            planned = tools.prepare_plan(gateway.store, gateway.task, {"revisions": [overturn]})
            assert planned.invalidations, "overriding an active revision must report invalidations"
            assert any(item.get("revision_id") == "rev-electrical-1"
                       for item in planned.invalidations)

            result = await _call(gateway, "extract", {
                "config": {**config, "revisions": [overturn]},
            })
            assert result["status"] == "completed"
            assert any(item.get("revision_id") == "rev-electrical-1"
                       for item in result.get("invalidations", []))

            history = read_json(task_dir / "settings.json")["revision_history"]
            statuses = {item["revision_id"]: item["status"] for item in history}
            assert statuses["rev-electrical-1"] == "invalidated"
            assert statuses["rev-electrical-2"] == "active"
            plan = tools.prepare_plan(gateway.store, gateway.task)
            assert plan.invalidations
            assert not any(change.get("mppt") == "MPPT1" for change in plan.changes)
            topology = await _call(gateway, "read_artifact", {"role": "topology"})
            assert _connection(topology)["mppt"] == "MPPT2"

            delivery = await gateway.request_delivery("overturned electrical judgment")
            assert "accepted" not in delivery, delivery
            assert any(item.get("type") == "revision_invalidations"
                       for item in delivery.get("problems", []))
            assert not (tmp_path / "accepted.json").exists()

    asyncio.run(exercise())


def test_gateway_dependency_change_requires_explicit_supersede_before_delivery(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            config, source_ref, string = await _booklet(gateway)
            route_dependency = {
                "kind": "route",
                "region_id": string["region_id"],
                "route_id": string["route_id"],
            }
            first_revision = _electrical_revision(
                "rev-electrical-1", string, source_ref, "MPPT1", "PV1",
                depends_on=[route_dependency],
            )
            first = await _call(gateway, "extract", {
                "config": {**config, "revisions": [first_revision]},
            })
            assert first["status"] == "completed"
            assert not first.get("invalidations")

            route_revision = _route_revision("rev-route-1", string, source_ref)
            changed = await _call(gateway, "extract", {
                "config": {**config, "revisions": [route_revision]},
            })
            assert changed["status"] == "needs_correction"
            assert any(item.get("revision_id") == "rev-electrical-1"
                       and item.get("reason") == "dependency_changed"
                       for item in changed.get("invalidations", []))

            task_dir = tmp_path / "runs" / gateway.task
            history = read_json(task_dir / "settings.json")["revision_history"]
            statuses = {item["revision_id"]: item["status"] for item in history}
            assert statuses["rev-electrical-1"] == "invalidated"
            assert statuses["rev-route-1"] == "active"
            plan = tools.prepare_plan(gateway.store, gateway.task)
            assert plan.invalidations
            assert not any(change.get("type") == "electrical" and change.get("mppt") == "MPPT1"
                           for change in plan.changes)

            blocked = await gateway.request_delivery("dependency changed")
            assert "accepted" not in blocked, blocked
            assert any(item.get("type") == "revision_invalidations"
                       for item in blocked.get("problems", []))

            replacement = _electrical_revision(
                "rev-electrical-2", string, source_ref, "MPPT2", "PV2",
                action="supersede", replaces="rev-electrical-1",
                depends_on=[route_dependency],
            )
            recovered = await _call(gateway, "extract", {
                "config": {**config, "revisions": [replacement]},
            })
            assert recovered["status"] == "completed"
            assert not recovered.get("invalidations")
            history = read_json(task_dir / "settings.json")["revision_history"]
            by_id = {item["revision_id"]: item for item in history}
            assert by_id["rev-electrical-1"]["status"] == "superseded"
            assert by_id["rev-electrical-1"]["superseded_by"] == "rev-electrical-2"
            assert by_id["rev-electrical-2"]["status"] == "active"
            assert by_id["rev-route-1"]["status"] == "active"

            plan = tools.prepare_plan(gateway.store, gateway.task)
            assert plan.invalidations == []
            assert any(change.get("type") == "electrical" and change.get("mppt") == "MPPT2"
                       for change in plan.changes)
            topology = await _call(gateway, "read_artifact", {"role": "topology"})
            assert _connection(topology)["mppt"] == "MPPT2"

            delivery = await gateway.request_delivery("explicit supersede after reanalysis")
            assert "accepted" in delivery, delivery

    asyncio.run(exercise())


def test_gateway_candidate_selection_uses_viewed_original_and_commits(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            config, source_ref, string = await _booklet(gateway)
            trial = await _call(gateway, "trial_regions", {
                "region_ids": [string["region_id"]], "config": config,
            })
            candidates = {}
            for name, mppt, terminal in (("a", "MPPT1", "PV1"), ("b", "MPPT2", "PV2")):
                candidate_config = {
                    **config,
                    "revisions": [_electrical_revision(
                        f"rev-{name}", string, source_ref, mppt, terminal)],
                }
                merged = await _call(gateway, "merge_regions", {
                    "selections": {string["region_id"]: trial["trial_id"]},
                    "config": candidate_config,
                })
                candidate_id = merged["candidate_id"]
                for operation in ("match_access", "compile_topology", "validate_topology"):
                    reply = await _call(gateway, operation, {"candidate_id": candidate_id})
                assert reply["status"] == "completed"
                candidates[name] = candidate_id

            a, b = candidates["a"], candidates["b"]
            listed = await _call(gateway, "list_candidates", {})
            assert {a, b} <= set(listed["valid_candidate_ids"])
            diff = await _call(gateway, "diff_candidates", {
                "candidate_a": a, "candidate_b": b,
            })
            assert diff["changed"] is True
            assert diff["invalidations"] == {"a": [], "b": []}
            assert diff["inputs"]["snapshot_changed"] is True
            assert any("mppt" in item["fields"] for item in diff["connections"]["changed"])

            forged = await gateway.invoke("lead", "select_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [{**source_ref, "bbox": [0, 0, 1, 1]}],
            }, gateway.units)
            assert isinstance(forged, dict) and "error" in forged, forged

            selection = await _call(gateway, "select_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [source_ref],
            })
            assert selection["candidate_id"] == a
            assert versions.require_candidate_selection(gateway.store, gateway.task, a)[
                "selection_digest"] == selection["selection_digest"]
            with pytest.raises(ValueError, match="does not match"):
                versions.require_candidate_selection(gateway.store, gateway.task, b)

            committed = await _call(gateway, "commit_candidate", {
                "candidate_id": a,
                "rationale": "A matches the visible MPPT label",
                "evidence_refs": [source_ref],
            })
            assert committed["status"] == "completed"
            published = versions.require_candidate_selection(
                gateway.store, gateway.task, a, require_published=True)
            assert published["candidate_id"] == a
            delivery = await gateway.request_delivery("selected candidate A from original image evidence")
            assert "accepted" in delivery, delivery

    asyncio.run(exercise())


def test_artifact_proposal_returns_original_and_rechecks_rebuilt_value(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            config, ref, string = await _booklet(gateway)
            target = {"kind": "artifact", "role": "topology",
                      "path": ["electrical_topology", "string_connections",
                               {"string_uid": string["string_uid"]}, "mppt"]}
            proposal = {"revision_id": "draft", "action": "propose", "target": target,
                        "change": {"value": "MPPT9"}, "basis": "check original", "source_ref": ref}
            tool = gateway._tool("lead", "extract", gateway.units)
            reply = await tool.ainvoke({"extraction_config": {**config, "revisions": [proposal]}})
            assert isinstance(reply, list), reply
            invalid = json.loads(reply[0]["text"])["invalidations"][0]
            assert invalid["reason"] == "target_changed"
            assert invalid["source_ref"] == ref
            viewed = _view_source_ref(reply[1:])
            topology = await _call(gateway, "read_artifact", {"role": "topology"})
            assert _connection(topology)["mppt"] != "MPPT9"
            from pv_agent.runtime import _request_delivery_tool

            blocked = await _request_delivery_tool(gateway).ainvoke({"decision": "stale"})
            assert json.loads(blocked[0]["text"])["problems"][0]["type"] == "revision_invalidations"
            assert _view_source_ref(blocked[1:]) == viewed
            correction = _electrical_revision("resolved", string, viewed, "MPPT2", "PV2")
            revised = {**proposal, "action": "supersede", "replaces": "draft", "revision_id": "reviewed",
                       "change": {"value": "MPPT2"}, "source_ref": viewed}
            result = await _call(gateway, "extract", {
                "config": {**config, "corrections": [correction["change"]], "revisions": [revised]}})
            assert not result.get("invalidations"), result
            delivery = await gateway.request_delivery("original reviewed")
            assert "accepted" in delivery, delivery

    asyncio.run(exercise())


def test_parameter_change_invalidates_dependent_judgment_in_same_extract(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), 1, lambda *args: None)
        async with gateway.client:
            config, ref, string = await _booklet(gateway)
            parameter = {"kind": "artifact", "role": "settings",
                         "path": ["parameters", "view", "label", "match_distance_pt"]}
            revision = _electrical_revision("device", string, ref, "MPPT1", "PV1", depends_on=[parameter])
            first = await _call(gateway, "extract", {"config": {"revisions": [revision]}})
            assert not first.get("invalidations"), first
            config["parameters"]["view"]["label"]["match_distance_pt"] = 14
            proposal = {"revision_id": "distance", "action": "propose", "target": parameter,
                        "change": {"value": 14}, "basis": "label distance", "source_ref": ref}
            result = await _call(gateway, "extract", {"config": {**config, "revisions": [proposal]}})
            assert [(item["revision_id"], item["reason"]) for item in result["invalidations"]] == [
                ("device", "dependency_changed")]
            assert not tools.prepare_plan(gateway.store, gateway.task).changes
            topology = await _call(gateway, "read_artifact", {"role": "topology"})
            assert _connection(topology)["mppt"] != "MPPT1"

    asyncio.run(exercise())
