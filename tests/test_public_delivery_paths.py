"""Public delivery paths stay bound to task inputs without changing evidence text."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil

import pytest

pytest.importorskip("pymongo")
pytest.importorskip("minio")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")

from pv_agent.delivery import inspect_delivery, public_delivery_data
from pv_topology import tools
from pv_topology.extract.region_extraction import fingerprint
from test_minimal_pipeline import access_config, wiring_config
from test_preview_storage import _memory_storage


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
            "electrical_topology": {"string_connections": [{"source_refs": [main_ref, ref_ref]}]},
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
    assert public["topology"]["electrical_topology"]["string_connections"][0]["source_refs"][0]["file"] == "main.dwg"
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


def test_real_preview_publish_restore_and_retry_keep_workspace_private(tmp_path: Path) -> None:
    job_id = "job-public-paths"
    root = tmp_path / job_id
    root.mkdir()
    _combined_pdf(root / "main.pdf")
    shutil.copyfile(root / "main.pdf", root / "ref1.pdf")
    inputs = {name: (root / name).read_bytes() for name in ("main.pdf", "ref1.pdf")}
    storage = _memory_storage()
    hashes = storage.put_inputs(job_id, inputs)
    assert hashes["main.pdf"] == hashes["ref1.pdf"]

    store = tools.TaskStore(root)
    task_id = tools.discover(store, "main.pdf", {"ref1": "ref1.pdf"})["task_id"]
    for unit_id in ("P1", "P2", "ref1-P1", "ref1-P2"):
        tools.view_unit(store, task_id, unit_id)
    table_config = access_config(inverter_id_pattern=r"Q1")
    tools.classify_units(store, task_id, {
        "P1": {"decision": "extract", "roles": ["wiring"], "reason": "wiring"},
        "P2": {"decision": "extract", "roles": ["access"], "reason": "table",
               "access": table_config},
        "ref1-P1": {"decision": "ignore", "roles": [], "reason": "duplicate wiring"},
        "ref1-P2": {"decision": "extract", "roles": ["access"], "reason": "reference table",
                    "access": table_config},
    })
    result = tools.extract(store, task_id, wiring_config())
    assert result["status"] == "completed"
    review = inspect_delivery(store, task_id, 1, "accepted path regression", {
        "tool": "extract", "model": "test", "rules": 1,
    })
    assert review.problems == [] and review.delivery is not None
    delivery = review.delivery
    task_record = store.read_task(task_id)
    raw_result = tools.read_artifact(store, task_id, "result")
    raw_topology = tools.read_artifact(store, task_id, "topology")
    assert task_record["sources"]["main"]["sha256"] == task_record["sources"]["ref1"]["sha256"]
    assert task_record["sources"]["main"]["source"] == str(root / "main.pdf")
    assert task_record["sources"]["ref1"]["source"] == str(root / "ref1.pdf")
    assert raw_result["source"] == str(root / "main.pdf")
    assert str(root) in json.dumps(raw_topology, ensure_ascii=False)
    assert delivery.result["source"] == "main.pdf"
    assert {value for value, _ in _file_fields(delivery.topology)} == {"main.pdf", "ref1.pdf"}
    dumped = delivery.model_dump(mode="json")
    version = dumped.pop("version")
    assert version == delivery.version == fingerprint(dumped)
    assert str(root) not in json.dumps(dumped, ensure_ascii=False)

    assert storage._work.count_documents({}) == 0
    index = storage.publish(job_id, delivery)
    page = storage.result(job_id, index, page=1, page_size=1)
    downloaded = storage.download(job_id, index)
    assert index["delivery_sha256"] == hashlib.sha256(downloaded).hexdigest()
    assert json.loads(downloaded) == delivery.model_dump(mode="json")
    assert str(root) not in json.dumps(page, ensure_ascii=False)
    assert str(root) not in downloaded.decode("utf-8")
    published_files = _file_fields(json.loads(downloaded))
    assert {value for value, _ in published_files} == {"main.pdf", "ref1.pdf"}
    assert ("main.pdf", "main") in published_files
    assert ("ref1.pdf", "ref1") in published_files
    assert storage.publish(job_id, delivery) == index

    preview_index = storage.save_work(job_id, root, preview_task_id=task_id, preview_revision=1)
    preview_page = storage.preview(job_id, preview_index, page=1, page_size=1)
    preview_download = storage.download_preview(job_id, preview_index)
    assert preview_index["preview_sha256"] == hashlib.sha256(preview_download).hexdigest()
    assert str(root) not in json.dumps(preview_page, ensure_ascii=False)
    assert str(root) not in preview_download.decode("utf-8")
    preview_document = json.loads(preview_download)
    assert preview_document["result"]["source"] == "main.pdf"
    preview_files = _file_fields(preview_document)
    assert {value for value, _ in preview_files} == {"main.pdf", "ref1.pdf"}
    assert ("main.pdf", "main") in preview_files
    assert ("ref1.pdf", "ref1") in preview_files

    shutil.rmtree(root)
    storage.restore(job_id, hashes, root)
    assert json.loads((root / "runs" / task_id / "task.json").read_text()) == task_record
    assert (root / "main.pdf").read_bytes() == inputs["main.pdf"]
    assert (root / "ref1.pdf").read_bytes() == inputs["ref1.pdf"]
    assert storage.save_work(job_id, root, preview_task_id=task_id, preview_revision=1) == preview_index
    assert storage.download_preview(job_id, preview_index) == preview_download

    second_review = inspect_delivery(store, task_id, 1, "accepted second path regression", {
        "tool": "extract", "model": "test", "rules": 1,
    })
    assert second_review.problems == [] and second_review.delivery is not None
    second = second_review.delivery
    second_index = storage.publish(job_id, second)
    assert second_index["version"] == second.version != delivery.version
    assert second_index["delivery_sha256"] != index["delivery_sha256"]
    assert storage.download(job_id, index) == downloaded
    assert storage.result(job_id, index, page=1, page_size=1) == page
    assert storage.download_preview(job_id, preview_index) == preview_download
