"""Real Gateway regressions for revision invalidation and candidate choice."""

import asyncio
import json

import pytest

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
    connections = topology["connection_observations"]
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
