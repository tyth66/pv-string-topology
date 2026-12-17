"""Contract 2.0 at the extraction, publication and HTTP boundaries."""

import hashlib
import json
from pathlib import Path
import re

import pytest
from fastapi.testclient import TestClient

from pv_agent.delivery import inspect_delivery
from pv_service.api import create_app
from pv_service import worker
from test_service_worker import FakeRedis, make_dependencies
from pv_service.database import Repository
from pv_service.storage import Storage
from pv_topology import tools
from pv_topology.contracts.drawing import encode
from test_minimal_pipeline import wiring_config
from test_service_storage import services  # noqa: F401
from test_structural_issue_gates import _three_module_pdf, PROVENANCE


def test_review_and_publish_partial_booklet(services, tmp_path):  # noqa: F811
    settings = services["settings"].model_copy(
        update={"database_url": "sqlite://", "work_root": tmp_path, "api_tokens": {"reader": "contract-test"}}
    )
    repo = Repository(settings)
    storage = Storage(settings)
    app = create_app(settings, repository=repo, storage=storage, enqueue=lambda job_id: None)
    source = tmp_path / "array.pdf"
    _three_module_pdf(source)
    headers = {"Authorization": "Bearer contract-test", "Accept": "application/json;version=2.0"}
    with TestClient(app, headers=headers) as client:
        unsupported = client.post(
            "/jobs",
            headers={"Accept": "application/json;version=3.0"},
            data={"project": "array"},
            files={"source": ("test.pdf", source.read_bytes(), "application/pdf")},
        )
        assert unsupported.status_code == 406
        response = client.post(
            "/jobs",
            data={"project": "array", "expected": 2},
            files={"source": ("原图.pdf", source.read_bytes(), "application/pdf")},
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        root = tmp_path / job_id

        def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
            store = tools.TaskStore(root)
            task = tools.discover(store, "main.pdf")["task_id"]
            _, view = tools.view_unit(store, task, "P1")
            ref = view["source_ref"]
            tools.classify_units(
                store,
                task,
                {"P1": {"decision": "extract", "roles": ["wiring"], "reason": "One path with a detached component"}},
            )
            config = wiring_config()
            config["declared_totals"] = {"string_count": 2, "source_ref": ref}
            tools.extract(store, task, config)
            assert inspect_delivery(store, task, 2, "pending", PROVENANCE).delivery is None
            issues = tools.read_artifact(store, task, "issues")["issues"]
            assert {"module_membership_unresolved", "declared_total_mismatch"} <= {i["type"] for i in issues}
            progress("correcting", {"preview_task_id": task})
            preview = repo.get(job_id)["progress"]["preview"]["index"]
            assert client.get(f"/jobs/{job_id}/preview").json()["total"] == 1
            assert storage.preview(job_id, preview)["total"] == 1
            assert json.loads(storage.download_preview(job_id, preview))["preview"]
            decisions = [
                {
                    "type": "unresolved",
                    "issue_id": i["issue_id"],
                    "checked_refs": [ref],
                    "reason": "Reviewed full sheet, no second path or device table visible",
                }
                for i in issues
            ]
            tools.extract(store, task, {"corrections": decisions})
            review = inspect_delivery(store, task, 2, "reviewed drawing", PROVENANCE)
            assert not review.problems, review.problems
            index = storage.publish(job_id, review.delivery)
            assert index == storage.publish(job_id, review.delivery)
            return review

        first = Storage(settings)

        def failed_cleanup(*args):
            raise OSError("interrupted cleanup")

        first.cleanup_delivery = failed_cleanup
        with pytest.raises(worker.RetryableJobError):
            worker.execute_job(job_id, dependencies=make_dependencies(settings, FakeRedis(), repo, first, runtime))
        job = repo.get(job_id)
        assert job["progress"]["cleanup_pending"] and root.exists()
        assert client.get(f"/jobs/{job_id}/download").status_code == 200
        index = job["index"]
        result = worker.execute_job(
            job_id, dependencies=make_dependencies(settings, FakeRedis(), repo, Storage(settings), None)
        )
        assert result["status"] == "completed_with_unresolved"
        assert not root.exists() and not repo.get(job_id)["progress"]["cleanup_pending"]
        assert client.get(f"/jobs/{job_id}").json()["preview_first_version"]
        stored = [
            entry.object_name
            for entry in services["minio"].list_objects(services["bucket"], prefix=f"jobs/{job_id}/", recursive=True)
        ]
        assert len(stored) == 6
        assert sum("/inputs/" in path for path in stored) == 1
        assert client.get(f"/jobs/{job_id}").json()["version"] == index["version"]
        bundle = client.get(f"/jobs/{job_id}/download").json()
        assert len(bundle) == 5
        assert bundle["evidence.json"]["sources"][0]["filename"] == "原图.pdf"
        for entry in bundle["manifest.json"]["artifacts"]:
            raw = encode(bundle[entry["file"]])
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
            assert len(raw) == entry["size_bytes"]
        report = bundle["report.json"]
        assert report["summary"]["assigned_module_count"] == 2
        assert report["summary"]["module_count"] == 3
        assert report["counts"]["strings"]["missing"] == 1
        page = client.get(f"/jobs/{job_id}/results").json()
        assert page["items"][0]["series"] == bundle["topology.json"]["relations"]["series"][0]
        assert page["version"] == index["version"]
        assert client.get(f"/jobs/{job_id}/preview").status_code == 409
        services["minio"].remove_object(services["bucket"], index["object_key"])
        assert client.get(f"/jobs/{job_id}/download").status_code == 502
        with pytest.raises(FileNotFoundError):
            storage.download_preview(
                job_id,
                {"job_id": job_id, "schema_version": "2.0", "version": job["progress"]["preview"]["first_version"]},
            )
    storage.close()


def test_specimen_is_readable_and_closed():
    from pv_topology.contracts.bundle import page_items
    from pv_topology.contracts.integrity import validate_references

    path = Path(__file__).parents[1] / "docs" / "光伏电气拓扑统一数据契约与字段规范.md"
    bundle = json.loads(re.findall(r"```json\n(.*?)\n```", path.read_text(), re.S)[-1])
    bodies = {k.removesuffix(".json"): v for k, v in bundle.items()}
    validate_references(bodies)
    assert len(list(page_items(bundle))) == 1
    for entry in bodies["manifest"]["artifacts"]:
        assert hashlib.sha256(encode(bundle[entry["file"]])).hexdigest() == entry["sha256"]
    bodies["topology"]["relations"]["series"][0]["module_uids"].append("unknown")
    with pytest.raises(ValueError, match="membership"):
        validate_references(bodies)


def test_paths_and_registration():
    from pv_topology.contracts.drawing import Drawing

    scope = {"units": [], "decisions": {}, "regions": []}
    for page in (1, 2):
        key = f"P{page}"
        scope["units"].append(dict(unit_id=key, source_ref={"page": page}, signals={"bounds": [0, 0, 100, 100]}))
        scope["decisions"][key] = dict(decision="extract", reason="Matched control frame")
        scope["regions"].append(dict(unit_id=key, role="wiring", region_id=key, physical_id="array"))
    drawing = Drawing("job", None, scope, {"source": {}})

    def module(x, y, key, page="P1"):
        points = [[x, y], [x + 4, y], [x + 4, y + 6], [x, y + 6]]
        return {"uid": key, "geometry": drawing.device_geometry({"unit_id": page}, points)}

    left = module(1, 20, "A")
    middle = module(1, 1, "Z")
    upper_right = module(60, 16, "B")
    path = [left, middle, upper_right]
    assert drawing.orient(path) and path == [upper_right, middle, left]
    path.reverse()
    assert drawing.orient(path) and path == [upper_right, middle, left]
    near = module(60, 17, "C")
    path = [near, middle, left]
    assert drawing.orient(path) and path == [left, middle, near]
    other = module(30, 30, "D", "P2")
    path = [other, left]
    assert not drawing.orient(path) and path == [left, other]
    scope["regions"][1]["transform"] = [1, 0, 0, 1, 0, 50]
    drawing = Drawing("job", None, scope, {"source": {}})
    assert drawing.orient(path) and path == [other, left]
    assert len(drawing.transforms) == 2

    control = dict(
        source_ref={"unit_id": "P2", "bbox": [0, 0, 100, 100]},
        target_ref={"unit_id": "P1", "bbox": [0, 0, 100, 100]},
        source_points=[[0, 0], [50, 0], [0, 50], [50, 50], [30, 20]],
        target_points=[[5, 5], [55, 5], [5, 55], [55, 55], [35, 25]],
        basis="Matched frame corners and interior control",
        tolerance=0.01,
    )
    for model in ("affine", "projective"):
        control["type"] = model
        registered = Drawing("job", None, scope, {"source": {"registration_controls": [control]}})
        assert registered.transforms[0]["type"] == model
        assert registered.transforms[0]["matrix"][0][2] == pytest.approx(5)
    control["target_points"][-1] = [60, 80]
    rejected = Drawing("job", None, scope, {"source": {"registration_controls": [control]}})
    assert not rejected.transforms


def test_devices_have_independent_identity_and_local_codes():
    from pv_topology.contracts.drawing import Drawing
    from pv_topology.contracts.devices import build_devices

    ref = {"unit_id": "P1", "page": 1, "bbox": [1, 2, 3, 4]}
    scope = dict(units=[dict(unit_id="P1", source_ref=ref, signals={"bounds": [0, 0, 100, 100]})], decisions={})
    observations = [
        dict(kind="inverter", key="i", original_code="A"),
        dict(kind="inverter", key="j", original_code="B"),
        dict(kind="mppt", key="x", parent_key="i", original_code="MPPT2"),
        dict(kind="mppt", key="y", parent_key="j", original_code="MPPT2"),
        dict(kind="terminal", key="z", parent_key="x", usage_status="unused"),
        dict(kind="terminal", key="u", candidate_keys=["x", "y"], usage_status="unknown"),
    ]
    manifest = {"source": {"device_inventory": [dict(r, source_ref=ref) for r in observations]}}
    drawing = Drawing("job", None, scope, manifest)
    work = {
        "electrical_topology": {
            "string_connections": [
                dict(
                    string_id="S",
                    mppt_status="confirmed",
                    mppt="MPPT2",
                    inverter_status="unresolved",
                    inverter_candidate="B",
                    source_ref=ref,
                )
            ]
        }
    }
    strings = {"S": {"uid": "s", "evidence_uids": [drawing.observe(ref, "S")]}}
    devices, relations = build_devices(work, manifest, strings, drawing, lambda *args: None, {})
    link = relations["string_connections"][0]
    assert link["mppt"]["observed_code"] == "MPPT2"
    assert not link["mppt"]["target_uid"] and len(link["mppt"]["candidates"]) == 2
    assert not link["inverter"]["target_uid"] and len(link["inverter"]["candidates"]) == 1
    assert {t["usage_status"] for t in devices["terminals"]} == {"unknown", "unused"}
    assert all(t["code_source"] == "generated" for t in devices["terminals"])
    assert any(len(r["target"]["candidates"]) == 2 for r in relations["terminal_mppts"])


def test_reviewed_segments_and_original_number_survive_replay(tmp_path):
    import pymupdf
    from pv_topology.contracts.bundle import build_bundle
    from pv_topology.topology.artifact_targets import value_digest

    path = tmp_path / "main.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60, 88):
            page.draw_rect((x, 40, x + 20, 50), color=(0.4, 0.4, 0.4), width=0.4)
        page.draw_line((25, 45), (114, 45), color=(0, 0.5, 0), width=0.65)
        page.insert_text((34, 41), "Q1-01(3)", fontsize=8)
        page.insert_text((34, 48), "A13", fontsize=5)
        doc.save(path)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, path.name)["task_id"]
    _, view = tools.view_unit(store, task, "P1")
    ref = view["source_ref"]
    tools.classify_units(store, task, {"P1": {"decision": "extract", "roles": ["wiring"], "reason": "Three modules"}})
    tools.extract(store, task, {**wiring_config(), "delivery_schema": "2.0"})
    topology = tools.read_artifact(store, task, "topology")
    string = topology["strings"][0]
    members = string["member_ids"]
    assert len(members) == 3
    first = topology["relations"]["series"][0]
    address = ["relations", "string_connections", {"string_uid": string["string_uid"]}, "mppt", "target_uid"]
    assert value_digest(topology, address)
    change = dict(
        type="route",
        region_id=string["region_id"],
        route_id=string["route_id"],
        basis="Two consecutive modules confirmed, third link unresolved",
        source_ref=ref,
        member_ids=members,
        confirmed_segments=[members[:2]],
        module_updates=[dict(module_id=members[0], original_code="A13")],
    )
    tools.extract(store, task, {"corrections": [change]})
    issues = tools.read_artifact(store, task, "issues")["issues"]
    decisions = [
        dict(type="unresolved", issue_id=i["issue_id"], checked_refs=[ref], reason="Reviewed all paths and labels")
        for i in issues
    ]
    tools.extract(store, task, {"corrections": decisions})
    review = inspect_delivery(store, task, 1, "Reviewed series gap", PROVENANCE)
    assert not review.problems, review.problems
    data = review.delivery.model_dump(mode="json")
    inputs = dict(
        files={
            path.name: dict(
                object_key="drawing",
                size=path.stat().st_size,
                content_type="application/pdf",
                sha256=data["input_hashes"]["main"],
            )
        },
        created_at="2026-12-17T00:00:00Z",
    )
    bundle = build_bundle("job", data, inputs)
    result = bundle["topology.json"]
    series = result["relations"]["series"][0]
    assert series["module_uids"] == first["module_uids"]
    assert series["ordered_module_uids"] is None
    assert len(series["confirmed_segments"]) == 1
    assert bundle["report.json"]["summary"]["series_edge_count"] == 1
    assert {m["original_code"] for m in result["modules"]} == {"A13", None}
    preview = build_bundle("job", data, inputs, preview=True)
    assert preview["report.json"]["unresolved_count"] == bundle["report.json"]["unresolved_count"] > 0
    data["topology"]["strings"][0]["member_ids"].append(members[0])
    draft = build_bundle("job", data, inputs, preview=True)
    assert draft["topology.json"]["relations"]["series"][0]["membership"]["status"] != "confirmed"
    with pytest.raises(ValueError, match="Duplicate module membership"):
        build_bundle("job", data, inputs)
    assert sorted(m["code"] for m in result["modules"]) == ["Q1-01-U01", "Q1-01-U02", "Q1-01-U03"]
