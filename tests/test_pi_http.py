"""Opt-in HTTP regression with real Pi and OpenSandbox, local model and device fixtures."""

from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from multiprocessing import get_context
import os
import signal
import time
from threading import Thread

import pytest

if not os.environ.get("PV_TEST_PI_SANDBOX_DOMAIN"):
    pytest.skip("Pi integration sandbox not configured", allow_module_level=True)

service = pytest.importorskip("test_service_integration")
from pv_service import association
from pv_service.api import create_app
from test_agent_automatic_delivery import booklet

isolated_services = service.isolated_services

def _reply(request, calls):
    replies = [item["content"] for item in request["messages"] if item["role"] == "tool"]
    names = sorted(tool["function"]["name"] for tool in request["tools"])
    index = len(replies)
    name = "drawing_facts"
    if index == 0:
        name, args = "run_engine", {}
    elif index == 1:
        assert "drawing_facts" in names and "extract" in names
        assert "request_delivery" not in names and "confirm_booklet" not in names
        args = {"action": "from_engine"}
    elif index == 2:
        name, args = "bash", {"command": "cp " + json.loads(replies[1])["file"] + " facts.json"}
    elif index == 3:
        args = {"action": "validate"}
    elif index in (4, 5):
        args = {"action": "view", "unit_id": "U" + str(index - 3)}
    elif index == 6:
        args = {"action": "review", "view_ids": [json.loads(replies[k])["view_id"] for k in (4, 5)],
                "facts_digest": json.loads(replies[3])["facts_digest"], "basis": "复核两页接入和走线"}
    elif index == 7:
        args = {"action": "submit", "review_id": json.loads(replies[6])["review_id"]}
    else:
        return {"role": "assistant", "content": "stop"}, "stop"
    calls.append(args.get("action", name))
    tool = {"index": 0, "id": f"call_{index}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}
    return {"role": "assistant", "tool_calls": [tool]}, "tool_calls"


@pytest.fixture
def provider():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["content-length"])))
            delta, finish = _reply(request, calls)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part, reason in [(delta, None), ({}, finish)]:
                chunk = {"id": f"test{len(calls)}", "object": "chat.completion.chunk", "model": "test", "created": 1,
                         "choices": [{"delta": part, "index": 0, "finish_reason": reason}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            thread.join()


def _pi_settings(isolated_services, token, url):
    from pydantic import SecretStr

    return service._service_settings(isolated_services, token).model_copy(update=dict(
        sandbox_domain=os.environ["PV_TEST_PI_SANDBOX_DOMAIN"], sandbox_key=SecretStr(os.environ["PV_SANDBOX_KEY"]),
        sandbox_image=os.environ["PV_SANDBOX_IMAGE"], vlm_api_key=SecretStr("fake"), vlm_model="test",
        vlm_base_url=url, task_timeout_seconds=100, booklet_runtime="pi", recovery_delay_seconds=0,
        recovery_max_attempts=1))


def test_pi_http_delivery_and_mapping(isolated_services, monkeypatch, tmp_path, provider):
    from pv_agent.delivery import Review
    from pv_topology.contracts.bundle import read_bundle

    async def drop_memory(*args, **kwargs):
        result = await service.worker._load_runtime(*args, **kwargs)
        if result.delivery:
            (tmp_path / "accepted-version").write_text(result.delivery.version)
            return Review([])
        return result

    def save(name, data):
        (tmp_path / (name + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return data

    mppts = [dict(id=f"mppt{i}", mpptNo=i,
                  strings=[dict(id=f"str{i}", stringNo=i, isMain=True, componentCount=4)]) for i in (1, 2)]
    tree = dict(plantId="1", version="1", inverters=[dict(id="inv1", name="INV1", mppts=mppts)])
    devices = save("synthetic-devices", dict(plant_id="1", result=dict(
        code=200, message="success", data=dict(ref_plant_id="1", electrical_structure=tree))))
    monkeypatch.setattr(association, "fetch_devices", lambda owner, plant_id: devices)
    booklet(tmp_path / "book.pdf")
    url, calls = provider
    token = "test-only"
    settings = _pi_settings(isolated_services, token, url)
    service._install_worker(monkeypatch, settings, drop_memory)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    app = create_app(settings, repository=repo, storage=storage)
    try:
        with service.TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
            response = client.post("/jobs", data={"project": "pi-test", "plant_id": "1"},
                                   files={"source": ("drawing.pdf", (tmp_path / "book.pdf").read_bytes(), "application/pdf")})
            assert response.status_code == 202, response.text
            save("calls", calls)
            assert calls == ["run_engine", "from_engine", "bash", "validate", "view", "view", "review", "submit"]
            job = save("job", response.json())
            assert job["status"] == "completed", job
            assert job["version"] == (tmp_path / "accepted-version").read_text()
            job_id = job["job_id"]
            result = save("result", client.get(f"/jobs/{job_id}/results").json())
            bundle = save("bundle", client.get(f"/jobs/{job_id}/download").json())
            assert result["version"] == job["version"] == bundle["manifest.json"]["version"]
            assert read_bundle(bundle).strings(1, 2)["items"] == result["items"]
            proof, = read_bundle(bundle).evidence["source_reviews"]
            base = storage.fact_baseline(job_id, repo.get(job_id)["index"], proof)
            proof_id = base["facts"]["computations"][0]["proof_id"]
            assert f"engine-{proof_id}.json" in proof["archive"]
            assert not (settings.work_root / job_id).exists()
            response = client.post("/plants/1/associations", data={"drawing_job_id": job_id})
            assert response.status_code == 202, response.text
            run = save("association", client.get("/associations/" + response.json()["run_id"]).json())
            assert run["status"] == "completed", run
            path = "/mappings/" + run["mapping_id"]
            mapping = save("mapping", client.get(path).json())
            assert mapping["drawing_version"] == job["version"]
            assert mapping["summary"]["confirmed_strings"] == 2
            projection = save("projection", client.get(path + "/devices").json())
            attached = [mppt["strings"][0]["association"] for mppt in projection["inverters"][0]["mppts"]]
            assert [len(row["module_uids"]) for row in attached] == [4, 4]
            assert all(set(row["module_uids"]) == set(row["component_ids_by_module_uid"]) for row in attached)
            assert len({uid for row in attached for uid in row["component_ids_by_module_uid"].values()}) == 8
    finally:
        storage.close()
        repo.engine.dispose()


def _crashing_worker(settings, evidence):
    """Lose a prefork child after the Pi checkpoint, then again just before publication."""
    os.setsid()
    os.environ.update(PV_JOB_LOCK_TTL_SECONDS="8", PV_JOB_MAX_RETRIES="0")
    worker = service.worker
    worker.celery_app.conf.update(broker_url=settings.redis_url, result_backend=settings.redis_url)

    def worker_settings():
        return settings.model_copy(update={"work_root": settings.work_root / str(os.getpid())})

    worker.DEFAULT_DEPENDENCIES = replace(worker.DEFAULT_DEPENDENCIES, settings_factory=worker_settings)
    original = worker._ProgressPublisher.mark
    evicted = settings.work_root / "evicted"

    turns = 0

    def mark(publisher, status, data=None, *, save):
        nonlocal turns
        original(publisher, status, data, save=save)
        if status == "validating" and data == {"problem_count": 0}:
            saved = publisher.repository.get(publisher.job_id)
            state = dict(pid=os.getpid(), attempt=publisher.attempt, root=str(publisher.root),
                         publication=saved["progress"]["publication"],
                         recovery=publisher.repository.recovery_point(publisher.job_id))
            if not (evidence / "accepted.json").exists():
                publisher.root.rename(settings.work_root / "accepted")
                (evidence / "accepted.json").write_text(json.dumps(state))
                os.kill(os.getpid(), signal.SIGKILL)
            (evidence / "publishing.json").write_text(json.dumps(state))
        if data and data.get("checkpoint") == "pi_turn":
            turns += 1
        # Lose the worker immediately after bash, before the next model response.
        interrupt = turns == 6 and not evicted.exists()
        if not interrupt and not (status == "running" and data == {} and not save and evicted.exists()
                                  and not (evidence / "restored.json").exists()):
            return
        repo, job_id = publisher.repository, publisher.job_id
        checkpoint, = publisher.root.glob("pi/attempt-*/checkpoint.zip")
        state = dict(pid=os.getpid(), attempt=publisher.attempt, root=str(publisher.root),
                     recovery=repo.recovery_point(job_id),
                     calls=json.loads((publisher.root / "task_budget.json").read_bytes())["role_calls"],
                     checkpoint=sha256(checkpoint.read_bytes()).hexdigest())
        if interrupt:
            publisher.root.rename(evicted)
            (evidence / "lost.json").write_text(json.dumps(state))
            os.kill(os.getpid(), signal.SIGKILL)
        old = json.loads((evidence / "lost.json").read_text())
        state["stale_write"] = repo.progress(job_id, old["attempt"], "running", {"stale": True})
        (evidence / "restored.json").write_text(json.dumps(state))

    worker._ProgressPublisher.mark = mark
    worker.celery_app.worker_main(["worker", "-P", "prefork", "-c", "2", "--without-mingle",
                                   "--without-gossip", "--without-heartbeat"])


def test_pi_redelivery_resumes_after_process_loss(isolated_services, tmp_path, provider):
    from celery import Celery
    from pv_topology.contracts.bundle import read_bundle

    url, calls = provider
    settings = _pi_settings(isolated_services, "test", url)
    booklet(tmp_path / "book.pdf")
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    worker = get_context("spawn").Process(target=_crashing_worker, args=(settings, tmp_path))
    worker.start()
    try:
        with Celery(broker=settings.redis_url, set_as_current=False) as producer:
            def enqueue(job_id):
                return producer.send_task(service.worker.TASK_NAME, args=[job_id],
                                          queue=service.worker.celery_app.conf.task_default_queue)

            app = create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
            with service.TestClient(app, headers={"Authorization": "Bearer test"}) as client:
                response = client.post("/jobs", data={"project": "failover", "plant_id": "1"},
                                       files={"source": ("drawing.pdf", (tmp_path / "book.pdf").read_bytes(),
                                                         "application/pdf")})
                assert response.status_code == 202
                path = "/jobs/" + response.json()["job_id"]
                deadline = time.monotonic() + settings.task_timeout_seconds
                while True:
                    job = client.get(path).json()
                    if job["status"] in service.worker.TERMINAL_STATUSES:
                        break
                    assert worker.is_alive() and time.monotonic() < deadline, job
                    time.sleep(0.25)
                assert job["status"] == "completed", job
                assert job["acceptance"]["required_fields"] == job["acceptance"]["confirmed_fields"] == 16
                bundle = read_bundle(client.get(path + "/download").json())
                assert bundle.strings(1, 2)["items"] == client.get(path + "/results").json()["items"]
        lost = json.loads((tmp_path / "lost.json").read_text())
        restored = json.loads((tmp_path / "restored.json").read_text())
        assert lost["pid"] != restored["pid"] and lost["attempt"] != restored["attempt"]
        assert lost["root"] != restored["root"]
        assert lost["recovery"] and lost["recovery"] == restored["recovery"]
        assert lost["checkpoint"] == restored["checkpoint"]
        assert lost["calls"] == restored["calls"]
        assert lost["calls"]["lead"] == dict(model_calls=6, tool_calls=6)
        assert not restored["stale_write"]
        accepted = json.loads((tmp_path / "accepted.json").read_text())
        publishing = json.loads((tmp_path / "publishing.json").read_text())
        assert accepted["pid"] != publishing["pid"] and accepted["attempt"] != publishing["attempt"]
        assert accepted["root"] != publishing["root"]
        assert accepted["recovery"] == publishing["recovery"]
        assert accepted["publication"] == publishing["publication"]
        assert accepted["publication"]["version"] == job["version"]
        assert sum(call == "submit" for call in calls) == 1
        assert sum(call == "bash" for call in calls) == 1
    finally:
        worker.terminate()
        worker.join(12)
        if worker.is_alive():
            os.killpg(worker.pid, signal.SIGKILL)
            worker.join()
        storage.close()
        repo.engine.dispose()


def _parallel_worker(settings, evidence):
    os.setsid()
    worker = service.worker
    pid = os.getpid()
    settings = settings.model_copy(update={"work_root": settings.work_root / str(pid)})
    worker.celery_app.conf.update(broker_url=settings.redis_url, result_backend=settings.redis_url)

    async def observe(root, *args, **kwargs):
        started = time.monotonic()
        try:
            return await worker._load_runtime(root, *args, **kwargs)
        finally:
            record = dict(pid=pid, root=str(root), started=started, ended=time.monotonic())
            with (evidence / f"{pid}.jsonl").open("a") as stream:
                stream.write(json.dumps(record) + "\n")

    worker.DEFAULT_DEPENDENCIES = replace(worker.DEFAULT_DEPENDENCIES, settings_factory=lambda: settings, runtime=observe)
    worker.celery_app.worker_main(["worker", "-P", "solo", "-c", "1", "-n", f"pv-{pid}@%h",
                                   "--without-mingle", "--without-gossip", "--without-heartbeat"])


def test_two_pi_workers_consume_one_queue_without_sharing_drawings(isolated_services, tmp_path, provider):
    from celery import Celery
    from pv_topology.contracts.bundle import read_bundle

    url, calls = provider
    settings = _pi_settings(isolated_services, "test", url)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    workers = [get_context("spawn").Process(target=_parallel_worker, args=(settings, tmp_path)) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        with Celery(broker=settings.redis_url, set_as_current=False) as producer:
            def enqueue(job_id):
                return producer.send_task(service.worker.TASK_NAME, args=[job_id],
                                          queue=service.worker.celery_app.conf.task_default_queue)

            app = create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
            with service.TestClient(app, headers={"Authorization": "Bearer test"}) as client:
                jobs = {}
                for i in range(2):
                    pdf = tmp_path / f"book{i}.pdf"
                    booklet(pdf)
                    raw = pdf.read_bytes()
                    response = client.post("/jobs", data={"project": f"parallel-{i}", "plant_id": str(i+1)},
                                           files={"source": ("drawing.pdf", raw, "application/pdf")})
                    assert response.status_code == 202
                    jobs[response.json()["job_id"]] = sha256(raw).hexdigest()
                assert len(set(jobs.values())) == 2
                deadline = time.monotonic() + settings.task_timeout_seconds * 2
                for job_id, digest in jobs.items():
                    path = "/jobs/" + job_id
                    while True:
                        job = client.get(path).raise_for_status().json()
                        if job["status"] in service.worker.TERMINAL_STATUSES:
                            break
                        assert all(w.is_alive() for w in workers) and time.monotonic() < deadline, job
                        time.sleep(0.25)
                    assert job["status"] == "completed", job
                    bundle = client.get(path + "/download").raise_for_status().json()
                    assert bundle["manifest.json"]["job_id"] == job_id
                    source, = read_bundle(bundle).evidence["sources"]
                    assert source["sha256"] == digest
        runs = [json.loads(line) for p in tmp_path.glob("*.jsonl") for line in p.read_text().splitlines()]
        assert {r["pid"] for r in runs} == {w.pid for w in workers}
        assert any(a["pid"] != b["pid"] and max(a["started"], b["started"]) < min(a["ended"], b["ended"])
                   for a in runs for b in runs)
        assert sum(call == "submit" for call in calls) == 2
    finally:
        for worker in workers:
            worker.terminate()
        for worker in workers:
            worker.join(12)
            if worker.is_alive():
                os.killpg(worker.pid, signal.SIGKILL)
                worker.join()
        storage.close()
        repo.engine.dispose()


@pytest.mark.parametrize(("split", "revise"), [(False, False), (True, False), (True, True)],
                         ids=["single", "station", "revision"])
def test_fact_delivery_and_device_gate(isolated_services, monkeypatch, tmp_path, provider, split, revise):
    import pymupdf
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from test_fact_delivery import access_pdf, devices
    from pv_topology.contracts.bundle import read_bundle

    pdf = tmp_path / "drawing.pdf"
    doc = access_pdf(pdf, table=not revise)
    if revise:
        # The first draft cites only a headerless note. The revision also locates the printed branch.
        with pymupdf.open(pdf) as original:
            original[1].insert_text((5, 17), "INV1 -> MPPT1 -> DC2 -> Q1-01", fontsize=9)
            original.saveIncr()
        doc["evidence"][-1]["bbox"] = [0, 30, 200, 70]
    filenames = ["drawing.pdf"]
    endpoint = "/jobs"
    files = {"source": ("drawing.pdf", pdf.read_bytes(), "application/pdf")}
    if split:
        endpoint = "/station-jobs"
        manifest = dict(booklets=[dict(booklet_id=name, source=f"{name}.pdf", references=[])
                                  for name in ("wiring", "access")])
        files = [("manifest", ("station.json", json.dumps(manifest).encode(), "application/json"))]
        originals = {}
        filenames.append("ref0.pdf")
        with pymupdf.open(pdf) as original:
            for i, item in enumerate(manifest["booklets"]):
                with pymupdf.open() as part:
                    part.insert_pdf(original, from_page=i, to_page=i)
                    data = part.tobytes()
                (tmp_path / item["source"]).write_bytes(data)
                files.append(("drawings", (item["source"], data, "application/pdf")))
                originals["main" if i == 0 else "ref1"] = (filenames[i], data, None)
        doc["inventory_id"] = DrawingInventory.from_sources(originals).inventory_id
        doc["survey"][1]["unit_id"] = doc["evidence"][-1]["unit_id"] = "ref1-U1"

    if revise:
        doc["objects"][4]["original_code"] = "MPPT2"
        next(o for o in doc["objects"] if o["kind"] == "terminal")["usage_status"] = "unknown"

    def unexpected(*args, **kwargs):
        raise AssertionError("No engine tools were requested")

    monkeypatch.setattr("pv_topology.tools.booklet.pdf_candidates", unexpected)
    monkeypatch.setattr("pv_topology.interfaces.local.trial_plan", unexpected)
    doc["computations"] = [dict(id="route", archive="scripts", argv=["python", "analysis.py"],
                                lock="sandbox", inputs=filenames, outputs=["computed.json"],
                                fact_paths=["/relations/R1/order"])]
    source = """import json, pymupdf
pdf = pymupdf.open('/inputs/drawing.pdf')
boxes = [p['rect'] for p in pdf[0].get_drawings() if p['items'][0][0] == 're']
order = sorted(range(len(boxes)), key=lambda i: boxes[i].x0)
json.dump({'/relations/R1/order': [f'M{i+1}' for i in order]}, open('computed.json', 'w'))
"""

    def reply(request, calls):
        prompt = str(request["messages"])
        if revise and "candidate_device_strings" in prompt and '"task_id":"T1"' in prompt.replace(" ", ""):
            assert "image_url" in prompt
            calls.append("candidate_review")
            answer = dict(reviews=[dict(task_id="T1", decision="retain", evidence_uids=["E1"],
                                        basis="原图无端子表头，单独保留候选")])
            return dict(role="assistant", content=json.dumps(answer)), "stop"
        if revise and "requested_fields" in prompt:
            assert "image_url" in prompt
            if '"declared_drawing_mppt_no":2' in prompt.replace(" ", ""):
                assert '"requested_fields":["revision"]' in prompt.replace(" ", "")
                calls.append("discrepancy")
                answer = dict(revision=dict(drawing_uids=["S1"], evidence_uids=["E1", "E2"],
                                            field="drawing_mppt_no", observed=1, reason="端子表标注 MPPT1"))
            else:
                assert '"requested_fields":["order"]' in prompt.replace(" ", "")
                calls.append("rechecked")
                answer = dict(orders=[dict(string_uid="S1", number=1, evidence_uids=["E1", "E2"],
                                           basis="唯一接入的组串，排位第一")], labels=[], unresolved=[])
            return dict(role="assistant", content=json.dumps(answer)), "stop"
        correcting = "/inputs/parent.json" in prompt
        replies = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        i = len(replies)
        if split and not replies:
            prompt = str(request["messages"])
            assert all(name in prompt for name in ("wiring.pdf", "access.pdf", "ref1-U1", "/inputs/ref0.pdf"))
        actions = [("write", dict(path="facts.json", content=json.dumps(doc))),
                   ("write", dict(path="analysis.py", content=source)),
                   ("drawing_facts", dict(action="view", unit_id="U1")),
                   ("drawing_facts", dict(action="view", unit_id=doc["survey"][1]["unit_id"])),
                   ("drawing_facts", dict(action="replay"))]
        if correcting:
            assert revise and job["version"] in prompt
            script = ("import json; f=json.load(open('/inputs/parent.json')); "
                      "assert f['objects'][0] and f['parent'] is None; "
                      "next(o for o in f['objects'] if o['kind']=='mppt')['original_code']='MPPT1'; "
                      "a=next(e for e in f['evidence'] if e['id']=='A'); a['bbox']=[0,0,200,70]; "
                      "a['observation']='INV1 -> MPPT1 -> DC2 -> Q1-01'; "
                      f"f['parent']={job['version']!r}; json.dump(f, open('facts.json','w'))")
            actions[0] = ("bash", dict(command=f"python - <<'PY'\n{script}\nPY"))
        if i >= 5:
            replay = json.loads(replies[4])
            views = [json.loads(r)["view_id"] for r in replies[2:4]]
            actions.append(("drawing_facts", dict(action="review", view_ids=views, basis="核对两页",
                                                   difference_basis="原图端子表实际为 MPPT1" if correcting else "",
                                                   facts_digest=replay["facts_digest"], replay_id=replay["replay_id"])))
        if i >= 6:
            actions.append(("drawing_facts", dict(action="submit", review_id=json.loads(replies[5])["review_id"],
                                                   replay_id=json.loads(replies[4])["replay_id"])))
        if i >= len(actions):
            return {"role": "assistant", "content": "submission failed"}, "stop"
        name, args = actions[i]
        calls.append(args.get("action", name))
        tool = dict(index=0, id=f"call_{i}", type="function", function=dict(name=name, arguments=json.dumps(args)))
        return dict(role="assistant", tool_calls=[tool]), "tool_calls"

    def fetch(owner, plant_id):
        calls.append("devices")
        payload = devices()
        if calls.count("devices") == 2:
            tree = payload["result"]["data"]["electrical_structure"]
            tree["version"] = "2"
            first, second = tree["inverters"][0]["mppts"][0]["strings"]
            first.update(isMain=True, componentCount=2)
            second.update(isMain=False, componentCount=0)
        return payload

    url, calls = provider
    monkeypatch.setitem(globals(), "_reply", reply)
    monkeypatch.setattr(association, "fetch_devices", fetch)
    token = "test-only"
    settings = _pi_settings(isolated_services, token, url)
    async def lose_in_memory_result(*args, **kwargs):
        from pv_agent.delivery import Review

        result = await service.worker._load_runtime(*args, **kwargs)
        assert result.delivery, result.problems
        root = args[0]
        assert len(list((root / "pi").glob("attempt-*"))) == 1
        assert not (root / "booklets").exists()
        assert not list((root / "runs").glob("*/units.json"))
        (tmp_path / "inventory.json").write_bytes((root / "booklet.json").read_bytes())
        calls.append("discard_in_memory_result")
        return Review([])

    service._install_worker(monkeypatch, settings, lose_in_memory_result)
    if revise:
        worker = service.worker
        monkeypatch.setattr(worker, "_load_settings", lambda: settings)
        monkeypatch.setattr(worker, "DEFAULT_DEPENDENCIES", replace(
            worker.DEFAULT_DEPENDENCIES, association_investigator=worker._investigate_association,
            job_enqueue=worker._enqueue_job))
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    app = create_app(settings, repository=repo, storage=storage)

    def save(name, data):
        (tmp_path / (name + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return data

    try:
        with service.TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
            response = client.post(endpoint, data={"project": "facts", "plant_id": "1"}, files=files)
            assert response.status_code == 202, response.text
            job = save("job", response.json())
            assert job["status"] == "completed", (job, calls)
            job_id = job["job_id"]
            assert not (settings.work_root / job_id).exists()
            bundle = save("bundle", client.get(f"/jobs/{job_id}/download").json())
            assert len(bundle) == 5
            snapshot = read_bundle(bundle)
            proof, = snapshot.evidence["source_reviews"]
            assert proof["replay_id"]
            if split:
                assert job["progress"]["total_booklets"] == job["progress"]["completed_booklets"] == 2
                assert {(row["booklet_id"], row["role"]) for row in snapshot.evidence["sources"]} == {
                    ("wiring", "main"), ("access", "main")}
                assert snapshot.report["coverage"]["total_units"] == 2
            assert "model_confirmation" not in snapshot.evidence
            assert job["acceptance"]["required_fields"] == job["acceptance"]["reviewed_fields"] == 8
            if revise:
                # The parent has a headerless annotation, so the device inquiry must recheck it.
                assert job["acceptance"]["confirmed_fields"] == 2
                assert job["acceptance"]["not_checked_fields"] == 6
                assert job["acceptance"]["source_checked_fields"] == 2
                assert proof["requirements"] == dict(total=8, confirmed=2, not_checked=6, unresolved=0,
                                                      missing=0, contradicted=0)
            else:
                assert job["acceptance"]["confirmed_fields"] == 8
                assert proof["requirements"] == dict(total=8, confirmed=8, unresolved=0, missing=0, contradicted=0)
            assert calls == ["write", "write", "view", "view", "replay", "review", "submit", "discard_in_memory_result"]
            response = client.post("/plants/1/associations", data={"drawing_job_id": job_id})
            assert response.status_code == 202, response.text
            run_id = response.json()["run_id"]
            selected = job["version"]
            if revise:
                parent = repo.get(run_id)
                revision_id = parent["inputs"]["drawing_job_id"]
                assert revision_id != job_id, (parent, calls)
                child = save("revision-job", client.get(f"/jobs/{revision_id}").json())
                assert child["status"] == "completed", (child, calls)
                selected = child["version"]
                updated = read_bundle(save("revision-bundle", client.get(f"/jobs/{revision_id}/download").json()))
                change = updated.evidence["source_reviews"][0]["revision"]
                assert change["parent"] == job["version"] != selected
                assert change["discrepancy"] == dict(field="drawing_mppt_no", extracted=2, observed=1)
                assert updated.topology["strings"] == snapshot.topology["strings"]
                assert updated.topology["mppts"][0]["original_code"] == "MPPT1"
                access, = updated.topology["relations"]["string_connections"]
                assert access["source_checks"] == dict(inverter="supported", mppt="supported", terminal="supported",
                                                       connection_order="not_checked")
                assert client.get(f"/jobs/{job_id}/download").json() == bundle
                # Eager Celery skips the delayed poll normally scheduled after waiting_inputs.
                worker.associate_plant.delay(run_id)
            run = save("association", client.get("/associations/" + run_id).json())
            assert run["status"] == "completed", (run, calls)
            if revise:
                assert save("calls", calls)[8:] == ["devices", "discrepancy", "bash", "write", "view", "view",
                                                    "replay", "review", "submit", "discard_in_memory_result", "rechecked",
                                                    "candidate_review"]
            else:
                assert save("calls", calls)[-1] == "devices"
            path = "/mappings/" + run["mapping_id"]
            mapping = save("mapping", client.get(path).json())
            assert mapping["drawing_version"] == selected
            result = save("projection", client.get(path + "/devices").json())
            idle, active = result["inverters"][0]["mppts"][0]["strings"]
            assert not idle.get("association", {}).get("module_uids")
            attached = active["association"]
            assert attached["module_uids"] == snapshot.topology["relations"]["series"][0]["module_uids"]
            assert len(attached["component_ids_by_module_uid"]) == 2

            def check_reverse(mapping_path, port):
                space = save("space-" + port["id"], client.get(mapping_path + "/space").raise_for_status().json())
                for mid, component in attached["component_ids_by_module_uid"].items():
                    lookup = client.get(mapping_path + "/modules/" + mid).raise_for_status().json()
                    assert lookup["component_id"] == space["modules"][mid]["component_id"] == component
                    assert lookup["device_string_id"] == space["modules"][mid]["device_string_id"] == port["id"]
                    assert lookup["mapping_id"] == space["mapping_id"] == mapping_path.split("/")[-1]

            check_reverse(path, active)

            if revise:
                response = client.post(f"/associations/{run_id}/rematch")
                assert response.status_code == 202
                rematch = save("rematch", client.get("/associations/" + response.json()["run_id"]).json())
                assert rematch["status"] == "completed"
                assert rematch["drawing_job_id"] == revision_id and rematch["drawing_version"] == selected
                assert rematch["device_version"] != run["device_version"]
                new_path = "/mappings/" + rematch["mapping_id"]
                projection = save("rematched-devices", client.get(new_path + "/devices").json())
                first, second = projection["inverters"][0]["mppts"][0]["strings"]
                assert first["association"]["component_ids_by_module_uid"] == attached["component_ids_by_module_uid"]
                assert not second["association"]["module_uids"]
                check_reverse(new_path, first)
                check_reverse(path, active)
                assert save("rematch-calls", calls)[-3:] == ["devices", "rechecked", "candidate_review"]
                assert calls.count("submit") == 2
                assert client.get(path + "/devices").json() == result

            from pv_service.storage import StorageIntegrityError

            proof = snapshot.evidence["source_reviews"][0]
            prefix = f"jobs/{job_id}/published/{job['version']}/private/{proof['review_id']}/"
            assert set(proof["archive"]) == {"baseline.json", "replay.json", "scripts.tar.gz"}
            for name, meta in proof["archive"].items():
                archived = storage._get_bytes(prefix + name, meta["sha256"])
                (tmp_path / name).write_bytes(archived)
            assert json.loads((tmp_path / "baseline.json").read_bytes())["receipt"]["review_id"] == proof["review_id"]
            storage._delete_object(prefix + "baseline.json")
            with pytest.raises(StorageIntegrityError, match="missing"):
                storage.published_snapshot(job_id, repo.get(job_id)["index"])
    finally:
        storage.close()
        repo.engine.dispose()


def test_large_sheet_coverage_from_pi_to_published_review(isolated_services, monkeypatch, tmp_path, provider):
    from base64 import b64decode

    import pymupdf
    from pv_topology.contracts.bundle import read_bundle
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from pv_topology.workflow.fact_sources import render_original
    from test_drawing_facts import explain_access, read_drawing
    from test_minimal_pipeline import wiring_pdf

    path = tmp_path / "large.pdf"
    wiring_pdf(path)
    doc = read_drawing(path, DrawingInventory.from_bytes(path.read_bytes()).inventory_id)
    explain_access(doc)
    with pymupdf.open(path) as pdf:
        pdf[0].set_mediabox(pymupdf.Rect(0, -1110, 4100, 90))
        pdf[0].insert_text((2888, 420), "Q1-01: see wiring at left", fontsize=36)
        pdf.saveIncr()
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc["inventory_id"] = inventory.inventory_id
    doc["evidence"][0]["bbox"] = inventory.units()["U1"]["bbox"]

    def reply(request, calls):
        replies = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        i = len(replies)
        name = "drawing_facts"
        if i == 0:
            args = dict(action="view", unit_id="U1")
        elif i == 1:
            args = json.loads(replies[-1])["next_views"][0]
        elif i == 3:
            args = dict(action="view", unit_id="U1", next_missing=True)
        elif i in (2, 4):
            args = dict(action="coverage")
        elif i == 5:
            images = [block["image_url"]["url"] for m in request["messages"] if isinstance(m["content"], list)
                      for block in m["content"] if block["type"] == "image_url"]
            assert len(images) == 3
            for index, url in enumerate(images):
                (tmp_path / f"model-{index}.png").write_bytes(b64decode(url.split(",", 1)[1]))
            name, args = "write", dict(path="facts.json", content=json.dumps(doc))
        elif i == 6:
            args = dict(action="validate")
        elif i == 7:
            assert json.loads(replies[6])["source_coverage"]["complete"]
            args = dict(action="review", coverage_id=json.loads(replies[4])["coverage_id"],
                        basis="两侧核对组串编号，缺少接入表", facts_digest=json.loads(replies[6])["facts_digest"])
        elif i == 8:
            args = dict(action="submit", review_id=json.loads(replies[7])["review_id"])
        else:
            return dict(role="assistant", content="unexpected response"), "stop"
        if i in (1, 3, 5):
            (tmp_path / f"step-{i}.json").write_text(replies[-1])
        calls.append(args.get("action", name))
        tool = dict(index=0, id=f"call_{i}", type="function", function=dict(name=name, arguments=json.dumps(args)))
        return dict(role="assistant", tool_calls=[tool]), "tool_calls"

    url, calls = provider
    monkeypatch.setitem(globals(), "_reply", reply)
    settings = _pi_settings(isolated_services, "test", url)
    service._install_worker(monkeypatch, settings, service.worker._load_runtime)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    try:
        app = create_app(settings, repository=repo, storage=storage)
        with service.TestClient(app, headers={"Authorization": "Bearer test"}) as client:
            response = client.post("/jobs", data={"project": "large-sheet"},
                                   files={"source": ("large.pdf", path.read_bytes(), "application/pdf")})
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == "completed_with_unresolved", (job, calls)
            assert calls == ["view", "view", "coverage", "view", "coverage", "write", "validate", "review", "submit"]
            job_id = job["job_id"]
            bundle = client.get(f"/jobs/{job_id}/download").raise_for_status().json()
            (tmp_path / "bundle.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2))
            snapshot = read_bundle(bundle)
            assert {i["field"] for i in snapshot.issues["issues"]} == {"terminal", "mppt", "inverter"}
            proof, = snapshot.evidence["source_reviews"]
            baseline = storage.fact_baseline(job_id, repo.get(job_id)["index"], proof)
            review = baseline["receipt"]["review"]
            (tmp_path / "review.json").write_text(json.dumps(review, ensure_ascii=False, indent=2))
            views = sorted(review["views"], key=lambda v: v["bbox"])
            assert [v["bbox"] for v in views] == [[0, 0, 2050, 1200], [2050, 0, 4100, 1200]]
            for i, view in enumerate(views):
                actual, png = render_original(inventory, inventory.units()["U1"], bbox=view["bbox"], scale=view["scale"])
                assert actual == view and view["can_cite"]
                assert (tmp_path / f"model-{i+1}.png").read_bytes() == png
    finally:
        storage.close()
        repo.engine.dispose()


def test_pi_selects_experiment_and_replays_after_cleanup(isolated_services, monkeypatch, tmp_path, provider):
    import asyncio
    import tarfile
    from pv_agent.budget import TaskBudget
    from pv_agent.fact_replay import replay_archive
    from pv_topology.contracts.bundle import read_bundle
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from test_fact_delivery import access_pdf
    from test_fact_replay import MEMBERS, ORDER

    path = tmp_path / "drawing.pdf"
    doc = access_pdf(path)
    doc["scripts"] = ["chosen/route.py", "chosen/panels.py"]
    doc["computations"] = [dict(id="wiring", archive="scripts", lock="sandbox",
                                argv=["python", "chosen/route.py"], inputs=["drawing.pdf"],
                                outputs=["computed.json"], fact_paths=[MEMBERS, ORDER])]
    panels = """import pymupdf
def along_wire():
    with pymupdf.open('/inputs/drawing.pdf') as pdf:
        shapes = pdf[0].get_drawings()
        wire, = [d for d in shapes if d['items'][0][0] == 'l']
        boxes = [d for d in shapes if d['items'][0][0] == 're'
                 and d['rect'].y0 < wire['rect'].y0 < d['rect'].y1]
        return ['M' + str(b['seqno'] + 1) for b in sorted(boxes, key=lambda b: b['rect'].x0)]
"""
    route = """from panels import along_wire
import json, sys
from pathlib import Path
if len(sys.argv) == 1:
    assert not any(Path(f).exists() for f in ['scratch.py', 'facts.json', 'trial.json', 'computed.json'])
order = along_wire()
Path('computed.json').write_text(json.dumps({'/relations/R1/membership': order, '/relations/R1/order': order}))
"""
    trial = """import json
from chosen.panels import along_wire
order = along_wire()[::-1]
json.dump({'/relations/R1/membership': order, '/relations/R1/order': order}, open('trial.json', 'w'))
"""

    def reply(request, calls):
        replies = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        i = len(replies)
        actions = [("bash", dict(command="mkdir chosen")),
                   ("write", dict(path="chosen/panels.py", content=panels)),
                   ("write", dict(path="chosen/route.py", content=route)),
                   ("write", dict(path="scratch.py", content=trial)),
                   ("bash", dict(command="python scratch.py && python chosen/route.py explore")),
                   ("drawing_facts", dict(action="compare", left="trial.json", right="computed.json")),
                   ("drawing_facts", dict(action="view", unit_id="U1")),
                   ("drawing_facts", dict(action="view", unit_id="U2")),
                   ("write", dict(path="facts.json", content=json.dumps(doc))),
                   ("drawing_facts", dict(action="replay"))]
        if i == 6:
            (tmp_path / "comparison.json").write_text(replies[5])
        if i >= 10:
            replay = json.loads(replies[9])
            views = [json.loads(r)["view_id"] for r in replies[6:8]]
            actions.append(("drawing_facts", dict(action="review", view_ids=views, basis="按原图从左向右复核",
                                                   facts_digest=replay["facts_digest"], replay_id=replay["replay_id"])))
        if i >= 11:
            actions.append(("drawing_facts", dict(action="submit", review_id=json.loads(replies[10])["review_id"],
                                                   replay_id=replay["replay_id"])))
        if i >= len(actions):
            return dict(role="assistant", content="unexpected response"), "stop"
        name, args = actions[i]
        calls.append(args.get("action", name))
        tool = dict(index=0, id=f"call_{i}", type="function", function=dict(name=name, arguments=json.dumps(args)))
        return dict(role="assistant", tool_calls=[tool]), "tool_calls"

    url, calls = provider
    monkeypatch.setitem(globals(), "_reply", reply)
    settings = _pi_settings(isolated_services, "test", url)
    service._install_worker(monkeypatch, settings, service.worker._load_runtime)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    try:
        app = create_app(settings, repository=repo, storage=storage)
        with service.TestClient(app, headers={"Authorization": "Bearer test"}) as client:
            response = client.post("/jobs", data={"project": "experiments"},
                                   files={"source": ("drawing.pdf", path.read_bytes(), "application/pdf")})
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == "completed", (job, calls)
            job_id = job["job_id"]
            assert not (settings.work_root / job_id).exists()
            assert json.loads((tmp_path / "comparison.json").read_bytes()) == dict(
                unchanged=1, changed={ORDER: dict(left=["M2", "M1"], right=["M1", "M2"])}, added={}, removed={})
            bundle = client.get(f"/jobs/{job_id}/download").raise_for_status().json()
            (tmp_path / "bundle.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2))
            proof, = read_bundle(bundle).evidence["source_reviews"]
            folder = tmp_path / proof["replay_id"]
            folder.mkdir()
            prefix = f"jobs/{job_id}/published/{job['version']}/private/{proof['review_id']}/"
            for name, meta in proof["archive"].items():
                (folder / name).write_bytes(storage._get_bytes(prefix + name, meta["sha256"], meta["size"]))
    finally:
        storage.close()
        repo.engine.dispose()

    with tarfile.open(folder / "scripts.tar.gz") as archive:
        assert archive.getnames() == sorted(doc["scripts"])
    baseline = json.loads((folder / "baseline.json").read_bytes())
    checked = asyncio.run(replay_archive(settings, DrawingInventory.from_bytes(path.read_bytes()),
                                         json.dumps(baseline["facts"]), task_id=baseline["receipt"]["task_id"],
                                         folder=folder, budget=TaskBudget(tmp_path, settings)))
    (tmp_path / "verified.json").write_text(json.dumps(checked, ensure_ascii=False, indent=2))
    assert checked["replay_id"] == proof["replay_id"]
    assert "replay" in checked["checked"] and not checked["issues"]


def test_pi_rechecks_conflict_views_before_delivery(isolated_services, monkeypatch, tmp_path, provider):
    from base64 import b64decode
    from pv_topology.contracts.bundle import read_bundle
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from pv_topology.workflow.fact_sources import render_original
    from test_fact_delivery import access_pdf
    from test_drawing_facts import judgment

    path = tmp_path / "drawing.pdf"
    doc = access_pdf(path)
    doc["objects"].append(dict(id="INV2", kind="inverter", refs=["path"]))
    doc["relations"][1]["inverter"] = judgment("INV2", "path")
    (tmp_path / "old.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2))

    def reply(request, calls):
        replies = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        i = len(replies)
        name = "drawing_facts"
        if i == 0:
            name, args = "write", dict(path="facts.json", content=json.dumps(doc))
        elif i == 1:
            args = dict(action="validate")
        elif i in (2, 3):
            args = json.loads(replies[1])["issues"][0]["next_views"][i - 2]
        elif i == 4:
            images = [block["image_url"]["url"] for m in request["messages"] if isinstance(m["content"], list)
                      for block in m["content"] if block["type"] == "image_url"]
            for index, url in enumerate(images):
                (tmp_path / f"view-{index}.png").write_bytes(b64decode(url.split(",", 1)[1]))
            name = "bash"
            args = dict(command="""cp facts.json old.json && python - <<'PYTHON'
import json
doc = json.load(open('old.json'))
doc['objects'].pop()
doc['relations'][1]['inverter'].update(value='INV1', refs=['A'], basis='接入表标注 INV1')
json.dump(doc, open('facts.json','w'))
PYTHON""")
        elif i == 5:
            args = dict(action="validate", previous="old.json")
        elif i == 6:
            (tmp_path / "before.json").write_text(replies[1])
            (tmp_path / "after.json").write_text(replies[5])
            args = dict(action="view", unit_id="U1")
        elif i == 7:
            args = dict(action="review", view_ids=[json.loads(replies[k])["view_id"] for k in (2, 3, 6)],
                        facts_digest=json.loads(replies[5])["facts_digest"], basis="复查原图接线及第二页接入表")
        elif i == 8:
            args = dict(action="submit", review_id=json.loads(replies[7])["review_id"])
        else:
            return dict(role="assistant", content="unexpected response"), "stop"
        calls.append(args.get("action", name))
        tool = dict(index=0, id=f"call_{i}", type="function", function=dict(name=name, arguments=json.dumps(args)))
        return dict(role="assistant", tool_calls=[tool]), "tool_calls"

    url, calls = provider
    monkeypatch.setitem(globals(), "_reply", reply)
    settings = _pi_settings(isolated_services, "test", url)
    service._install_worker(monkeypatch, settings, service.worker._load_runtime)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    try:
        app = create_app(settings, repository=repo, storage=storage)
        with service.TestClient(app, headers={"Authorization": "Bearer test"}) as client:
            job = client.post("/jobs", data={"project": "feedback"},
                              files={"source": ("drawing.pdf", path.read_bytes(), "application/pdf")}).raise_for_status().json()
            assert job["status"] == "completed", (job, calls)
            job_id = job["job_id"]
            bundle = client.get(f"/jobs/{job_id}/download").raise_for_status().json()
            (tmp_path / "bundle.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2))
            proof, = read_bundle(bundle).evidence["source_reviews"]
            facts = storage.fact_baseline(job_id, repo.get(job_id)["index"], proof)["facts"]
            (tmp_path / "facts.json").write_text(json.dumps(facts, ensure_ascii=False, indent=2))
    finally:
        storage.close()
        repo.engine.dispose()

    before = json.loads((tmp_path / "before.json").read_bytes())
    after = json.loads((tmp_path / "after.json").read_bytes())
    issue, = before["issues"]
    assert issue["code"] == "PARENT_MISMATCH" and issue["observed"] == "INV2"
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    assert {v["unit_id"] for v in issue["next_views"]} == {"U1", "U2"}
    for index, view in enumerate(issue["next_views"]):
        _, image = render_original(inventory, inventory.units()[view["unit_id"]], bbox=view["bbox"], scale=view["scale"])
        assert (tmp_path / f"view-{index}.png").read_bytes() == image
    assert after["delta"] == dict(previous_digest=before["facts_digest"], added=[], absent=[issue["issue_id"]],
                                  persisting=[], changed={}, conflicts_added=[], conflicts_removed=[],
                                  support=dict(before=2, after=2, added=[], lost=[], deleted=[], unresolved=[]),
                                  competition=dict(validation=dict(added=[], removed=[], changed=[])))
    assert not after["issues"] and after["facts_digest"] == proof["facts_digest"]
    assert facts["relations"][1]["inverter"]["value"] == "INV1"
