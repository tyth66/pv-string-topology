"""Station startup must not depend on a successful engineering engine run."""
import json

import pytest

pytest.importorskip("opensandbox")

import pi_script
from pv_topology.contracts.station_job import build_station_job
from test_agent_automatic_delivery import booklet, run
from test_agent_runtime import RecordingModel


def test_fresh_inventory_does_not_run_engine(tmp_path, monkeypatch):
    booklet(tmp_path / "book.pdf")
    def unexpected(*args, **kwargs):
        pytest.fail("Engine ran without a Pi request")
    monkeypatch.setattr("pv_topology.tools.booklet.pdf_candidates", unexpected)
    monkeypatch.setattr("pv_topology.interfaces.local.trial_plan", unexpected)
    model = RecordingModel(responses=["inspect later"])
    assert not run(tmp_path, model=model).delivery
    prompt = model.calls[0]["messages"][0].content
    assert "U1" in prompt and "U2" in prompt
    assert not any(k in prompt for k in ('"automatic":', '"investigation":', '"signals":', '"priority":'))
    assert not (tmp_path / "selection.json").exists()
    assert not list((tmp_path / "runs").glob("*/units.json"))


def test_pi_explicitly_runs_engine_on_registered_station(tmp_path):
    booklet(tmp_path / "book.pdf")
    model = RecordingModel(responses=[pi_script.run_engine(), "done", "stop"])
    assert not run(tmp_path, model=model).delivery
    response = json.loads(model.calls[1]["messages"][2].content)
    assert response["strings"] == response["membership_supported"] == 2
    assert (tmp_path / "selection.json").exists()
    assert len(list((tmp_path / "runs").iterdir())) == 1


def test_all_booklets_share_one_input_scope():
    from pv_service.worker import _booklet_sources

    job = build_station_job("plant", "demo", None, [
        dict(booklet_id="east", source="east.pdf", references=["east.dxf"]),
        dict(booklet_id="west", source="west.pdf", references=["west.dxf"])])
    assert _booklet_sources(dict.fromkeys(["west.pdf", "east.pdf", "east.dxf", "west.dxf"]),
                            station_job=job, expected_job_id="plant") == (
        "east.pdf", {"ref1": "east.dxf", "ref2": "west.pdf", "ref3": "west.dxf"})


def test_access_booklet_first_does_not_hide_wiring_or_allow_missing_review(tmp_path):
    import asyncio
    from hashlib import sha256
    import pymupdf
    from pv_agent.gateway import Gateway, client_for
    from pv_topology.contracts.bundle import read_bundle
    from pv_topology.workspace.store import bind_station
    from test_agent_gateway import _settings
    from test_fact_delivery import access_pdf, submit

    doc = access_pdf(tmp_path / "pair.pdf")
    files = {}
    with pymupdf.open(tmp_path / "pair.pdf") as pdf:
        for index, name in enumerate(("wiring.pdf", "table.pdf")):
            with pymupdf.open() as part:
                part.insert_pdf(pdf, from_page=index, to_page=index)
                data = part.tobytes()
            (tmp_path / name).write_bytes(data)
            files[name] = dict(object_key=name, size=len(data), sha256=sha256(data).hexdigest(),
                               content_type="application/pdf")
    job = build_station_job("plant", "test", None, [
        dict(booklet_id=name, source=f"{name}.pdf", references=[]) for name in ("table", "wiring")
    ])
    inputs = dict(station_job=job, files=files, project="test", expected=None, created_at="2026-01-01T00:00:00Z")
    bind_station(tmp_path, "plant", inputs)

    def prepare(manifest):
        doc["inventory_id"] = manifest["inventory_id"]
        for row in doc["survey"] + doc["evidence"]:
            row["unit_id"] = {"U1": "ref1-U1", "U2": "U1"}[row["unit_id"]]

    gateway = submit(tmp_path, tmp_path / "table.pdf", doc, {"ref1": "wiring.pdf"}, prepare)
    snapshot = read_bundle(gateway.delivery.bundle("plant", inputs))
    assert {s["booklet_id"] for s in snapshot.evidence["sources"]} == {"table", "wiring"}
    link, = snapshot.topology["relations"]["string_connections"]
    assert link["connection_order"]["value"] == 1
    assert snapshot.report["coverage"]["total_units"] == 2

    async def rebind():
        async with client_for(tmp_path) as client:
            gw = Gateway(tmp_path, client, _settings(), None, lambda *_: None)
            with pytest.raises(ValueError, match="references"):
                await gw.bind("table.pdf", {"ref1": "pair.pdf"}, inventory_only=True)
    asyncio.run(rebind())
