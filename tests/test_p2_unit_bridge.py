import asyncio
import json

import pytest

from pv_agent.gateway import Gateway, client_for
from pv_agent.runtime import _validated_unit_scope
from pv_agent.settings import AgentSettings
from pv_topology.workflow.fact_inventory import DrawingInventory
from test_minimal_pipeline import two_page_pdf, wiring_dxf, wiring_pdf


def _settings():
    return AgentSettings(_env_file=None)


def test_inventory_ids_are_explicit_and_round_trip_aliases(tmp_path):
    wiring_pdf(tmp_path / "main.pdf")
    wiring_pdf(tmp_path / "reference.pdf")
    wiring_dxf(tmp_path / "layout.dxf")
    pdf = (tmp_path / "main.pdf").read_bytes()
    context = DrawingInventory.from_sources({
        "main": ("main.pdf", pdf, None),
        "zeta": ("layout.dxf", (tmp_path / "layout.dxf").read_bytes(), tmp_path / "layout.dxf"),
        "alpha": ("reference.pdf", pdf, None),
    })

    assert context.engine_unit_ids() == {
        "U1": "P1",
        "ref1-L1": "ref1-L1",
        "ref1-L2": "ref1-L2",
        "ref2-U1": "ref2-P1",
    }
    assert context.resolve_unit_id("ref2-P1") == "ref2-U1"
    assert context.engine_unit_id("ref1-L1") == "ref1-L1"
    error = context.unit_error("U9")
    assert "U1" in error and "/inputs/main.pdf" in error and "page 1" in error
    assert 'view_unit(unit_id="U1")' in error and "P1" not in error


def test_gateway_accepts_public_ids_and_keeps_ledger_on_engine_ids(tmp_path):
    two_page_pdf(tmp_path / "book.pdf")
    wiring_pdf(tmp_path / "other.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda *_: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {"zeta": "other.pdf"}, inventory_only=True)
            assert gateway.units == {"P1", "P2", "ref1-P1"}
            assert gateway.drawing_inventory.engine_unit_ids() == {
                "U1": "P1", "U2": "P2", "ref1-U1": "ref1-P1",
            }
            assert gateway.engine_unit_id("ref1-U1") == "ref1-P1"

            blocks = await gateway.invoke(
                "lead", "view_unit", {"unit_id": "U1"}, gateway.units
            )
            meta = json.loads(blocks[0]["text"])
            assert meta["unit_id"] == "U1"
            assert meta["source_ref"]["unit_id"] == "U1"

            batch = await gateway.invoke(
                "lead", "view_unit", {"unit_id": ["U1", "U2"]}, gateway.units
            )
            assert "error" not in batch
            assert [json.loads(b["text"])["unit_id"] for b in batch if b["type"] == "text"] == ["U1", "U2"]
            denied = await gateway.invoke(
                "reviewer", "view_unit", {"unit_id": ["U1", "U2"]}, {"U1"}
            )
            assert "outside assigned scope" in denied["error"] and "U2" in denied["error"]

            legacy = await gateway.invoke(
                "lead", "view_unit", {"unit_id": "P1"}, gateway.units
            )
            assert json.loads(legacy[0]["text"])["unit_id"] == "P1"

            recorded = json.loads(await gateway.invoke(
                "lead", "record_string_count", {
                    "count": 1, "unit_id": "U1", "source_ref": meta["source_ref"],
                    "basis": "The full page shows one visible string.",
                }, gateway.units,
            ))
            assert recorded["unit_id"] == "U1"
            assert recorded["source_ref"]["unit_id"] == "U1"
            saved = json.loads(
                (tmp_path / "runs" / gateway.task / "string_count.json").read_text()
            )
            assert saved["revisions"][0]["unit_id"] == "P1"
            assert saved["revisions"][0]["source_ref"]["unit_id"] == "P1"

            with gateway.review_session():
                await gateway.invoke(
                    "reviewer", "view_unit", {"unit_id": "U1"}, {"U1"}
                )
                observation = await gateway.record_independent_observation(
                    ["U1"], 1, "Independent full-page count."
                )
            assert observation["unit_ids"] == ["U1"]
            assert observation["views"][0]["unit_id"] == "U1"

            outside = await gateway.invoke(
                "lead", "view_unit", {"unit_id": "U2"}, {"U1"}
            )
            assert "outside assigned scope" in outside["error"]
            assert "U1" in outside["error"] and "/inputs/drawing.pdf" in outside["error"]

            unknown = await gateway.invoke(
                "lead", "view_unit", {"unit_id": "U9"}, {"U1"}
            )
            assert "Unknown" in unknown["error"] and "U1" in unknown["error"]
            assert "page 1" in unknown["error"] and 'view_unit(unit_id="U1")' in unknown["error"]

            assert _validated_unit_scope(gateway, _settings(), ["U1"]) == ["U1"]
            with pytest.raises(ValueError, match="duplicates"):
                _validated_unit_scope(gateway, _settings(), ["U1", "P1"])

    asyncio.run(exercise())


def test_gateway_externalizes_only_known_unit_fields():
    class FakeInventory:
        @staticmethod
        def resolve_unit_id(value):
            return {"P1": "U1"}.get(value, value)

    gateway = Gateway.__new__(Gateway)
    gateway._unit_aliases = {"U1": "P1", "P1": "P1"}
    gateway._drawing_inventory = FakeInventory()
    value = {
        "unit_id": "P1",
        "unit_ids": ["P1"],
        "pending": ["P1"],
        "region_id": "P1-R1",
        "hash": "P1" * 20,
        "source_ref": {"unit_id": "P1", "region_id": "P1-R1"},
    }
    result = gateway._externalize_units(value, "canonical")
    assert result["unit_id"] == "U1"
    assert result["unit_ids"] == ["U1"]
    assert result["pending"] == ["U1"]
    assert result["source_ref"]["unit_id"] == "U1"
    assert result["region_id"] == result["source_ref"]["region_id"] == "P1-R1"
    assert result["hash"] == "P1" * 20


def test_gateway_cad_layout_uses_public_layout_id(tmp_path):
    wiring_dxf(tmp_path / "book.dxf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda *_: None)
        async with gateway.client:
            await gateway.bind("book.dxf", {}, inventory_only=True)
            assert gateway.drawing_inventory.engine_unit_ids() == {"L1": "L1", "L2": "L2"}
            blocks = await gateway.invoke(
                "lead", "view_unit", {"unit_id": "L1"}, gateway.units
            )
            meta = json.loads(blocks[0]["text"])
            assert meta["unit_id"] == "L1"
            assert meta["source_ref"]["unit_id"] == "L1"

    asyncio.run(exercise())
