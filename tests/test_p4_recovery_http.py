"""Real-HTTP recovery and station-isolation regressions for P4-6."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from multiprocessing import get_context
import os
from pathlib import Path
import signal
import time
from threading import Event
from typing import Any

import pytest

if not os.environ.get("PV_TEST_PI_SANDBOX_DOMAIN"):
    pytest.skip("Pi integration sandbox not configured", allow_module_level=True)

pi_http = pytest.importorskip("test_pi_http")
service = pi_http.service
create_app = pi_http.create_app
from pv_service.storage import Storage
provider = pi_http.provider
isolated_services = pi_http.isolated_services


def _append_json(path: Path, record: dict[str, Any]) -> None:
    payload = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _tool_response(index: int, name: str, args: dict[str, Any], *, key: str) -> tuple[dict[str, Any], str]:
    return {
        "role": "assistant",
        "tool_calls": [{
            "index": 0,
            "id": f"{key}-{index}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }],
    }, "tool_calls"


def _tool_replies(request: dict[str, Any]) -> list[str]:
    return [item["content"] for item in request["messages"] if item["role"] == "tool"]


def _manifest_digest(bundle: dict[str, Any]) -> str:
    from pv_topology.contracts.drawing import encode

    return sha256(encode(bundle["manifest.json"])).hexdigest()


def _wait_job(
    client: Any,
    job_id: str,
    expected: set[str],
    deadline: float,
    *,
    workers: list[Any] | None = None,
) -> dict[str, Any]:
    while True:
        job = client.get(f"/jobs/{job_id}").raise_for_status().json()
        if job["status"] in expected:
            return job
        assert job["status"] not in service.worker.TERMINAL_STATUSES, job
        if workers is not None:
            assert all(worker.is_alive() for worker in workers), job
        assert time.monotonic() < deadline, job
        time.sleep(0.2)


def _stop_processes(processes: list[Any]) -> None:
    for process in processes:
        if process.is_alive():
            process.terminate()
    for process in processes:
        process.join(12)
        if process.is_alive():
            os.killpg(process.pid, signal.SIGKILL)
            process.join()


def _station_booklet(path: Path, inverter: str) -> None:
    import pymupdf

    from test_access_calibration import _table_section

    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        for y, number in [(40, 11), (100, 12)]:
            for x in (32, 60, 88, 116):
                page.draw_rect((x, y, x + 20, y + 10), color=(0.4, 0.4, 0.4), width=0.4)
            page.draw_line((25, y + 5), (145, y + 5), color=(0, 0.5, 0), width=0.65)
            page.insert_text((34, y), f"{inverter}-{number}(4)", fontsize=8)
            page.insert_text((19, y + 7), "+", fontsize=8)
            page.insert_text((147, y + 7), "-", fontsize=8)
        _table_section(doc.new_page(width=280, height=200), 15, inverter, [
            dict(mppt=f"MPPT{index}", terminal=str(index), string=str(10 + index), count=4)
            for index in (1, 2)
        ])
        doc.save(path)


def _station_devices(plant_id: str, inverter: str) -> dict[str, Any]:
    mppts = [
        dict(id=f"mppt-{plant_id}-{index}", mpptNo=index,
             strings=[dict(id=f"str-{plant_id}-{index}", stringNo=index, isMain=True, componentCount=4)])
        for index in (1, 2)
    ]
    tree = dict(plantId=plant_id, version="1",
                inverters=[dict(id=f"inv-{plant_id}", name=inverter, mppts=mppts)])
    return dict(plant_id=plant_id, result=dict(
        code=200, message="success", data=dict(ref_plant_id=plant_id, electrical_structure=tree)))


def _normalized_snapshot(snapshot: Any) -> dict[str, Any]:
    module_geometry = {row["uid"]: row["geometry"]["polygon"] for row in snapshot.topology["modules"]}
    devices = {
        row["uid"]: [level, row.get("original_code"), row.get("name")]
        for level in ("inverter", "mppt", "terminal")
        for row in snapshot.topology[level + "s"]
    }
    strings: list[dict[str, Any]] = []
    for item in snapshot.strings(1, 100)["items"]:
        series = item["series"]
        link = item["connection"]
        string = item["string"]
        targets: dict[str, Any] = {}
        if link is not None:
            for level in ("inverter", "mppt", "terminal"):
                target = link[level]
                targets[level] = [target["status"], target.get("method"), devices.get(target["target_uid"])]
            order = link.get("connection_order")
            targets["connection_order"] = None if order is None else [
                order.get("value"), order.get("status"), order.get("direction")
            ]
        strings.append({
            "code": string.get("code"),
            "original_code": string.get("original_code"),
            "declared_module_count": string.get("declared_module_count"),
            "ordered_modules": [module_geometry.get(uid) for uid in (series.get("ordered_module_uids") or [])],
            "confirmed_segments": [
                [module_geometry.get(uid) for uid in segment]
                for segment in series.get("confirmed_segments", [])
            ],
            "edge_count": len(series.get("edge_observations", [])),
            "targets": targets,
        })
    strings.sort(key=lambda row: (row["original_code"] or "", row["code"] or ""))
    issues = sorted(
        [issue.get("type"), issue.get("field"), issue.get("status"), issue.get("reason")]
        for issue in snapshot.issues["issues"]
    )
    return {"report": snapshot.report, "strings": strings, "issues": issues}


def _normalized_projection(snapshot: Any) -> dict[str, Any]:
    from pv_topology.contracts.association import associate, project
    from pv_topology.contracts.device_snapshot import read_devices
    from test_fact_delivery import devices

    device_tree = read_devices(devices(), "1")
    mapping = associate(snapshot, device_tree, drawing_version="normalized")
    projected = project(mapping, snapshot, device_tree)
    modules = {row["uid"]: row["geometry"]["polygon"] for row in snapshot.topology["modules"]}
    ports = []
    for inverter in projected["inverters"]:
        for mppt in inverter["mppts"]:
            for port in mppt["strings"]:
                attached = port.get("association") or {}
                ports.append({
                    "inverter": inverter["name"],
                    "mppt_no": mppt["mpptNo"],
                    "string_no": port["stringNo"],
                    "main": port["isMain"],
                    "component_count": port["componentCount"],
                    "status": attached.get("status"),
                    "original_code": attached.get("original_code"),
                    "connection_order": attached.get("connection_order"),
                    "effective_component_count": attached.get("effective_component_count"),
                    "modules": sorted(modules[uid] for uid in (attached.get("module_uids") or [])),
                })
    return {"summary": mapping["summary"], "ports": ports}


def _planned_recovery_worker(settings: Any, evidence: Path) -> None:
    os.setsid()
    os.environ.update(PV_JOB_LOCK_TTL_SECONDS="2", PV_JOB_MAX_RETRIES="0")
    worker = service.worker
    worker.celery_app.conf.update(broker_url=settings.redis_url, result_backend=settings.redis_url)

    def worker_settings() -> Any:
        return settings.model_copy(update={"work_root": settings.work_root / str(os.getpid())})

    class RecordingStorage(Storage):
        def publish(self, job_id: str, delivery: Any) -> dict[str, Any]:
            index = super().publish(job_id, delivery)
            _append_json(evidence / "published.jsonl", {
                "job_id": job_id, "version": index["version"], "pid": os.getpid(),
            })
            return index

    worker.DEFAULT_DEPENDENCIES = replace(
        worker.DEFAULT_DEPENDENCIES,
        settings_factory=worker_settings,
        storage_factory=lambda current: RecordingStorage(current),
    )
    original = worker._ProgressPublisher.mark
    tool_boundaries = {4: "long_script", 5: "draft_merge", 9: "review"}

    def mark(publisher: Any, status: str, data: dict[str, Any] | None = None, *, save: bool) -> None:
        original(publisher, status, data, save=save)
        payload = data if isinstance(data, dict) else {}
        boundary = None
        if status == "validating" and payload.get("publication"):
            boundary = "submit_before_publish"
        elif payload.get("checkpoint") == "pi_turn":
            budget_path = publisher.root / "task_budget.json"
            if budget_path.is_file():
                tool_calls = json.loads(budget_path.read_bytes())["role_calls"]["lead"]["tool_calls"]
                boundary = tool_boundaries.get(tool_calls)
        if boundary is None:
            return
        marker = evidence / f"{boundary}.json"
        if marker.exists():
            return
        budget_state = json.loads((publisher.root / "task_budget.json").read_bytes())
        lead_calls = budget_state["role_calls"]["lead"]
        checkpoints = sorted(publisher.root.glob("pi/attempt-*/checkpoint.zip"))
        record = {
            "boundary": boundary,
            "pid": os.getpid(),
            "attempt": publisher.attempt,
            "root": str(publisher.root),
            "model_calls": lead_calls["model_calls"],
            "tool_calls": lead_calls["tool_calls"],
            "checkpoint": sha256(checkpoints[-1].read_bytes()).hexdigest() if checkpoints else None,
            "accepted": (publisher.root / "accepted.json").is_file(),
            "publication": publisher.publication,
        }
        marker.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.kill(os.getpid(), signal.SIGKILL)

    worker._ProgressPublisher.mark = mark
    worker.celery_app.worker_main([
        "worker", "-P", "prefork", "-c", "2", "--without-mingle",
        "--without-gossip", "--without-heartbeat",
    ])


def _station_worker(settings: Any, evidence: Path) -> None:
    os.setsid()
    worker = service.worker
    pid = os.getpid()
    worker.celery_app.conf.update(broker_url=settings.redis_url, result_backend=settings.redis_url)

    class RecordingStorage(Storage):
        def publish(self, job_id: str, delivery: Any) -> dict[str, Any]:
            index = super().publish(job_id, delivery)
            _append_json(evidence / "published.jsonl", {
                "job_id": job_id, "version": index["version"], "pid": pid,
            })
            return index

    async def observe(root: Any, *args: Any, **kwargs: Any) -> Any:
        job_id = kwargs.get("thread_id")
        if job_id is None and len(args) > 4:
            job_id = args[4]
        record: dict[str, Any] = {"pid": pid, "job_id": job_id, "started": time.monotonic()}
        try:
            result = await worker._load_runtime(root, *args, **kwargs)
            record["delivered"] = bool(getattr(result, "delivery", None))
            return result
        except BaseException as exc:
            record["error"] = type(exc).__name__
            raise
        finally:
            record["ended"] = time.monotonic()
            _append_json(evidence / f"runtime-{pid}.jsonl", record)

    worker.DEFAULT_DEPENDENCIES = replace(
        worker.DEFAULT_DEPENDENCIES,
        settings_factory=lambda: settings.model_copy(update={"work_root": settings.work_root / str(pid)}),
        storage_factory=lambda current: RecordingStorage(current),
        runtime=observe,
    )
    worker.celery_app.worker_main([
        "worker", "-P", "solo", "-c", "1", "-n", f"pv-p4-{pid}@%h",
        "--without-mingle", "--without-gossip", "--without-heartbeat",
    ])


def _recovery_reply(draft: str, analysis: str, merge: str, calls: list[str]):
    def reply(request: dict[str, Any], _ignored: list[str]) -> tuple[dict[str, Any], str]:
        replies = _tool_replies(request)
        index = len(replies)
        name: str
        args: dict[str, Any]
        if index == 0:
            name, args = "write", {"path": "facts.json", "content": draft}
        elif index == 1:
            name, args = "write", {"path": "analysis.py", "content": analysis}
        elif index == 2:
            name, args = "write", {"path": "merge_facts.py", "content": merge}
        elif index == 3:
            name, args = "bash", {"command": "python analysis.py"}
        elif index == 4:
            name, args = "bash", {"command": "python merge_facts.py"}
        elif index == 5:
            name, args = "drawing_facts", {"action": "validate"}
        elif index in (6, 7):
            name, args = "drawing_facts", {"action": "view", "unit_id": f"U{index - 5}"}
        elif index == 8:
            validation = json.loads(replies[5])
            view_ids = [json.loads(replies[position])["view_id"] for position in (6, 7)]
            name, args = "drawing_facts", {
                "action": "review", "view_ids": view_ids,
                "facts_digest": validation["facts_digest"], "basis": "核对两页走线及接入表",
            }
        elif index == 9:
            review = json.loads(replies[8])
            assert review.get("review_id"), review
            name, args = "drawing_facts", {"action": "submit", "review_id": review["review_id"]}
        else:
            return {"role": "assistant", "content": "stop"}, "stop"
        if name == "write":
            calls.append("write:" + args["path"])
        elif name == "bash":
            calls.append("bash:" + args["command"])
        else:
            calls.append(args["action"])
        return _tool_response(index, name, args, key="recovery")

    return reply


def test_pi_http_recovers_at_each_planned_interrupt(
    isolated_services: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: Any,
) -> None:
    from celery import Celery
    from test_fact_delivery import access_pdf
    from pv_topology.contracts.bundle import read_bundle

    pdf = tmp_path / "station.pdf"
    facts = access_pdf(pdf, table=True)
    series = next(relation for relation in facts["relations"] if relation["id"] == "R1")
    series["order"]["value"] = list(reversed(series["order"]["value"]))
    series["membership"]["value"] = list(reversed(series["membership"]["value"]))
    raw = pdf.read_bytes()

    analysis = """import json
from pathlib import Path
import pymupdf

source = next(Path('/inputs').glob('*.pdf'))
with pymupdf.open(source) as pdf:
    boxes = [item['rect'] for item in pdf[0].get_drawings() if item['items'][0][0] == 're']
order = [f'M{index + 1}' for index in sorted(range(len(boxes)), key=lambda index: boxes[index].x0)]
Path('computed.json').write_text(json.dumps({'order': order, 'membership': order}))
"""
    merge = """import json
from pathlib import Path

facts = json.loads(Path('facts.json').read_text())
computed = json.loads(Path('computed.json').read_text())
series = next(relation for relation in facts['relations'] if relation['id'] == 'R1')
series['order']['value'] = computed['order']
series['membership']['value'] = computed['membership']
Path('facts.json').write_text(json.dumps(facts, ensure_ascii=False))
"""

    expected_calls = [
        "write:facts.json", "write:analysis.py", "write:merge_facts.py",
        "bash:python analysis.py", "bash:python merge_facts.py",
        "validate", "view", "view", "review", "submit",
    ]
    calls: list[str] = []
    url, _ = provider
    monkeypatch.setattr(pi_http, "_reply", _recovery_reply(json.dumps(facts, ensure_ascii=False), analysis, merge, calls))
    settings = pi_http._pi_settings(isolated_services, "test-only", url)
    service._install_worker(monkeypatch, settings, service.worker._load_runtime)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    workers: list[Any] = []
    try:
        baseline_app = create_app(settings, repository=repo, storage=storage)
        with service.TestClient(baseline_app, headers={"Authorization": "Bearer test-only"}) as client:
            response = client.post("/jobs", data={"project": "p4-baseline", "plant_id": "1"},
                                   files={"source": ("station.pdf", raw, "application/pdf")})
            assert response.status_code == 202, response.text
            baseline_job = response.json()
            assert baseline_job["status"] == "completed", baseline_job
            baseline_bundle = client.get(f"/jobs/{baseline_job['job_id']}/download").raise_for_status().json()
            baseline_snapshot = read_bundle(baseline_bundle)
            assert calls == expected_calls
            baseline_acceptance = baseline_job["acceptance"]
            assert baseline_acceptance["confirmed_fields"] == baseline_acceptance["required_fields"] > 0

        evidence = tmp_path / "recovery-evidence"
        evidence.mkdir()
        worker = get_context("spawn").Process(target=_planned_recovery_worker, args=(settings, evidence))
        worker.start()
        workers.append(worker)
        calls.clear()
        with Celery(broker=settings.redis_url, set_as_current=False) as producer:
            def enqueue(job_id: str) -> Any:
                return producer.send_task(service.worker.TASK_NAME, args=[job_id],
                                          queue=service.worker.celery_app.conf.task_default_queue)

            interrupted_app = create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
            with service.TestClient(interrupted_app, headers={"Authorization": "Bearer test-only"}) as client:
                response = client.post("/jobs", data={"project": "p4-recovery", "plant_id": "1"},
                                       files={"source": ("station.pdf", raw, "application/pdf")})
                assert response.status_code == 202, response.text
                job_id = response.json()["job_id"]
                deadline = time.monotonic() + max(120, settings.task_timeout_seconds * 2)
                interrupted_job = _wait_job(client, job_id, {"completed"}, deadline, workers=workers)
                assert interrupted_job["status"] == "completed", interrupted_job
                assert calls == expected_calls
                interrupted_bundle = client.get(f"/jobs/{job_id}/download").raise_for_status().json()
                interrupted_snapshot = read_bundle(interrupted_bundle)
                assert interrupted_job["manifest_sha256"] == _manifest_digest(interrupted_bundle)
                assert interrupted_job["version"] == interrupted_bundle["manifest.json"]["version"]
                assert client.get(f"/jobs/{job_id}/results").raise_for_status().json()["version"] == interrupted_job["version"]

        records = {
            boundary: json.loads((evidence / f"{boundary}.json").read_text(encoding="utf-8"))
            for boundary in ("long_script", "draft_merge", "review", "submit_before_publish")
        }
        expected_counts = {
            "long_script": (4, 4),
            "draft_merge": (5, 5),
            "review": (9, 9),
            "submit_before_publish": (10, 10),
        }
        for boundary, (model_calls, tool_calls) in expected_counts.items():
            record = records[boundary]
            assert (record["model_calls"], record["tool_calls"]) == (model_calls, tool_calls), record
            assert record["checkpoint"], record
            if boundary == "submit_before_publish":
                assert record["publication"], record
            else:
                assert not record["publication"], record
        assert records["submit_before_publish"]["accepted"] is True
        assert records["submit_before_publish"]["publication"]["version"] == interrupted_job["version"]
        assert len({record["attempt"] for record in records.values()}) == 4
        assert len({record["pid"] for record in records.values()}) == 4
        assert len({record["root"] for record in records.values()}) == 4
        publishes = _read_jsonl(evidence / "published.jsonl")
        assert len(publishes) == 1, publishes
        assert publishes[0]["job_id"] == job_id
        assert publishes[0]["version"] == interrupted_job["version"]
        assert publishes[0]["pid"] != records["submit_before_publish"]["pid"]

        assert _normalized_snapshot(interrupted_snapshot) == _normalized_snapshot(baseline_snapshot)
        assert _normalized_projection(interrupted_snapshot) == _normalized_projection(baseline_snapshot)
    finally:
        _stop_processes(workers)
        storage.close()
        repo.engine.dispose()


def test_pi_http_two_stations_reject_invalidated_submit_and_isolate_devices(
    isolated_services: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: Any,
) -> None:
    from celery import Celery
    from pv_service import association
    from pv_topology.contracts.bundle import read_bundle

    pdf_a = tmp_path / "a.pdf"
    pdf_b = tmp_path / "b.pdf"
    _station_booklet(pdf_a, "INV1")
    _station_booklet(pdf_b, "INV2")
    raw_a, raw_b = pdf_a.read_bytes(), pdf_b.read_bytes()
    digest_a, digest_b = sha256(raw_a).hexdigest(), sha256(raw_b).hexdigest()
    assert digest_a != digest_b

    ready = {"a": Event(), "b": Event()}
    release = {"a": Event(), "b": Event()}
    station_calls: dict[str, list[str]] = {"a": [], "b": []}
    url, _ = provider
    original_reply = pi_http._reply

    def coordinated_reply(request: dict[str, Any], _ignored: list[str]) -> tuple[dict[str, Any], str]:
        text = json.dumps(request["messages"], ensure_ascii=False)
        station_a = "station-a.pdf" in text
        station_b = "station-b.pdf" in text
        assert station_a != station_b
        station = "a" if station_a else "b"
        index = len(_tool_replies(request))
        if index == 7:
            ready[station].set()
            assert release[station].wait(90), f"Timed out waiting to release station {station}"
        return original_reply(request, station_calls[station])

    monkeypatch.setattr(pi_http, "_reply", coordinated_reply)
    settings = pi_http._pi_settings(isolated_services, "test-only", url)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    evidence = tmp_path / "station-evidence"
    evidence.mkdir()
    workers = [get_context("spawn").Process(target=_station_worker, args=(settings, evidence)) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        with Celery(broker=settings.redis_url, set_as_current=False) as producer:
            def enqueue(job_id: str) -> Any:
                return producer.send_task(service.worker.TASK_NAME, args=[job_id],
                                          queue=service.worker.celery_app.conf.task_default_queue)

            app = create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
            with service.TestClient(app, headers={"Authorization": "Bearer test-only"}) as client:
                response_a = client.post(
                    "/jobs", data={"project": "p4-station-a", "plant_id": "1"},
                    files={"source": ("station-a.pdf", raw_a, "application/pdf")},
                )
                response_b = client.post(
                    "/jobs", data={"project": "p4-station-b", "plant_id": "2"},
                    files={"source": ("station-b.pdf", raw_b, "application/pdf")},
                )
                assert response_a.status_code == response_b.status_code == 202
                job_a = response_a.json()["job_id"]
                job_b = response_b.json()["job_id"]
                deadline = time.monotonic() + settings.task_timeout_seconds
                while not (ready["a"].is_set() and ready["b"].is_set()):
                    for station, job_id in (("a", job_a), ("b", job_b)):
                        current = client.get(f"/jobs/{job_id}").raise_for_status().json()
                        assert not (current["status"] in service.worker.TERMINAL_STATUSES
                                    and not ready[station].is_set()), current
                    assert all(worker.is_alive() for worker in workers)
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
                stale_attempt = repo.get(job_a)["attempt"]
                assert stale_attempt

                cancelled = client.post(f"/jobs/{job_a}/cancel")
                assert cancelled.status_code == 200, cancelled.text
                assert cancelled.json()["status"] == "cancelled"
                assert repo.get(job_a)["attempt"] is None
                release["a"].set()

                while True:
                    runtime_events = [
                        row for path in evidence.glob("runtime-*.jsonl") for row in _read_jsonl(path)
                        if row.get("job_id") == job_a
                    ]
                    if runtime_events:
                        assert runtime_events[-1].get("error") == "AttemptLost", runtime_events[-1]
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
                current_a = client.get(f"/jobs/{job_a}").raise_for_status().json()
                assert current_a["status"] == "cancelled" and current_a["version"] is None
                assert client.get(f"/jobs/{job_a}/download").status_code == 409
                assert not [row for row in _read_jsonl(evidence / "published.jsonl") if row["job_id"] == job_a]

                release["b"].set()
                final_b = _wait_job(client, job_b, {"completed"}, deadline + 60, workers=workers)
                assert final_b["status"] == "completed", final_b
                assert final_b["acceptance"]["confirmed_fields"] == final_b["acceptance"]["required_fields"] == 16
                assert client.get(f"/jobs/{job_a}").raise_for_status().json()["status"] == "cancelled"

                bundle = client.get(f"/jobs/{job_b}/download").raise_for_status().json()
                snapshot = read_bundle(bundle)
                assert bundle["manifest.json"]["job_id"] == job_b
                assert bundle["manifest.json"]["version"] == final_b["version"]
                assert final_b["manifest_sha256"] == _manifest_digest(bundle)
                assert client.get(f"/jobs/{job_b}/results").raise_for_status().json()["version"] == final_b["version"]
                source, = snapshot.evidence["sources"]
                assert source["sha256"] == digest_b
                assert snapshot.topology["inverters"][0]["original_code"] == "INV2"
                serialized = json.dumps(bundle, ensure_ascii=False)
                assert job_a not in serialized and digest_a not in serialized and "INV1" not in serialized
                assert station_calls == {
                    "a": ["run_engine", "from_engine", "bash", "validate", "view", "view", "review", "submit"],
                    "b": ["run_engine", "from_engine", "bash", "validate", "view", "view", "review", "submit"],
                }

            publishes = _read_jsonl(evidence / "published.jsonl")
            assert len(publishes) == 1 and publishes[0]["job_id"] == job_b, publishes
            runtime_rows = [row for path in evidence.glob("runtime-*.jsonl") for row in _read_jsonl(path)]
            assert {row["job_id"] for row in runtime_rows} == {job_a, job_b}
            assert {row["pid"] for row in runtime_rows if row.get("delivered") is True} == {
                publishes[0]["pid"]
            }

            fetched: list[tuple[str, str]] = []

            def fetch(owner: str, plant_id: str) -> dict[str, Any]:
                fetched.append((owner, plant_id))
                assert plant_id == "2", plant_id
                return _station_devices("2", "INV2")

            monkeypatch.setattr(association, "fetch_devices", fetch)
            service._install_worker(monkeypatch, settings, service.worker._load_runtime)
            association_app = create_app(settings, repository=repo, storage=storage)
            with service.TestClient(association_app, headers={"Authorization": "Bearer test-only"}) as client:
                response = client.post("/plants/2/associations", data={"drawing_job_id": job_b})
                assert response.status_code == 202, response.text
                run = client.get("/associations/" + response.json()["run_id"]).raise_for_status().json()
                assert run["status"] == "completed", run
                mapping = client.get("/mappings/" + run["mapping_id"]).raise_for_status().json()
                assert mapping["plant_id"] == "2"
                assert mapping["drawing_version"] == final_b["version"]
                projection = client.get("/mappings/" + run["mapping_id"] + "/devices").raise_for_status().json()
                assert projection["plantId"] == "2"
                assert [row["name"] for row in projection["inverters"]] == ["INV2"]
                attached = [
                    port for inverter in projection["inverters"] for mppt in inverter["mppts"]
                    for port in mppt["strings"] if (port.get("association") or {}).get("status") == "confirmed"
                ]
                assert len(attached) == 2
                assert all(port["association"]["original_code"].startswith("INV2-") for port in attached)
                projected_text = json.dumps(projection, ensure_ascii=False)
                assert job_a not in projected_text and digest_a not in projected_text and "INV1" not in projected_text

                response = client.post("/plants/1/associations", data={"drawing_job_id": job_a})
                assert response.status_code == 409, response.text
                assert fetched == [("integration", "2")]
    finally:
        for event in release.values():
            event.set()
        _stop_processes(workers)
        storage.close()
        repo.engine.dispose()
