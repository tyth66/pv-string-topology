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
from test_agent_automatic_delivery import booklet

isolated_services = service.isolated_services

SCRIPT = """import json, pymupdf
doc = pymupdf.open('/inputs/drawing.pdf')
doc[0].get_pixmap().save('evidence.png')
json.dump({'pages': doc.page_count}, open('candidate.json', 'w'))
"""


WIRING = """import json, pymupdf
doc = pymupdf.open('/inputs/drawing.pdf')
page = doc[0]
paths = page.get_drawings()
cables = [p for p in paths if p['items'][0][0] == 'l']
rows = []
for i, (label, cable) in enumerate(zip(page.get_text('words'), cables)):
    panels = [p['seqno'] for p in paths if p['items'][0][0] == 're'
              and p['rect'].y0 < cable['rect'].y0 < p['rect'].y1]
    rows.append(dict(string_id=label[4].split('(')[0], group_id='INV1', label=i,
                     modules=panels, path=[cable['seqno']]))
region = dict(source_ref=VIEW, basis='cable crosses closed panels', strings=rows)
json.dump({'wiring_observations': {'P1-R1': region}}, open('candidate.json', 'w'))
"""


def _reply(request, calls):
    names = sorted(tool["function"]["name"] for tool in request["tools"])
    child = "request_delivery" not in names
    note = request["messages"][-1]
    assert note["role"] == "user"
    assert ("与主任务共享预算" if child else "【任务预算与进展】") in note["content"]
    replies = [item["content"] for item in request["messages"] if item["role"] == "tool"]
    index = len(replies)
    if child:
        assert names == ["bash", "edit", "read", "write"]
        # One child relies on a scratch file missing from a clean replay.
        first = any(m["role"] == "user" and "Inspect the first page" in str(m["content"])
                    for m in request["messages"])
        feedback = any(m["role"] == "user" and "Replay failed" in str(m["content"])
                       for m in request["messages"])
        actions = [("write", dict(path="analysis.py", content=SCRIPT)),
                   ("bash", dict(command="python analysis.py")), ("read", dict(path="evidence.png"))]
        if first:
            initial = [("write", dict(path="analysis.py", content="open('scratch').read()\n" + SCRIPT)),
                       ("bash", dict(command="touch scratch && python analysis.py")), actions[2]]
            repair = [("bash", dict(command="test -f scratch && sed -i '1d' analysis.py && python analysis.py")),
                      actions[2]]
            actions = initial + repair if feedback else initial
    else:
        actions = [("delegate_investigation", {"prompt": ["Inspect the first page", "Independently check page count"]}),
                   ("view_unit", dict(unit_id="P1")), ("view_unit", dict(unit_id="P2")),
                   ("write", {}), ("bash", dict(command="python analysis.py")),
                   ("propose_candidate", {}), ("commit_candidate", {}),
                   ("confirmation_requirements", {"pending_only": True}), ("write", {}), ("confirm_from_file", {}),
                   ("request_delivery", {"decision": "synthetic fixture"})]
        if index == 1:
            assert replies[0].count('"pages": 2') == 2
        if index == 3:
            ref = json.loads(replies[1])["source_ref"]
            actions[index] = ("write", dict(path="analysis.py", content=WIRING.replace("VIEW", repr(ref))))
        if index == 5 and not any(call["action"] == "length" for call in calls):
            # Interrupt after analysis.py ran. The next Pi must restore both the transcript and its files.
            calls.append(dict(child=False, action="length"))
            return {"role": "assistant", "content": "interrupted"}, "length"
        if index == 6:
            proposal = json.loads(replies[-1])
            assert proposal["status"] == "completed"
            actions[index] = ("commit_candidate", dict(candidate_id=proposal["candidate_id"]))
        if index == 8:
            refs = [json.loads(reply)["source_ref"] for reply in replies[1:3]]
            requirements = json.loads(replies[-1])
            assert not requirements["missing_views"]
            rows = requirements["relations"]
            assert all(row["needs_confirmation"] for row in rows)
            assert len(rows) == 16
            decisions = [dict(target_object=row["target_object"], field=row["field"], status="confirmed",
                              evidence_class="direct", reason="synthetic fixture") for row in rows]
            batch = dict(unit_ids=["P1", "P2"], region_ids=[], source_refs=refs,
                         observation="synthetic fixture", decisions=decisions)
            actions[index] = ("write", dict(path="confirmation.json", content=json.dumps(batch)))
    if index == len(actions):
        assert child
        return {"role": "assistant", "content": "Synthetic inspection."}, "stop"
    name, args = actions[index]
    calls.append(dict(child=child, action=name, budget=note["content"]))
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
    from pv_topology.contracts.bundle import read_bundle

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
    service._install_worker(monkeypatch, settings, service.worker._load_runtime)
    repo = service.Repository(settings)
    storage = service.Storage(settings)
    app = service.create_app(settings, repository=repo, storage=storage)
    try:
        with service.TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
            response = client.post("/jobs", data={"project": "pi-test", "plant_id": "1"},
                                   files={"source": ("drawing.pdf", (tmp_path / "book.pdf").read_bytes(), "application/pdf")})
            assert response.status_code == 202, response.text
            save("calls", calls)
            assert sum(call["child"] and call["action"] == "read" for call in calls) == 3
            job = save("job", response.json())
            assert job["status"] == "completed", job
            assert job["recovery"]["state"] == "recovered"
            assert job["recovery"]["attempts"] == 1
            assert [call["action"] for call in calls if not call["child"]].count("bash") == 1
            assert job["acceptance"]["required_fields"] == job["acceptance"]["confirmed_fields"] == 16
            job_id = job["job_id"]
            result = save("result", client.get(f"/jobs/{job_id}/results").json())
            bundle = save("bundle", client.get(f"/jobs/{job_id}/download").json())
            assert result["version"] == job["version"] == bundle["manifest.json"]["version"]
            assert read_bundle(bundle).strings(1, 2)["items"] == result["items"]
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

    def mark(publisher, status, data=None, *, save):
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
        interrupt = status == "recovering" and save and not evicted.exists()
        if not interrupt and not (status == "running" and data == {} and not save and evicted.exists()
                                  and not (evidence / "restored.json").exists()):
            return
        repo, job_id = publisher.repository, publisher.job_id
        checkpoint, = publisher.root.glob("pi/attempt-*/checkpoint.zip")
        state = dict(pid=os.getpid(), attempt=publisher.attempt, root=str(publisher.root),
                     recovery=repo.recovery_point(job_id),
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

            app = service.create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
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
        assert not restored["stale_write"]
        accepted = json.loads((tmp_path / "accepted.json").read_text())
        publishing = json.loads((tmp_path / "publishing.json").read_text())
        assert accepted["pid"] != publishing["pid"] and accepted["attempt"] != publishing["attempt"]
        assert accepted["root"] != publishing["root"]
        assert accepted["recovery"] == publishing["recovery"]
        assert accepted["publication"] == publishing["publication"]
        assert accepted["publication"]["version"] == job["version"]
        assert sum(call["action"] == "request_delivery" for call in calls) == 1
        assert sum(not call["child"] and call["action"] == "bash" for call in calls) == 1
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

            app = service.create_app(settings, repository=repo, storage=storage, enqueue=enqueue)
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
        assert sum(call["action"] == "request_delivery" for call in calls) == 2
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
