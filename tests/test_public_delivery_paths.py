"""Public delivery paths stay bound to task inputs without changing evidence text."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")

from pv_agent.delivery import public_delivery_data


def _file_fields(value):
    fields = []
    if isinstance(value, dict):
        if isinstance(value.get("file"), str):
            fields.append((value["file"], value.get("source_id")))
        for item in value.values():
            fields.extend(_file_fields(item))
    elif isinstance(value, list):
        for item in value:
            fields.extend(_file_fields(item))
    return fields


def _combined_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        wiring = document.new_page(width=140, height=90)
        for x in (32, 60):
            wiring.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        wiring.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        wiring.insert_text((24, 41), "Q1-11(2)", fontsize=8)

        page = document.new_page(width=220, height=200)
        for text, x, y in [
            ("逆变器接入表格", 5, 10), ("Q1", 12, 20), ("MPPT编号", 5, 35),
            ("MPPT端子编号", 5, 47), ("组串编号", 5, 58), ("组串块数", 5, 69),
            ("MPPT7", 55, 35), ("2", 55, 47), ("11", 55, 58), ("2", 55, 69),
        ]:
            page.insert_text((x, y), text, fontsize=6, fontname="china-s")
        cell = next(word for word in page.get_text("words") if word[4] == "MPPT7")
        centre = (cell[1] + cell[3]) / 2
        for x in (cell[0] - 3, cell[2] + 3):
            page.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2),
                           fill=(0, 0, 0), color=None)
        document.save(path)


def test_public_delivery_data_binds_known_locations_and_preserves_business_text(tmp_path: Path) -> None:
    root = tmp_path / "job"
    task_id = "a" * 32
    source = root / "main.dwg"
    drawing = root / "runs" / task_id / "converted.dxf"
    reference = root / "ref1.pdf"
    shared_sha = "c" * 64
    task = {
        "task_id": task_id,
        "source": str(source),
        "drawing": str(drawing),
        "sources": {
            "main": {"source": str(source), "drawing": str(drawing), "sha256": shared_sha},
            "ref1": {"source": str(reference), "drawing": str(reference), "sha256": shared_sha},
        },
        "references": {"ref1": str(reference)},
    }
    main_ref = {"source_id": "main", "file": str(drawing), "page": 1}
    ref_ref = {"source_id": "ref1", "file": str(reference), "page": 1}
    business = f"keep literal {root}/main.dwg reason unchanged"
    data = {
        "result": {"source": str(source), "note": business},
        "topology": {
            "source": {
                "file": str(drawing),
                "drawing": str(drawing),
                "regions": [{"source_id": "main", "file": str(drawing)}],
                "inverter_groups": [{"source_ref": main_ref}],
                "mppt_inventory": [{"source_ref": ref_ref}],
            },
            "strings": [{"source_ref": main_ref, "source_refs": [ref_ref], "label_text": business}],
            "connection_observations": [{"source_refs": [main_ref, ref_ref]}],
            "access_row_corrections": [{"source_ref": main_ref}],
            "unresolved": [{
                "source_ref": ref_ref,
                "source_refs": [main_ref],
                "candidate_cells_outside_configured_bounds": [
                    {"source_ref": {"source_id": "ref1", "file": str(reference)}}
                ],
            }],
        },
        "issues": {"issues": [{"source_ref": ref_ref, "source_refs": [main_ref],
                                "description": business}]},
        "manifest": {
            "source": {"file": str(drawing), "regions": [{"file": str(reference)}]},
            "access_rows": [{
                "source_ref": main_ref, "label_source_ref": main_ref,
                "mppt_source_ref": ref_ref, "terminal_source_ref": ref_ref,
                "count_source_ref": main_ref, "block_source_ref": ref_ref,
                "row_source_ref": main_ref,
            }],
            "labels": [{
                "source_ref": main_ref,
                "source_refs": [ref_ref],
                "count_claims": [{"source_ref": main_ref}],
                "electrical_assignment": {"claims": [{
                    "source_ref": main_ref, "mppt_source_ref": ref_ref,
                    "terminal_source_ref": main_ref, "block_source_ref": ref_ref,
                }]},
            }],
            "unresolved": [{"source_ref": ref_ref, "source_refs": [main_ref]}],
        },
        "labels": [{"source_ref": main_ref, "source_refs": [ref_ref],
                    "label_text": business, "evidence": business}],
        "corrections": {"corrections": [{"source_ref": main_ref,
                                          "checked_refs": [ref_ref], "basis": business}]},
        "settings": {"calibration": {"access_tables": [{"source_ref": main_ref}]}},
        "scope": {"views": [{"source_ref": ref_ref}]},
        "claims": [{"source": "manual_label"}],
        "unrelated": {business: {"file": str(drawing), "value": business}},
    }
    original = deepcopy(data)

    public = public_delivery_data(data, task=task, root=root)

    assert data == original
    assert public["result"]["source"] == "main.dwg"
    assert public["result"]["note"] == business
    assert public["topology"]["source"]["file"] == "main.dwg"
    assert public["topology"]["source"]["drawing"] == "main.dwg"
    assert public["topology"]["source"]["regions"][0]["file"] == "main.dwg"
    assert public["topology"]["source"]["inverter_groups"][0]["source_ref"]["file"] == "main.dwg"
    assert public["topology"]["source"]["mppt_inventory"][0]["source_ref"]["file"] == "ref1.pdf"
    assert public["topology"]["strings"][0]["source_refs"][0]["file"] == "ref1.pdf"
    assert public["topology"]["strings"][0]["label_text"] == business
    assert public["topology"]["connection_observations"][0]["source_refs"][0]["file"] == "main.dwg"
    assert public["topology"]["access_row_corrections"][0]["source_ref"]["file"] == "main.dwg"
    candidate = public["topology"]["unresolved"][0]["candidate_cells_outside_configured_bounds"][0]
    assert candidate["source_ref"]["file"] == "ref1.pdf"
    assert public["topology"]["strings"][0]["source_ref"]["source_id"] == "main"
    assert public["topology"]["strings"][0]["source_refs"][0]["source_id"] == "ref1"
    assert public["issues"]["issues"][0]["source_ref"]["file"] == "ref1.pdf"
    assert public["issues"]["issues"][0]["description"] == business
    assert public["manifest"]["source"]["file"] == "main.dwg"
    assert public["manifest"]["source"]["regions"][0]["file"] == "ref1.pdf"
    row = public["manifest"]["access_rows"][0]
    assert row["source_ref"]["file"] == "main.dwg"
    assert row["mppt_source_ref"]["file"] == "ref1.pdf"
    assert row["block_source_ref"]["file"] == "ref1.pdf"
    assert row["row_source_ref"]["file"] == "main.dwg"
    label = public["manifest"]["labels"][0]
    assert label["source_ref"]["file"] == "main.dwg"
    assert label["electrical_assignment"]["claims"][0]["mppt_source_ref"]["file"] == "ref1.pdf"
    assert public["labels"][0]["evidence"] == business
    assert public["corrections"]["corrections"][0]["checked_refs"][0]["file"] == "ref1.pdf"
    assert public["corrections"]["corrections"][0]["basis"] == business
    assert public["settings"]["calibration"]["access_tables"][0]["source_ref"]["file"] == "main.dwg"
    assert public["scope"]["views"][0]["source_ref"]["file"] == "ref1.pdf"
    assert public["claims"] == [{"source": "manual_label"}]
    assert public["unrelated"] == data["unrelated"]
    assert public_delivery_data(public, task=task, root=root) == public

    relative = {"result": {"source": "main.pdf"}, "topology": {"source": {"file": "main.pdf"}}}
    assert public_delivery_data(relative) == relative
    with pytest.raises(ValueError, match="Unbound absolute path"):
        public_delivery_data(
            {"manifest": {"source": {"file": str(root / "unknown.pdf")}}},
            task=task,
            root=root,
        )
