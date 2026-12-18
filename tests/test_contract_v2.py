"""Contract 2.0 at the extraction, publication and HTTP boundaries."""

import hashlib
import json
from pathlib import Path
import re

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
from fastapi.testclient import TestClient

from pv_agent.delivery import inspect_delivery
from pv_service.api import create_app
from pv_service import worker, evaluation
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
        preview = {}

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
            first_page = tools.station_page(store, task)
            assert first_page == tools.station_page(tools.TaskStore(root), task)
            assert first_page["report"]["reverse_check"]["supported"] == 1
            assert inspect_delivery(store, task, 2, "pending", PROVENANCE).delivery is None
            issues = tools.read_artifact(store, task, "issues")["issues"]
            assert {"module_membership_unresolved", "declared_total_mismatch"} <= {i["type"] for i in issues}
            progress("correcting", {"preview_task_id": task})
            preview.update(repo.get(job_id)["progress"]["preview"]["index"])
            assert repo.recovery_point(job_id)
            preview_page = evaluation._decode(evaluation.PreviewPage, client.get(f"/jobs/{job_id}/preview",
                params={"page": 1, "page_size": 1}), "GET /preview")
            assert preview_page.total == 1
            preview_download = evaluation._decode(evaluation.DownloadDocument,
                client.get(f"/jobs/{job_id}/preview/download"), "GET /preview/download")
            assert preview_download.version == preview_page.version
            assert preview_download.preview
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
            receipt = review.delivery.model_dump(mode="json")
            assert {"scope", "corrections", "manifest", "topology", "issues", "snapshot"}.isdisjoint(receipt)
            assert review.delivery.snapshot.topology["station"]["name"] == "array"
            index = storage.publish(job_id, review.delivery)
            assert index["version"] == receipt["version"]
            with pytest.raises(ValueError, match="not verified"):
                storage.publish(job_id, receipt)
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
        assert {"published_versions", "published_strings", "published_chunks"}.isdisjoint(
            storage._db.list_collection_names()
        )
        assert len(stored) == 6
        assert sum("/inputs/" in path for path in stored) == 1
        assert client.get(f"/jobs/{job_id}").json()["version"] == index["version"]
        assert repo.recovery_point(job_id) is None
        job_view = evaluation._decode(evaluation.JobView, client.get(f"/jobs/{job_id}"), "GET /jobs")
        response = client.get(f"/jobs/{job_id}/download")
        document = evaluation._decode(evaluation.DownloadDocument, response, "GET /download")
        assert evaluation._delivery_consistency_error(job_view, job_id, document) is None
        metrics = evaluation.evaluate_topology(document.topology, {
            "modules": [{"id": "a", "center": [42, 45]}, {"id": "b", "center": [70, 45]}],
            "strings": [{"id": "s", "module_ids": ["b", "a"]}],
        })
        assert metrics["strings"]["edge_correct"] == 1
        assert metrics["full_truth"]["strings"]["strict_matched"] == 1
        bundle = response.json()
        assert len(bundle) == 5
        assert bundle["evidence.json"]["sources"][0]["filename"] == "原图.pdf"
        for entry in bundle["manifest.json"]["artifacts"]:
            raw = encode(bundle[entry["file"]])
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
            assert len(raw) == entry["size_bytes"]
        from pv_topology.contracts.bundle import read_bundle
        with pytest.raises(ValueError, match="digest"):
            read_bundle({**bundle, "report.json": {**bundle["report.json"], "status": "completed"}})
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
        assert client.get(f"/jobs/{job_id}/results").status_code == 502
        with pytest.raises(FileNotFoundError):
            storage.download_preview(job_id, preview)
    storage.close()


def test_specimen_is_readable_and_closed():
    from pv_topology.contracts.snapshot import StationSnapshot
    from pv_topology.contracts.integrity import validate_references

    path = Path(__file__).parents[1] / "docs" / "光伏电气拓扑统一数据契约与字段规范.md"
    bundle = json.loads(re.findall(r"```json\n(.*?)\n```", path.read_text(), re.S)[-1])
    bodies = {k.removesuffix(".json"): v for k, v in bundle.items()}
    validate_references(bodies)
    snapshot = StationSnapshot(**{k: bodies[k] for k in ("topology", "issues", "evidence", "report")})
    assert len(snapshot.strings(1, 10)["items"]) == 1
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
        "connection_observations": [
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
    from pv_topology.contracts.station import compile_station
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
    tools.extract(store, task, {**wiring_config()})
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
    plan = tools.prepare_plan(store, task)
    inputs = plan.inputs
    bundle = review.delivery.bundle(task, inputs)
    assert bundle["manifest.json"]["version"] == review.delivery.version
    assert bundle["evidence.json"]["sources"][0]["filename"] == path.name
    data = {role: store.read_artifact(task, role) for role in ("result", "issues", "manifest", "topology")}
    data.update(scope=plan.ledger, settings=plan.config, input_hashes=review.delivery.input_hashes,
                status=review.delivery.status)
    result = bundle["topology.json"]
    series = result["relations"]["series"][0]
    assert series["module_uids"] == first["module_uids"]
    assert series["ordered_module_uids"] is None
    assert len(series["confirmed_segments"]) == 1
    assert bundle["report.json"]["summary"]["series_edge_count"] == 1
    work = store.read_artifact(task, "topology")
    assert work["summary"]["series_edge_count"] == 1
    assert "electrical_topology" not in work
    from pv_topology.evaluation.topology_eval import evaluate_topology, prediction_status
    assert prediction_status(work) == prediction_status(result)
    truth = dict(modules=[dict(id=m["uid"], **m["geometry"]) for m in result["modules"]],
                 strings=[dict(string_id="Q1", module_ids=series["module_uids"],
                               edges=series["confirmed_segments"])])
    metrics = evaluate_topology(work, truth)
    assert metrics["modules"]["matched"] == 3
    assert metrics["strings"]["edge_correct"] == 1
    assert metrics == evaluate_topology(bundle, truth)
    from pv_agent.experience import _load_samples, _evaluate_samples
    samples = tmp_path / "samples.json"
    samples.write_text(json.dumps([dict(sample_id="same-frame", task_id=task, predicted=bundle, truth=truth)]))
    regression = _evaluate_samples({"candidate_id": "case", "method_id": "check"}, _load_samples(samples))
    assert regression["samples"][0]["metrics"]["strings"]["edge_correct"] == 1
    from pv_topology.workflow.query import string_records
    row, = string_records(store.read_artifact(task, "topology"))
    assert row["string_uid"] == series["string_uid"]
    assert row["edge_count"] == 1
    detail = tools.station_page(store, task, string_uid=row["string_uid"])["item"]
    assert detail["series"]["confirmed_segments"] == series["confirmed_segments"]
    with pytest.raises(ValueError, match="Unknown station string"):
        tools.station_page(store, task, string_uid="unknown")
    edge, = series["edge_observations"]
    assert edge["module_uids"] == series["confirmed_segments"][0]
    assert edge["evidence_uids"]
    assert set(edge["evidence_uids"]) <= {item["uid"] for item in bundle["evidence.json"]["evidence"]}
    from pv_topology.contracts.bundle import read_bundle
    snapshot = read_bundle(bundle)
    assert set(edge["evidence_uids"]) <= {item["uid"] for item in snapshot.strings(1, 1)["items"][0]["evidence"]}
    from pv_topology.contracts.integrity import validate_references
    snapshot.topology["relations"]["series"][0]["edge_observations"][0]["evidence_uids"] = []
    with pytest.raises(ValueError, match="Reverse check"):
        validate_references(snapshot.bodies())
    assert {m["original_code"] for m in result["modules"]} == {"A13", None}
    preview = build_bundle(task, compile_station(task, data, inputs, preview=True), inputs["created_at"])
    assert preview["report.json"]["unresolved_count"] == bundle["report.json"]["unresolved_count"] > 0
    data["topology"]["strings"][0]["member_ids"].append(members[0])
    draft = build_bundle(task, compile_station(task, data, inputs, preview=True), inputs["created_at"])
    assert draft["topology.json"]["relations"]["series"][0]["membership"]["status"] != "confirmed"
    with pytest.raises(ValueError, match="Duplicate module membership"):
        build_bundle(task, compile_station(task, data, inputs, preview=False), inputs["created_at"])
    assert sorted(m["code"] for m in result["modules"]) == ["Q1-01-U01", "Q1-01-U02", "Q1-01-U03"]


def test_http_evaluation_and_worker_restore_use_the_same_v2_snapshot(services, tmp_path):  # noqa: F811
    from pv_agent.budget import TaskBudget
    from test_minimal_pipeline import wiring_pdf

    settings = services["settings"].model_copy(
        update={"database_url": "sqlite://", "work_root": tmp_path, "api_tokens": {"reader": "contract-test"}}
    )
    repo, storage = Repository(settings), Storage(settings)
    jobs = []
    app = create_app(settings, repository=repo, storage=storage, enqueue=jobs.append)
    source = tmp_path / "panel.pdf"
    wiring_pdf(source)
    attempts = []

    def runtime(root, source, references, agent_settings, expected, thread_id, checkpointer, progress):
        budget = TaskBudget(root, agent_settings)
        attempts.append(budget.snapshot()["used"])
        store = tools.TaskStore(root)
        if len(attempts) == 1:
            task = tools.discover(store, source)["task_id"]
            tools.view_unit(store, task, "P1")
            tools.classify_units(store, task, {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "two outlines and one line"}})
            tools.extract(store, task, wiring_config())
            budget.begin_model_call("lead")
            progress("correcting", {"preview_task_id": task})
            budget.begin_model_call("lead")
            budget.reserve_tool_call("lead")
            (root / "uncommitted.txt").write_text("not saved")
            raise OSError("fault after reservation")
        assert not (root / "uncommitted.txt").exists()
        task = next((root / "runs").iterdir()).name
        ledger = store.read_artifact(task, "units")
        ref = ledger["views"][0]["source_ref"]
        corrections = [{"type": "unresolved", "issue_id": i["issue_id"], "checked_refs": [ref],
                        "reason": "Entire drawing checked, no device labels visible"}
                       for i in store.read_artifact(task, "issues")["issues"]]
        tools.extract(store, task, {"corrections": corrections})
        return inspect_delivery(store, task, None, "verified single path", PROVENANCE)

    def advance(delay):
        job_id, = jobs
        deps = make_dependencies(settings, FakeRedis(), repo, Storage(settings), runtime)
        if not attempts:
            with pytest.raises(worker.RetryableJobError):
                worker.execute_job(job_id, dependencies=deps)
            assert repo.recovery_point(job_id)
        else:
            assert worker.execute_job(job_id, dependencies=deps)["status"] == "completed_with_unresolved"

    truth = {"modules": [{"id": "a", "center": [42, 45]}, {"id": "b", "center": [70, 45]}],
             "strings": [{"id": "s", "module_ids": ["a", "b"]}]}
    with TestClient(app) as client:
        report = evaluation.run_evaluation(
            {"booklets": [{"project": "recovery", "source": str(source), "truth": truth}]},
            client=client, token="contract-test", sleep=advance, poll_interval=.01, timeout_seconds=15,
        )
    assert attempts == [{"model_calls": 0, "tool_calls": 0}, {"model_calls": 2, "tool_calls": 1}]
    assert report["preview_scored"] == report["scored"] == 1, report["results"]
    assert report["results"][0]["delivery"]["metrics"]["complete_strings"]["ratio"] == 1
    storage.close()


def test_string_detail_follows_only_related_device_candidates_and_original_paths():
    from pv_topology.workflow.query import filter_topology

    def target(key):
        return {"target_uid": key, "candidates": []}

    work = dict(
        strings=[dict(string_id=k, string_uid=k, member_ids=[k]) for k in ("a", "b")],
        modules={"a": {"source_ref": {"page": 1}, "source_refs": [{"page": 1}]}, "b": {}},
        labels=[], source={"device_inventory": [{"key": "other"}]},
        connection_observations=[{"string_id": k} for k in ("a", "b")],
        original_paths=[{"edges": [["a", "b"], ["b", "c"]]}, {"edges": [["b", "c"]]}],
        unresolved=[{"target_uid": "link"}, {"target_uid": "other"}],
        devices={"inverters": [{"uid": "i"}, {"uid": "other"}], "mppts": [{"uid": "m"}],
                 "terminals": [{"uid": "t"}]},
        relations={
            "series": [dict(uid="series-" + k, string_uid=k, module_uids=[k]) for k in ("a", "b")],
            "string_connections": [
                dict(uid="link", string_uid="a", inverter=target(None), mppt=target(None),
                     terminal={"target_uid": None, "candidates": ["t"]}),
                dict(uid="other-link", string_uid="b", inverter=target("other")),
            ],
            "terminal_mppts": [dict(uid="parent", source_uid="t", target=target("m"))],
            "mppt_inverters": [dict(uid="root", source_uid="m", target=target("i"))],
        },
    )
    detail = filter_topology(work, "a")
    assert all(len(rows) == 1 for rows in detail["relations"].values())
    assert detail["modules"] == {"a": {"source_ref": {"page": 1}}}
    assert work["modules"]["a"]["source_refs"] == [{"page": 1}]
    assert detail["devices"]["inverters"] == [{"uid": "i"}]
    assert detail["unresolved"] == [{"target_uid": "link"}]
    assert detail["original_paths"] == [{"edges": [["a", "b"]]}]
    assert detail["connection_observations"] == [{"string_id": "a"}]
    assert "device_inventory" not in detail["source"]
    assert len(work["devices"]["inverters"]) == 2

    from pv_topology.workflow.query import STRING_DETAIL_BUDGET, string_detail

    work["source"]["terminal_inventory"] = [{"terminal": "T"}] * 3000
    work["unresolved"].append(dict(issue_id="conflict", target_uid="link", type="repeated_string",
                                    description="x" * STRING_DETAIL_BUDGET))
    page = string_detail(work, "topology", "a", None)
    assert page["unresolved_scope"] == "issue_refs"
    assert page["unresolved"][-1] == {"issue_id": "conflict", "type": "repeated_string"}
    assert "terminal_inventory" not in page["source"]
    assert page["devices"]["terminals"] == [{"uid": "t"}]
    assert work["unresolved"][-1]["description"]

def test_two_string_snapshot_paging_repair_and_corruption(services, tmp_path):  # noqa: F811
    from uuid import uuid4

    from pv_service.storage import StorageIntegrityError
    from pv_topology.contracts.bundle import read_bundle
    from test_electrical_batch import _batch, _two_route_pdf

    storage = Storage(services["settings"])
    job = uuid4().hex
    root = tmp_path / job
    source = tmp_path / "drawing.pdf"
    _two_route_pdf(source)
    contract = {"schema_version": "2.0", "project": "array", "expected": 2,
                "created_at": "2026-01-01T00:00:00+00:00", "filenames": {"main.pdf": "drawing.pdf"}}
    files = {"main.pdf": source.read_bytes()}
    try:
        with pytest.raises(ValueError, match="2.0"):
            storage.put_inputs(job, files, contract={**contract, "schema_version": "1.0"})
        hashes = storage.put_inputs(job, files, contract=contract)
        with pytest.raises(ValueError, match="already fixed"):
            storage.put_inputs(job, files, contract={**contract, "expected": 3})
        storage.restore(job, hashes, root)
        store = tools.TaskStore(root)
        task = tools.discover(store, "main.pdf")["task_id"]
        _, view = tools.view_unit(store, task, "P1")
        tools.classify_units(store, task, {"P1": {
            "roles": ["wiring"], "decision": "extract", "reason": "two visible strings"}})
        tools.extract(store, task, wiring_config())
        strings = tools.read_artifact(store, task, "topology")["strings"]
        routes = {item["string_id"]: item["route_id"] for item in strings}
        tools.extract(store, task, {"corrections": [_batch(view["source_ref"], routes)]})
        review = inspect_delivery(store, task, 2, "verified source", PROVENANCE)
        assert not review.problems, review.problems
        index = storage.publish(job, review.delivery)
        points = []
        preview = storage.save_work(job, root, preview_task_id=task, recovery_writer=points.append)
        for pointer, download, page in ((preview, storage.download_preview, storage.preview),
                                        (index, storage.download, storage.result)):
            bundle = json.loads(download(job, pointer))
            snapshot = read_bundle(bundle, preview=pointer["preview"])
            pages = [page(job, pointer, n, 1) for n in (1, 2)]
            items = [p["items"][0] for p in pages]
            assert items == snapshot.strings(1, 2)["items"]
            assert all(item["evidence"] and item["connection"] for item in items)
            assert len({item["string"]["uid"] for item in items}) == 2
            with pytest.raises(ValueError, match="page"):
                page(job, pointer, 3, 1)
        with pytest.raises(StorageIntegrityError):
            storage.result(job, {**index, "schema_version": "1.0"})
        key = index["object_key"].replace("manifest.json", "evidence.json")
        services["minio"].remove_object(services["bucket"], key)
        with pytest.raises(FileNotFoundError):
            storage.download(job, index)
        assert storage.publish(job, review.delivery) == index
        assert storage.result(job, index)["total"] == 2
        import io

        services["minio"].put_object(services["bucket"], key, io.BytesIO(b"{}"), 2)
        with pytest.raises(StorageIntegrityError):
            storage.result(job, index)
        with pytest.raises(StorageIntegrityError):
            storage.publish(job, review.delivery)
    finally:
        storage.close()


def test_station_contract_cannot_be_selected_by_request_or_saved_settings(tmp_path):
    from test_minimal_pipeline import wiring_pdf

    wiring_pdf(tmp_path / "drawing.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "drawing.pdf")["task_id"]
    with pytest.raises(ValueError, match="delivery_schema"):
        tools.prepare_plan(store, task, {"delivery_schema": "2.0"})
    store.write_json(store.task_directory(task) / "settings.json", {"delivery_schema": "1.0"})
    with pytest.raises(ValueError, match="delivery_schema"):
        tools.prepare_plan(store, task)
