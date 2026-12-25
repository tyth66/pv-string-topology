"""Local end-to-end baseline. Each run starts with empty service stores and original drawings."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from time import monotonic

import pytest

service = pytest.importorskip("test_service_integration")
from pv_agent.pi_booklet import BookletTools
from pv_agent.fact_feedback import investigation
from pv_agent.pi_runtime import pi_executable
from pv_agent.settings import AgentSettings
from pv_service import evaluation
from pv_service.api import create_app
from pv_topology.contracts.association import project_space
from pv_topology.contracts.bundle import read_bundle
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.contracts.drawing import encode
from pv_topology.evaluation.association import evaluate_association, validate_association_truth
from pv_topology.evaluation.delivery import assess_delivery, validate_delivery_truth
from pv_topology.evaluation.engineering import score_engineering
from pv_topology.evaluation.topology_eval import evaluate_topology, prediction_status
from pv_topology.tools.comparison import association_findings
from pv_topology.workspace.io import write_json_atomic

isolated_services = service.isolated_services


def _inputs(station, output, truth_path):
    drawings = {p.name: p.read_bytes() for p in sorted(station.iterdir())
                if p.suffix.lower() in {".pdf", ".dxf", ".dwg"}}
    if not drawings:
        raise ValueError("No drawings in station directory")
    snapshots = list(station.glob("*.json"))
    if len(snapshots) > 1:
        raise ValueError("Expected at most one device JSON in station directory")
    devices = None
    if snapshots:
        raw = json.loads(snapshots[0].read_bytes())
        devices = read_devices(raw, str(raw["plant_id"]))
    truth = json.loads(truth_path.read_bytes()) if truth_path else {}
    if not isinstance(truth, dict) or truth.keys() - {"topology", "association", "engineering", "delivery"} or (truth_path and not truth):
        raise ValueError("Expected independent topology, engineering or association truth")
    if "engineering" in truth:
        if len(drawings) != 1 or truth["engineering"]["input_sha256"] != sha256(next(iter(drawings.values()))).hexdigest():
            raise ValueError("Engineering holdout does not match the source")
    if "topology" in truth:
        evaluation._validate_truth(truth["topology"])
        if not truth["topology"]["strings"] or not truth["topology"]["modules"]:
            raise ValueError("Expected nonempty topology labels")
    if "association" in truth:
        if not devices or not truth["association"]:
            raise ValueError("Association truth requires devices and nonempty labels")
        validate_association_truth(truth["association"])
    if "delivery" in truth:
        if devices is None:
            raise ValueError("Delivery truth requires a device snapshot")
        validate_delivery_truth(truth["delivery"], devices, {k: sha256(v).hexdigest() for k, v in drawings.items()})
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json_atomic(output / "inputs.json", dict(
        drawings={name: sha256(data).hexdigest() for name, data in drawings.items()},
        plant_id=devices.plant_id if devices else None, device_version=devices.version if devices else None,
        truth_sha256=sha256(encode(truth)).hexdigest() if truth else None))
    return drawings, devices, truth


def _upload(client, drawings, devices):
    form = {"project": "cold-start"}
    if devices:
        form["plant_id"] = devices.plant_id
    if len(drawings) == 1:
        return client.post("/jobs", data=form, files={"source": next(iter(drawings.items()))})
    booklets = [dict(booklet_id=f"book{i}", source=name, references=[]) for i, name in enumerate(drawings, 1)]
    files = [("manifest", ("station.json", encode(dict(booklets=booklets)), "application/json"))]
    files.extend(("drawings", item) for item in drawings.items())
    return client.post("/station-jobs", data=form, files=files)


def _drawing(client, output, job_id, truth, drawings):
    job = client.get(f"/jobs/{job_id}").raise_for_status().json()
    write_json_atomic(output / "job.json", job)
    assert job["status"] in evaluation.SUCCESS_STATUSES, job
    bundle = client.get(f"/jobs/{job_id}/download").raise_for_status().json()
    snapshot = read_bundle(bundle)
    manifest = bundle["manifest.json"]
    assert job_id == job["job_id"] == manifest["job_id"]
    assert job["manifest_sha256"] == sha256(encode(manifest)).hexdigest()
    assert job["version"] == manifest["version"] and job["status"] == snapshot.report["status"]
    assert sorted(src["sha256"] for src in snapshot.evidence["sources"]) == sorted(
        sha256(data).hexdigest() for data in drawings.values())
    write_json_atomic(output / "bundle.json", bundle)
    topology = snapshot.topology
    series = topology["relations"]["series"]
    score = dict(job_id=job_id, version=job["version"], status=job["status"], progress=job["progress"],
                 acceptance=job.get("acceptance"), modules=len(topology["modules"]),
                 confirmed_membership=sum(row["membership"]["status"] == "confirmed" for row in series),
                 confirmed_order=sum(row["order"]["status"] == "confirmed" for row in series),
                 prediction_status=prediction_status(topology),
                 metrics=evaluate_topology(topology, truth["topology"]) if "topology" in truth else None)
    score["source_checks"] = [r["requirements"] for r in snapshot.evidence.get("source_reviews", [])
                              if "requirements" in r]
    if "engineering" in truth:
        score["engineering"] = score_engineering(topology, truth["engineering"])
    return snapshot, score


def _run(client, output, drawings, devices, truth, report):
    started = monotonic()
    response = _upload(client, drawings, devices)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    snapshot, report["drawing"] = _drawing(client, output, job_id, truth, drawings)
    report["drawing_seconds"] = round(monotonic() - started, 3)
    if not devices:
        return
    report["status"] = "associating"
    write_json_atomic(output / "report.json", report)
    response = client.post(f"/plants/{devices.plant_id}/associations", data={"drawing_job_id": job_id})
    if response.status_code != 202:
        write_json_atomic(output / "association_error.json", response.json())
        pytest.fail(f"Association returned HTTP {response.status_code}: {response.text}")
    run_id = response.json()["run_id"]
    run = client.get(f"/associations/{run_id}").raise_for_status().json()
    write_json_atomic(output / "association.json", run)
    assert run["status"] in evaluation.SUCCESS_STATUSES, run
    report["association_status"] = run["status"]
    assert run["run_id"] == run_id and run["plant_id"] == devices.plant_id
    if run["drawing_job_id"] != job_id:
        snapshot, report["revision"] = _drawing(client, output / "revision", run["drawing_job_id"], truth, drawings)
    path = "/mappings/" + run["mapping_id"]
    mapping = client.get(path).raise_for_status().json()
    projection = client.get(path + "/devices").raise_for_status().json()
    assert mapping["mapping_id"] == run["mapping_id"]
    assert mapping["drawing_version"] == run["drawing_version"] == report.get("revision", report["drawing"])["version"]
    assert mapping["device_version"] == run["device_version"] == devices.version
    reverse = client.get(path + "/space").raise_for_status().json()
    assert reverse == project_space(mapping, snapshot)
    write_json_atomic(output / "space.json", reverse)
    delivery = assess_delivery(snapshot, devices, mapping, projection, drawing_version=run["drawing_version"],
                               truth=truth.get("delivery"))
    write_json_atomic(output / "delivery.json", delivery)
    report["association_seconds"] = round(monotonic() - started - report["drawing_seconds"], 3)
    report["delivery"] = {key: value for key, value in delivery.items() if key != "strings"}
    write_json_atomic(output / "findings.json", association_findings(snapshot, devices, mapping))
    write_json_atomic(output / "mapping.json", mapping)
    write_json_atomic(output / "projection.json", projection)
    report["association"] = evaluate_association(mapping, projection, truth.get("association"))


def _record_views(record, args, blocks):
    if record["tool"] == "drawing_facts" and args.get("next_missing"):
        record["next_missing"] = True
    views = []
    for idx, block in enumerate(blocks[:-1]):
        if block["type"] != "text" or blocks[idx+1]["type"] != "image":
            continue
        meta = json.loads(block["text"])
        if meta.get("overlay") or "can_cite" not in meta:
            continue
        views.append({k: meta[k] for k in ("unit_id", "can_cite", "view_id") if k in meta})
    if views:
        record["views"] = views
        if record["tool"] == "drawing_facts":
            record.update(can_cite=views[0]["can_cite"], unit_id=views[0]["unit_id"])


def _view_metrics(trace):
    views = [view for row in trace for view in row.get("views", [])]
    receipts = [v["view_id"] for v in views if v["can_cite"] and "view_id" in v]
    return dict(original_views=len(views), first_original_seconds=next(
        (row["elapsed"] for row in trace if row.get("views")), None),
        citable_views=len(receipts), unique_citable_views=len(set(receipts)),
        next_missing_requests=sum(bool(row.get("next_missing")) for row in trace))


@pytest.mark.skipif(not os.getenv("PV_COLD_STATION"), reason="Opt-in local Pi station baseline")
def test_cold_start(isolated_services, monkeypatch):
    output = Path(os.environ["PV_COLD_OUTPUT"]).resolve()
    truth_path = os.getenv("PV_COLD_TRUTH")
    drawings, devices, truth = _inputs(Path(os.environ["PV_COLD_STATION"]), output, Path(truth_path) if truth_path else None)
    config = AgentSettings(booklet_runtime="pi", experience_dir=None, revision_finding=None, otel_enabled=False)
    pi_executable(config)
    settings = service._service_settings(isolated_services, "cold").model_copy(update=dict(config))
    report = dict(status="extracting", model=config.vlm_model, runtime=config.booklet_runtime, image=config.sandbox_image,
                  max_model_calls=config.max_model_calls, max_tool_calls=config.max_tool_calls,
                  recovery_max_attempts=settings.recovery_max_attempts,
                  timeout_seconds=config.task_timeout_seconds, actions={})

    invoke = BookletTools.invoke
    trace = []

    async def measure(tools, name, args, sandbox):
        before = monotonic()
        reply = await invoke(tools, name, args, sandbox)
        record = dict(tool=name, elapsed=round(monotonic() - started, 3), seconds=round(monotonic()-before, 3),
                      error="error" in reply, images=sum(b["type"] == "image" for b in reply.get("content", [])))
        if name == "view_unit" or name == "drawing_facts" and args.get("action") == "view":
            _record_views(record, args, reply.get("content", []))
        if name == "drawing_facts":
            record["action"] = args.get("action")
            if "code" in reply:
                record["error_code"] = reply["code"]
            if record["action"] in ("validate", "replay", "review") and "content" in reply:
                result = json.loads(reply["content"][0]["text"])
                if "fragment" in result:
                    record["fragment"] = True
                record.update(scope=args.get("scope"), previous="previous" in args,
                              problem_groups="problems" in result or "problems" in result.get("feedback", {}),
                              compared="delta" in result)
                record["issues"] = sorted(result.get("issue_counts") or {i["code"] for i in result.get("issues", [])})
                record["summary"] = result.get("summary", result.get("quality", {}).get("issues"))
                if "source_coverage" in result:
                    record["source_coverage"] = result["source_coverage"]
                record["digest"] = result.get("facts_digest")
                if result.get("issues") or result.get("examples"):
                    examples = result.get("issues") or [
                        dict(example, code=code) for code, example in result["examples"].items()]
                    record["locations"] = [{k: item[k] for k in (
                        "issue_id", "code", "fields", "targets", "next_views") if k in item}
                        for item in examples[:8]]
                record["requirements"] = result.get("requirements")
                record["receipt"] = any(k in result for k in ("replay_id", "review_id"))
        trace.append(record)
        write_json_atomic(output / "trace.json", trace)
        return reply

    monkeypatch.setattr(BookletTools, "invoke", measure)

    async def observe(root, *args, **kwargs):
        try:
            return await service.worker._load_runtime(root, *args, **kwargs)
        finally:
            audit = root / "actions.jsonl"
            if audit.exists():
                report["actions"][str(root.relative_to(settings.work_root))] = evaluation.summarize_actions(audit)
                report.setdefault("investigations", {})[str(root.relative_to(settings.work_root))] = investigation(
                    json.loads(line) for line in audit.read_text().splitlines() if line.strip())

    def fetch(owner, plant_id):
        assert owner == "integration" and plant_id == devices.plant_id and "drawing" in report
        return devices.raw

    store = service.Storage.store_association_experiment

    def retain(storage, run_id, folder):
        record = store(storage, run_id, folder)
        experiment = output / "experiment"
        experiment.mkdir(exist_ok=True)
        for name in record:
            (experiment / name).write_bytes((folder / name).read_bytes())
        data = json.loads((experiment / "report.json").read_bytes())
        report["association_experiment"] = {k: data.get(k) for k in ("status", "model_calls", "total_tokens")}
        return record

    monkeypatch.setattr(service.Storage, "store_association_experiment", retain)

    def investigate(context):
        write_json_atomic(output / "initial_findings.json",
                          association_findings(context.snapshot, context.devices, context.mapping))
        try:
            return worker._investigate_association(context)
        except service.worker.API_BOUNDARY_ERRORS as exc:
            report["investigation_error"] = type(exc).__name__
            raise

    service._install_worker(monkeypatch, settings, observe)
    worker = service.worker
    monkeypatch.setattr(worker, "_load_settings", lambda: settings)
    monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", replace(
        worker.DEFAULT_DEPENDENCIES, association_fetcher=fetch, association_investigator=investigate,
        job_enqueue=worker._enqueue_job))
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    started = monotonic()
    try:
        app = create_app(settings, repository=repo, storage=storage)
        with service.TestClient(app, headers={"Authorization": "Bearer cold"}) as client:
            _run(client, output, drawings, devices, truth, report)
            report["status"] = "evaluated"
    finally:
        if report["status"] != "evaluated":
            report["failed_stage"] = report["status"]
            report["status"] = "failed"
        storage.close()
        repo.engine.dispose()
        report["seconds"] = round(monotonic() - started, 3)
        report.update(_view_metrics(trace))
        report["replays"] = [t["receipt"] for t in trace if t.get("action") == "replay" and "receipt" in t]
        write_json_atomic(output / "report.json", report)


def test_cold_inputs_freeze_answers_without_uploading_them(tmp_path):
    import httpx

    station = tmp_path / "station"
    station.mkdir()
    (station / "a.pdf").write_bytes(b"pdf")
    (station / "b.dxf").write_bytes(b"dxf")
    (station / "analysis.py").write_text("old-script")
    answers = tmp_path / "truth.json"
    write_json_atomic(answers, {"topology": dict(modules=[dict(id="secret-panel", center=[15, 13])],
                                                strings=[dict(id="S", module_ids=["secret-panel"])])})
    output = tmp_path / "fresh"
    drawings, devices, truth = _inputs(station, output, answers)
    answers.write_text("{}")
    (station / "a.pdf").write_bytes(b"replaced")
    assert truth["topology"]["modules"][0]["id"] == "secret-panel"
    assert drawings == {"a.pdf": b"pdf", "b.dxf": b"dxf"}
    with pytest.raises(FileExistsError):
        _inputs(station, output, None)

    def accept(request):
        assert request.url.path == "/station-jobs"
        assert all(name in request.content for name in (b"a.pdf", b"b.dxf", b"booklets"))
        assert all(value not in request.content for value in (b"secret-panel", b"old-script", b"replaced", b"expected"))
        return httpx.Response(202)

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(accept)) as client:
        assert _upload(client, drawings, devices).status_code == 202


def test_scoring_requires_correct_published_snapshot_and_independent_truth(tmp_path):
    import httpx
    from test_association_integration import _drawing_snapshot
    from pv_topology.contracts.bundle import build_bundle

    snapshot = _drawing_snapshot()
    snapshot.evidence["sources"][0]["sha256"] = sha256(b"original").hexdigest()
    bundle = build_bundle("job", snapshot, "2026-12-22")
    manifest = bundle["manifest.json"]
    job = dict(job_id="job", version=manifest["version"], status="completed", progress={},
               manifest_sha256=sha256(encode(manifest)).hexdigest())
    truth = {"topology": dict(modules=[dict(id="M", center=[15, 13])], strings=[dict(id="S", module_ids=["M"])])}
    drawings = {"array.pdf": b"original"}

    def respond(request):
        return httpx.Response(200, json={"/jobs/job": job, "/jobs/job/download": bundle}[request.url.path])

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
        assert _drawing(client, tmp_path, "job", {}, drawings)[1]["metrics"] is None
        score = _drawing(client, tmp_path, "job", truth, drawings)[1]
        assert score["metrics"]["full_truth"]["strings"]["strict_matched"] == 1
        assert score["confirmed_membership"] == score["confirmed_order"] == 1
        with pytest.raises(AssertionError):
            _drawing(client, tmp_path, "job", truth, {"array.pdf": b"substitute"})
        job["manifest_sha256"] = "bad"
        with pytest.raises(AssertionError):
            _drawing(client, tmp_path, "job", truth, drawings)


def test_engineering_truth_rejects_different_input_before_upload(tmp_path):
    station = tmp_path / "station"
    station.mkdir()
    (station / "drawing.pdf").write_bytes(b"different")
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({"engineering": {"input_sha256": sha256(b"original").hexdigest()}}))
    with pytest.raises(ValueError, match="holdout does not match"):
        _inputs(station, tmp_path / "output", answers)


def test_cold_trace_distinguishes_originals_tiles_previews_and_reused_receipts():
    def meta(**values):
        return {"type": "text", "text": json.dumps(values)}

    image = {"type": "image"}
    rows = []
    for tool, elapsed, args, blocks in (
        ("view_unit", 1, {"overlay": True}, [meta(overlay=True, unit_id="U1", can_cite=False), image]),
        ("view_unit", 2, {}, [meta(unit_id="U1", can_cite=False), image, meta(unit_id="U2", error="budget"),
                             meta(unit_id="U3", can_cite=True, view_id="a"), image]),
        ("view_unit", 3, {}, [meta(unit_id="U2", can_cite=True, view_id="b", overlapping_tiles=2), image, image]),
        ("drawing_facts", 4, {"action": "view"}, [meta(unit_id="U2", can_cite=True, view_id="b"), image]),
        ("drawing_facts", 5, {"action": "view", "next_missing": True},
         [meta(unit_id="U1", can_cite=True, view_id="c"), image]),
        ("drawing_facts", 6, {"action": "view"}, [meta(unit_id="U4", can_cite=False, view_id="preview"), image]),
    ):
        row = dict(tool=tool, elapsed=elapsed)
        _record_views(row, args, blocks)
        rows.append(row)
    assert _view_metrics(rows) == dict(original_views=6, first_original_seconds=2, citable_views=4,
                                       unique_citable_views=3, next_missing_requests=1)
    assert _view_metrics(rows[:1])["first_original_seconds"] is None
