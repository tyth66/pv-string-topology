"""Service evaluation entry and HTTP/ASGI regressions with local fakes only."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("pydantic")
from pydantic import ValidationError

from pv_service import evaluation
from pv_service.evaluation import EvaluationManifest, TokenPricing
from pv_topology.evaluation.benchmark import aggregate_metrics
from pv_topology.evaluation.topology_eval import evaluate_topology


TOKEN = "evaluation-bearer-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JOB_ID = "job-1"
CREATED_AT = "2026-01-01T00:00:00+00:00"
FIRST_PREVIEW_AT = "2026-01-01T00:02:00+00:00"

TRUTH = {
    "modules": [
        {"id": "T1", "center": [10.0, 10.0]},
        {"id": "T2", "center": [20.0, 10.0]},
    ],
    "strings": [
        {
            "id": "S1",
            "module_ids": ["T1", "T2"],
            "edges": [["T1", "T2"]],
            "inverter_id": "INV1",
            "mppt": 1,
            "terminal": 1,
        }
    ],
}
SECRET_TRUTH = {
    "modules": [
        {"id": "TRUTH_SECRET_T1", "center": [10.0, 10.0]},
        {"id": "TRUTH_SECRET_T2", "center": [20.0, 10.0]},
    ],
    "strings": [
        {
            "id": "S1",
            "module_ids": ["TRUTH_SECRET_T1", "TRUTH_SECRET_T2"],
            "edges": [["TRUTH_SECRET_T1", "TRUTH_SECRET_T2"]],
            "inverter_id": "INV1",
            "mppt": 1,
            "terminal": 1,
        }
    ],
}
PREDICTION = {
    "modules": {
        "M1": {"module_id": "M1", "center": [10.0, 10.0]},
        "M2": {"module_id": "M2", "center": [20.0, 10.0]},
    },
    "strings": [
        {"string_id": "P1", "member_ids": ["M1", "M2"], "edges": [["M1", "M2"]]},
    ],
    "electrical_topology": {
        "string_connections": [
            {"string_id": "P1", "inverter_id": "INV1", "mppt": 1, "terminal": 1,
             "inverter_status": "confirmed", "mppt_status": "confirmed", "terminal_status": "confirmed"},
        ],
    },
}
TRUTH_TWO = {
    "modules": [
        {"id": "T1", "center": [10.0, 10.0]},
        {"id": "T2", "center": [20.0, 10.0]},
        {"id": "T3", "center": [30.0, 10.0]},
    ],
    "strings": [
        {
            "id": "S1",
            "module_ids": ["T1", "T2"],
            "edges": [["T1", "T2"]],
            "inverter_id": "INV1",
            "mppt": 1,
            "terminal": 1,
        },
        {
            "id": "S2",
            "module_ids": ["T3"],
            "edges": [],
            "inverter_id": "INV1",
            "mppt": 2,
            "terminal": 1,
        },
    ],
}
PREDICTION_TWO = {
    "modules": {
        "M1": {"module_id": "M1", "center": [10.0, 10.0]},
        "M2": {"module_id": "M2", "center": [20.0, 10.0]},
        "M3": {"module_id": "M3", "center": [30.0, 10.0]},
    },
    "strings": [
        {"string_id": "P1", "member_ids": ["M1", "M2"], "edges": [["M1", "M2"]]},
        {"string_id": "P2", "member_ids": ["M3"], "edges": []},
    ],
    "electrical_topology": {
        "string_connections": [
            {"string_id": "P1", "inverter_id": "INV1", "mppt": 1, "terminal": 1,
             "inverter_status": "confirmed", "mppt_status": "confirmed", "terminal_status": "confirmed"},
            {"string_id": "P2", "inverter_id": "INV1", "mppt": 2, "terminal": 1,
             "inverter_status": "confirmed", "mppt_status": "confirmed", "terminal_status": "confirmed"},
        ],
    },
}


def _prediction_status(strings: int, edges: int, **fields: dict[str, int]) -> dict[str, Any]:
    result = {
        name: {"confirmed": 0, "inferred": 0, "unresolved": 0}
        for name in ("inverter_id", "mppt", "terminal")
    }
    result.update(fields)
    return {"strings": strings, "edges": edges, "fields": result}


CONFIRMED_STATUS = _prediction_status(1, 1, **{
    name: {"confirmed": 1, "inferred": 0, "unresolved": 0}
    for name in ("inverter_id", "mppt", "terminal")
})


def _write_inputs(tmp_path: Path) -> tuple[bytes, bytes]:
    source = b"%PDF-1.7\nsource-evaluation-body"
    reference = b"%PDF-1.7\nreference-evaluation-body"
    (tmp_path / "drawing.pdf").write_bytes(source)
    (tmp_path / "table.pdf").write_bytes(reference)
    return source, reference


def _write_json(path: Path, value: Any) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _booklet(tmp_path: Path, *, name: str = "booklet-1", group: str = "main_acceptance",
             truth: Any = "truth.json", **extra: Any) -> dict[str, Any]:
    if truth is not None and isinstance(truth, dict):
        _write_json(tmp_path / "truth.json", truth)
        truth = "truth.json"
    spec: dict[str, Any] = {
        "name": name,
        "group": group,
        "project": "station-143",
        "source": "drawing.pdf",
        "references": ["table.pdf"],
        "expected": 2,
    }
    if truth is not None:
        spec["truth"] = truth
    spec.update(extra)
    return spec


def _job(status: str = "running", *, available: bool = False, first: str | None = None,
         version: str | None = None, first_version: str | None = None,
         error: str | None = None, index: dict[str, Any] | None = None,
         job_id: str = JOB_ID) -> dict[str, Any]:
    return {
        "id": job_id,
        "owner": "evaluator",
        "project": "station-143",
        "status": status,
        "created_at": CREATED_AT,
        "updated_at": CREATED_AT,
        "preview_available": available,
        "preview_first_available_at": first,
        "preview_version": version,
        "preview_first_version": first_version,
        "progress": {"error": error} if error is not None else {},
        "index": index,
    }


def _page(version: str = "pv-1", topology: dict[str, Any] = PREDICTION) -> dict[str, Any]:
    strings = topology["strings"]
    connections = topology["electrical_topology"]["string_connections"]
    records = [
        {"ordinal": 0, "string_id": strings[0]["string_id"], "string": strings[0], "connection": connections[0]},
    ]
    return {
        "schema_version": 1,
        "job_id": JOB_ID,
        "version": version,
        "provisional": True,
        "status": "completed",
        "working_status": "completed",
        "page": 1,
        "page_size": 1,
        "total": len(strings),
        "pages": len(strings),
        "has_more": len(strings) > 1,
        "records": records,
        "items": records,
        "topology": {
            "modules": PREDICTION["modules"],
            "strings": [strings[0]],
            "electrical_topology": {"string_connections": [connections[0]]},
        },
    }


def _download(version: str, status: str, topology: dict[str, Any] = PREDICTION) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "version": version,
        "status": status,
        "provisional": version.startswith("pv-"),
        "topology": topology,
    }


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _delivery_index(version: str, document: dict[str, Any], *, job_id: str = JOB_ID) -> dict[str, Any]:
    content = _json_bytes(document)
    return {
        "schema_version": 1,
        "job_id": job_id,
        "version": version,
        "delivery_sha256": hashlib.sha256(content).hexdigest(),
        "result_size": len(content),
    }


def _hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class _Stub:
    def __init__(
        self,
        *,
        jobs: list[Any],
        pages: list[Any] | None = None,
        previews: list[Any] | None = None,
        deliveries: list[Any] | None = None,
        create: Any = None,
        on_create: Any = None,
    ) -> None:
        self.responses = {
            "jobs": list(jobs),
            "pages": list(pages or []),
            "previews": list(previews or []),
            "deliveries": list(deliveries or []),
        }
        self.create = _job("queued") if create is None else create
        self.on_create = on_create
        self.requests: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []

    def _next(self, name: str) -> httpx.Response:
        items = self.responses[name]
        if not items:
            return httpx.Response(404, json={"detail": "missing"})
        item = items.pop(0) if len(items) > 1 else items[0]
        return self._response(item, default=200)

    @staticmethod
    def _response(item: Any, *, default: int) -> httpx.Response:
        if isinstance(item, httpx.Response):
            return item
        if isinstance(item, int):
            return httpx.Response(item, json={"detail": f"HTTP {item}"})
        return httpx.Response(default, content=_json_bytes(item), headers={"content-type": "application/json"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({
            "method": request.method,
            "path": request.url.path,
            "url": str(request.url),
            "params": dict(request.url.params),
            "headers": dict(request.headers),
            "body": request.content,
        })
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "POST" and path == "/jobs":
            if self.on_create is not None:
                self.on_create()
            return self._response(self.create, default=202)
        if request.method == "GET" and path == f"/jobs/{JOB_ID}":
            return self._next("jobs")
        if request.method == "GET" and path == f"/jobs/{JOB_ID}/preview":
            return self._next("pages")
        if request.method == "GET" and path == f"/jobs/{JOB_ID}/preview/download":
            return self._next("previews")
        if request.method == "GET" and path == f"/jobs/{JOB_ID}/download":
            return self._next("deliveries")
        return httpx.Response(404, json={"detail": "unexpected"})


def _run(stub: _Stub, manifest: dict[str, Any], tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(stub))
    try:
        kwargs.setdefault("poll_interval", 0.0)
        return evaluation.run_evaluation(
            manifest, client=client, token=TOKEN, manifest_dir=tmp_path, **kwargs,
        )
    finally:
        client.close()


def _success_stub(
    *,
    topology: dict[str, Any] = PREDICTION,
    first: str = FIRST_PREVIEW_AT,
    page: Any = None,
    preview: Any = None,
    delivery: Any = None,
) -> _Stub:
    default_delivery = _download("d-1", "completed", topology)
    delivery_document = default_delivery if delivery is None else delivery
    index_document = delivery_document if isinstance(delivery_document, dict) else default_delivery
    delivery_index = _delivery_index(index_document["version"], index_document)
    return _Stub(
        jobs=[_job("completed", available=True, first=first, version="pv-1", first_version="pv-1",
                   index=delivery_index)],
        pages=[_page() if page is None else page],
        previews=[_download("pv-1", "completed", topology) if preview is None else preview],
        deliveries=[delivery_document],
    )


def test_manifest_validation_rejects_unknown_fields_groups_and_duplicates(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", {"modules": [], "strings": []})

    with pytest.raises(ValidationError):
        EvaluationManifest.model_validate({"booklets": [_booklet(tmp_path)], "extra": True})
    with pytest.raises(ValidationError):
        EvaluationManifest.model_validate({"booklets": [_booklet(tmp_path, group="unknown")]})
    with pytest.raises(ValidationError):
        EvaluationManifest.model_validate({"booklets": [_booklet(tmp_path, unsupported=1)]})
    with pytest.raises(ValidationError, match="booklet names must be unique"):
        EvaluationManifest.model_validate({"booklets": [_booklet(tmp_path), _booklet(tmp_path)]})
    with pytest.raises(ValidationError):
        EvaluationManifest.model_validate({"booklets": []})


def test_run_freezes_all_truth_before_http_and_never_sends_it(tmp_path: Path) -> None:
    source, reference = _write_inputs(tmp_path)
    _write_json(tmp_path / "truth1.json", SECRET_TRUTH)
    truth_two = _write_json(tmp_path / "truth2.json", SECRET_TRUTH)
    calls = {"posts": 0}

    def mutate_second_truth() -> None:
        calls["posts"] += 1
        if calls["posts"] == 1:
            _write_json(truth_two, {"modules": [], "strings": []})

    delivery = _download("d-1", "completed")
    cycle_jobs = [
        _job("running"),
        _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
        _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
             index=_delivery_index("d-1", delivery)),
    ]
    stub = _Stub(
        jobs=[*cycle_jobs, *cycle_jobs],
        pages=[409, _page(), 409, _page()],
        previews=[_download("pv-1", "completed"), _download("pv-1", "completed")],
        deliveries=[delivery, delivery],
        on_create=mutate_second_truth,
    )
    manifest = {
        "booklets": [
            _booklet(tmp_path, name="book-1", truth="truth1.json"),
            _booklet(tmp_path, name="book-2", truth="truth2.json"),
        ],
    }
    report = _run(stub, manifest, tmp_path)

    expected_metrics = evaluate_topology(PREDICTION, SECRET_TRUTH)
    assert report["booklets"] == 2
    assert report["finished"] == 2
    assert report["status_counts"] == {"completed": 2}
    assert report["scored"] == 2 and report["unscored"] == 0
    assert report["preview_scored"] == 2 and report["preview_unscored"] == 0
    assert report["metrics"] == aggregate_metrics([{"metrics": expected_metrics}] * 2)
    assert report["preview_metrics"] == report["metrics"]
    assert set(report["groups"]) == {"main_acceptance"}
    assert report["actions"] is None
    assert set(report) >= {
        "booklets", "finished", "status_counts", "scored", "unscored", "metrics",
        "preview_scored", "preview_unscored", "preview_metrics", "timing", "actions",
        "groups", "results", "elapsed_seconds",
    }
    assert len(report["results"]) == 2
    for item in report["results"]:
        assert item["truth_status"] == "frozen"
        assert item["truth_sha256"] == _hash(SECRET_TRUTH)
        assert item["preview"]["available"] is True
        assert item["preview"]["page_status"] == 200
        assert item["preview"]["download_status"] == 200
        assert item["preview"]["version"] == "pv-1"
        assert item["preview"]["first_version"] is None
        assert item["preview"]["first_available_at"] == FIRST_PREVIEW_AT
        assert item["preview"]["version_mismatch"] is False
        assert item["preview"]["prediction_status"] == CONFIRMED_STATUS
        assert item["preview"]["seconds"] == 120.0
        assert item["preview"]["timing_source"] == "server_timestamps"
        assert item["preview"]["target_met"] is True
        assert item["preview"]["metrics_status"] == "scored"
        assert item["preview"]["metrics"] == expected_metrics
        assert item["delivery"]["status"] == "completed"
        assert item["delivery"]["version"] == "d-1"
        assert item["delivery"]["download_status"] == 200
        assert item["delivery"]["prediction_status"] == CONFIRMED_STATUS
        assert item["delivery"]["metrics_status"] == "scored"
        assert item["delivery"]["metrics"] == expected_metrics
        assert item["delivery"]["seconds"] is not None and item["delivery"]["target_met"] is True

    posts = [item for item in stub.requests if item["method"] == "POST"]
    assert len(posts) == 2
    assert posts[0]["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert posts[0]["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    assert source in posts[0]["body"] and reference in posts[0]["body"]
    assert b"TRUTH_SECRET" not in b"".join(item["body"] for item in stub.requests)
    for item in stub.requests:
        assert "TRUTH_SECRET" not in item["url"]
        assert all("TRUTH_SECRET" not in value for value in item["headers"].values())
    preview_calls = [item for item in stub.requests if item["path"] == f"/jobs/{JOB_ID}/preview"]
    assert preview_calls and all(item["params"] == {"page": "1", "page_size": "1"} for item in preview_calls)
    assert len([item for item in stub.requests if item["path"].endswith("/preview/download")]) == 2
    assert len([item for item in stub.requests if item["path"] == f"/jobs/{JOB_ID}/download"]) == 2
    assert "TRUTH_SECRET" not in json.dumps(report, ensure_ascii=False)


@pytest.mark.parametrize(
    ("truth_value", "truth_status", "metrics_status", "error_fragment"),
    [
        (None, "missing", "no_truth", None),
        ("absent-truth.json", "missing", "no_truth", "truth file not found"),
        ("bad-truth.json", "error", "truth_error", "truth must contain modules and strings lists"),
    ],
)
def test_missing_or_invalid_truth_never_reports_accuracy(
    tmp_path: Path,
    truth_value: Any,
    truth_status: str,
    metrics_status: str,
    error_fragment: str | None,
) -> None:
    _write_inputs(tmp_path)
    if truth_value == "bad-truth.json":
        _write_json(tmp_path / "bad-truth.json", {"modules": []})
    stub = _success_stub()
    report = _run(stub, {"booklets": [_booklet(tmp_path, truth=truth_value)]}, tmp_path)

    item = report["results"][0]
    assert item["truth_status"] == truth_status
    assert item["preview"]["metrics_status"] == metrics_status
    assert item["delivery"]["metrics_status"] == metrics_status
    assert item["preview"]["metrics"] is None
    assert item["delivery"]["metrics"] is None
    assert item["preview"]["prediction_status"] == CONFIRMED_STATUS
    assert item["delivery"]["prediction_status"] == CONFIRMED_STATUS
    if error_fragment is not None:
        assert error_fragment in item["truth_error"]
    assert report["scored"] == 0 and report["unscored"] == 1
    assert report["preview_scored"] == 0 and report["preview_unscored"] == 1
    assert report["metrics"] is None and report["preview_metrics"] is None
    assert item["delivery"]["seconds"] is not None
    assert report["valid_deliveries"] == 1
    assert report["delivery_consistency_failures"] == 0
    assert report["timing"]["delivery_seconds"]["count"] == 1


def test_no_truth_reports_prediction_field_states_without_accuracy(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    topology = json.loads(json.dumps(PREDICTION))
    topology["electrical_topology"]["string_connections"][0].update(
        mppt_status="inferred", terminal_status="unresolved"
    )
    report = _run(_success_stub(topology=topology), {"booklets": [_booklet(tmp_path, truth=None)]}, tmp_path)

    expected = _prediction_status(
        1, 1,
        inverter_id={"confirmed": 1, "inferred": 0, "unresolved": 0},
        mppt={"confirmed": 0, "inferred": 1, "unresolved": 0},
        terminal={"confirmed": 0, "inferred": 0, "unresolved": 1},
    )
    item = report["results"][0]
    assert item["truth_status"] == "missing"
    assert item["preview"]["metrics_status"] == "no_truth"
    assert item["delivery"]["metrics_status"] == "no_truth"
    assert item["preview"]["metrics"] is None and item["delivery"]["metrics"] is None
    assert item["preview"]["prediction_status"] == expected
    assert item["delivery"]["prediction_status"] == expected
    assert report["metrics"] is None and report["preview_metrics"] is None
    assert item["delivery"]["seconds"] is not None
    assert report["valid_deliveries"] == 1
    assert report["timing"]["delivery_seconds"]["count"] == 1


def test_preview_version_change_scores_only_full_download_and_not_first_preview(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH_TWO)
    delivery = _download("d-2", "completed", PREDICTION_TWO)
    stub = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1", first_version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1",
                 index=_delivery_index("d-2", delivery)),
        ],
        pages=[_page("pv-1", PREDICTION)],
        previews=[_download("pv-2", "completed", PREDICTION_TWO)],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    expected = evaluate_topology(PREDICTION_TWO, TRUTH_TWO)
    item = report["results"][0]
    assert item["preview"]["version_mismatch"] is True
    assert item["preview"]["version"] == "pv-2"
    assert item["preview"]["first_version"] == "pv-1"
    assert item["preview"]["first_available_at"] == FIRST_PREVIEW_AT
    assert item["preview"]["prediction_status"]["strings"] == 2
    assert item["preview"]["metrics"] == expected
    assert item["delivery"]["version"] == "d-2"
    assert item["delivery"]["metrics"] == expected
    assert report["scored"] == 1 and report["metrics"] == aggregate_metrics([{"metrics": expected}])
    assert report["preview_scored"] == 0 and report["preview_unscored"] == 1
    assert report["preview_version_mismatches"] == 1
    assert report["preview_metrics"] is None
    assert report["timing"]["first_preview_seconds"]["count"] == 0


def test_preview_job_pointer_change_before_download_is_not_first_preview(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH_TWO)
    delivery = _download("d-2", "completed", PREDICTION_TWO)
    stub = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1", first_version="pv-1"),
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1",
                 index=_delivery_index("d-2", delivery)),
        ],
        pages=[409, _page("pv-2", PREDICTION_TWO)],
        previews=[_download("pv-2", "completed", PREDICTION_TWO)],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    expected = evaluate_topology(PREDICTION_TWO, TRUTH_TWO)
    item = report["results"][0]
    assert item["preview"]["version"] == "pv-2"
    assert item["preview"]["first_version"] == "pv-1"
    assert item["preview"]["first_available_at"] == FIRST_PREVIEW_AT
    assert item["preview"]["version_mismatch"] is True
    assert item["preview"]["metrics"] == expected
    assert report["scored"] == 1
    assert report["preview_scored"] == 0 and report["preview_unscored"] == 1
    assert report["preview_version_mismatches"] == 1
    assert report["preview_metrics"] is None
    assert report["timing"]["first_preview_seconds"]["count"] == 0


def test_first_job_poll_already_newer_preview_version_is_not_first_preview(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH_TWO)
    delivery = _download("d-2", "completed", PREDICTION_TWO)
    jobs = [
        _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1"),
        _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1",
             index=_delivery_index("d-2", delivery)),
    ]
    stub = _Stub(
        jobs=jobs,
        pages=[_page("pv-2", PREDICTION_TWO)],
        previews=[_download("pv-2", "completed", PREDICTION_TWO)],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["preview"]["version"] == "pv-2"
    assert item["preview"]["first_version"] == "pv-1"
    assert item["preview"]["first_available_at"] == FIRST_PREVIEW_AT
    assert item["preview"]["version_mismatch"] is True
    assert item["preview"]["metrics"] == evaluate_topology(PREDICTION_TWO, TRUTH_TWO)
    assert report["scored"] == 1
    assert report["preview_scored"] == 0 and report["preview_unscored"] == 1
    assert report["preview_metrics"] is None
    assert report["timing"]["first_preview_seconds"]["count"] == 0


def test_matching_first_version_is_scored_and_timed_as_first_preview(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery = _download("d-1", "completed", PREDICTION)
    jobs = [
        _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1", first_version="pv-1"),
        _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1", first_version="pv-1",
             index=_delivery_index("d-1", delivery)),
    ]
    stub = _Stub(
        jobs=jobs,
        pages=[_page("pv-1", PREDICTION)],
        previews=[_download("pv-1", "completed", PREDICTION)],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["preview"]["version"] == "pv-1"
    assert item["preview"]["first_version"] == "pv-1"
    assert item["preview"]["first_available_at"] == FIRST_PREVIEW_AT
    assert item["preview"]["version_mismatch"] is False
    assert report["preview_scored"] == 1 and report["scored"] == 1
    assert report["preview_version_mismatches"] == 0
    timing = report["timing"]["first_preview_seconds"]
    assert timing["count"] == 1 and timing["mean"] == 120.0


def test_legacy_service_without_first_version_is_compatible_unless_known_versions_conflict(
    tmp_path: Path,
) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery_one = _download("d-1", "completed", PREDICTION)
    legacy_job = _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                      index=_delivery_index("d-1", delivery_one))
    legacy_job.pop("preview_first_version")
    legacy = _Stub(
        jobs=[legacy_job],
        pages=[_page("pv-1", PREDICTION)],
        previews=[_download("pv-1", "completed", PREDICTION)],
        deliveries=[delivery_one],
    )
    report = _run(legacy, {"booklets": [_booklet(tmp_path)]}, tmp_path)
    item = report["results"][0]
    assert item["preview"]["first_version"] is None
    assert item["preview"]["version_mismatch"] is False
    assert report["preview_scored"] == 1
    assert report["timing"]["first_preview_seconds"]["count"] == 1

    delivery_two = _download("d-2", "completed", PREDICTION)
    first_legacy_job = _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1")
    second_legacy_job = _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-2",
                             index=_delivery_index("d-2", delivery_two))
    first_legacy_job.pop("preview_first_version")
    second_legacy_job.pop("preview_first_version")
    conflicting = _Stub(
        jobs=[first_legacy_job, second_legacy_job],
        pages=[409, _page("pv-2", PREDICTION)],
        previews=[_download("pv-2", "completed", PREDICTION)],
        deliveries=[delivery_two],
    )
    conflict_report = _run(conflicting, {"booklets": [_booklet(tmp_path)]}, tmp_path)
    conflict_item = conflict_report["results"][0]
    assert conflict_item["preview"]["first_version"] is None
    assert conflict_item["preview"]["version"] == "pv-2"
    assert conflict_item["preview"]["version_mismatch"] is True
    assert conflict_report["preview_scored"] == 0
    assert conflict_report["timing"]["first_preview_seconds"]["count"] == 0


def test_later_preview_change_after_first_preview_capture_does_not_retroactively_mismatch(
    tmp_path: Path,
) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery = _download("d-2", "completed", PREDICTION)
    stub = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1", first_version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-2", first_version="pv-1",
                 index=_delivery_index("d-2", delivery)),
        ],
        pages=[_page("pv-1", PREDICTION)],
        previews=[_download("pv-1", "completed", PREDICTION)],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["preview"]["version"] == "pv-1"
    assert item["preview"]["first_version"] == "pv-1"
    assert item["preview"]["version_mismatch"] is False
    assert report["preview_scored"] == 1
    assert report["timing"]["first_preview_seconds"]["count"] == 1


def test_group_aggregation_uses_raw_full_truth_denominators(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    truth_two = json.loads(json.dumps(TRUTH_TWO))
    truth_two["modules"].append({"id": "T4", "center": [40.0, 10.0]})
    truth_two["strings"][1].update(module_ids=["T3", "T4"], edges=[["T3", "T4"]])
    _write_json(tmp_path / "truth1.json", TRUTH)
    _write_json(tmp_path / "truth2.json", truth_two)
    delivery_one = _download("d-1", "completed", PREDICTION)
    delivery_two = _download("d-2", "completed", PREDICTION)
    stub = _Stub(
        jobs=[
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                 index=_delivery_index("d-1", delivery_one)),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                 index=_delivery_index("d-2", delivery_two)),
        ],
        pages=[_page("pv-1", PREDICTION), _page("pv-1", PREDICTION)],
        previews=[_download("pv-1", "completed", PREDICTION), _download("pv-1", "completed", PREDICTION)],
        deliveries=[delivery_one, delivery_two],
    )
    manifest = {"booklets": [
        _booklet(tmp_path, name="one", truth="truth1.json"),
        _booklet(tmp_path, name="two", truth="truth2.json"),
    ]}
    report = _run(stub, manifest, tmp_path)

    metrics = report["groups"]["main_acceptance"]["metrics"]
    assert metrics == report["metrics"]
    assert metrics["fields"]["inverter_id"]["accuracy"] == 1.0
    assert metrics["prediction_status"] == _prediction_status(
        2, 2, **{name: {"confirmed": 2, "inferred": 0, "unresolved": 0}
                 for name in ("inverter_id", "mppt", "terminal")}
    )
    assert metrics["full_truth"]["strings"] == {
        "truth": 3, "matched": 2, "missing": 1, "recall": 0.666667,
        "strict_matched": 2, "strict_precision": 1.0,
        "strict_recall": 0.666667, "strict_f1": 0.8,
    }
    assert metrics["full_truth"]["edges"]["truth"] == 3
    assert metrics["full_truth"]["edges"]["predicted"] == 2
    assert metrics["full_truth"]["edges"]["correct"] == 2
    assert metrics["full_truth"]["edges"]["recall"] == 0.666667
    inv = metrics["full_truth"]["fields"]["inverter_id"]
    assert inv == {
        "annotated": 3, "truth_missing": 0, "truth_unresolved": 0,
        "confirmed": 2, "inferred": 0, "unresolved": 0, "missing": 1,
        "correct": 2, "incorrect": 0, "accuracy": 0.666667,
    }


def test_aggregate_metrics_keeps_legacy_shape_without_supplemental_blocks() -> None:
    legacy = {
        "modules": {"predicted": 2, "truth": 2, "matched": 2},
        "strings": {"predicted": 2, "truth": 2, "matched": 2, "member_exact": 2,
                    "edge_correct": 1, "edge_predicted": 2, "edge_truth": 2},
        "fields": {
            name: {"correct": 1, "incorrect": 0, "missing": 0}
            for name in ("inverter_id", "mppt", "terminal")
        },
        "electrical": {"predicted_strings": 2, "unresolved_strings": 0},
    }
    metrics = aggregate_metrics([{"metrics": legacy}])

    assert set(metrics) == {"booklets", "modules", "strings", "fields", "electrical"}
    assert metrics["modules"]["f1"] == 1.0
    assert metrics["strings"]["edge_f1"] == 0.5
    assert metrics["fields"]["inverter_id"]["accuracy"] == 1.0

    old_full_truth = {
        **legacy,
        "full_truth": {
            "strings": {"truth": 2, "matched": 1, "missing": 1, "recall": 0.5},
            "edges": {"truth": 1, "predicted": 1, "correct": 1},
            "fields": {
                name: {
                    "annotated": 0, "truth_missing": 0, "truth_unresolved": 0,
                    "confirmed": 0, "inferred": 0, "unresolved": 0,
                    "missing": 0, "correct": 0, "incorrect": 0,
                }
                for name in ("inverter_id", "mppt", "terminal")
            },
        },
    }
    old_aggregate = aggregate_metrics([{"metrics": old_full_truth}])
    assert old_aggregate["full_truth"]["strings"] == {
        "truth": 2, "matched": 1, "missing": 1, "recall": 0.5,
    }
    mixed = aggregate_metrics([
        {"metrics": old_full_truth},
        {"metrics": evaluate_topology(PREDICTION, TRUTH)},
    ])
    assert not any(key.startswith("strict_") for key in mixed["full_truth"]["strings"])


@pytest.mark.parametrize("status", ["incomplete", "failed", "cancelled"])
def test_terminal_non_success_does_not_download_or_score(tmp_path: Path, status: str) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    error = "runtime failure" if status == "failed" else None
    stub = _Stub(jobs=[_job(status, error=error)], pages=[409])
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["status"] == status
    assert item["preview"]["page_status"] == 409
    assert item["preview"]["metrics_status"] == "unavailable"
    assert item["preview"]["metrics"] is None
    assert item["delivery"]["metrics_status"] == "unfinished"
    assert item["delivery"]["metrics"] is None
    assert item["error"] == (error or f"job ended with status {status}")
    assert report["finished"] == 0 and report["scored"] == 0
    assert report["metrics"] is None
    assert not any(path.endswith("/download") for _, path in stub.calls)


def test_submission_and_status_errors_are_explicit(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    manifest = {"booklets": [_booklet(tmp_path)]}

    rejected = _Stub(jobs=[_job("queued")], create=503)
    report = _run(rejected, manifest, tmp_path)
    assert report["results"][0]["status"] == "submission_failed"
    assert "HTTP 503" in report["results"][0]["error"]
    assert report["scored"] == 0 and report["metrics"] is None
    assert not any(method == "GET" for method, _ in rejected.calls)

    missing = _Stub(jobs=[404])
    report = _run(missing, manifest, tmp_path)
    assert report["results"][0]["status"] == "not_found"
    assert "HTTP 404" in report["results"][0]["error"]
    assert report["results"][0]["preview"]["metrics_status"] == "unavailable"
    assert report["scored"] == 0 and report["metrics"] is None
    assert not any(path.startswith(f"/jobs/{JOB_ID}/preview") for _, path in missing.calls)


def test_preview_page_404_and_preview_download_404_do_not_block_delivery(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery = _download("d-1", "completed")
    delivery_index = _delivery_index("d-1", delivery)

    page_missing = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1", index=delivery_index),
        ],
        pages=[404],
        deliveries=[delivery],
    )
    report = _run(page_missing, {"booklets": [_booklet(tmp_path)]}, tmp_path)
    item = report["results"][0]
    assert item["preview"]["page_status"] == 404
    assert item["preview"]["download_status"] is None
    assert item["preview"]["metrics_status"] == "download_error"
    assert "HTTP 404" in item["preview"]["error"]
    assert item["preview"]["metrics"] is None
    assert item["delivery"]["metrics_status"] == "scored"
    assert report["preview_scored"] == 0 and report["scored"] == 1
    assert not any(path.endswith("/preview/download") for _, path in page_missing.calls)

    preview_missing = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1", index=delivery_index),
        ],
        pages=[_page()],
        previews=[404],
        deliveries=[delivery],
    )
    report = _run(preview_missing, {"booklets": [_booklet(tmp_path)]}, tmp_path)
    item = report["results"][0]
    assert item["preview"]["page_status"] == 200
    assert item["preview"]["download_status"] == 404
    assert item["preview"]["metrics_status"] == "download_error"
    assert "preview/download returned HTTP 404" in item["preview"]["error"]
    assert item["preview"]["metrics"] is None
    assert item["delivery"]["metrics_status"] == "scored"
    assert report["preview_scored"] == 0 and report["scored"] == 1


def test_preview_download_409_is_retried_until_full_preview_is_readable(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery = _download("d-1", "completed")
    stub = _Stub(
        jobs=[
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
            _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
            _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                 index=_delivery_index("d-1", delivery)),
        ],
        pages=[_page(), _page()],
        previews=[409, _download("pv-1", "completed")],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["preview"]["available"] is True
    assert item["preview"]["download_status"] == 200
    assert item["preview"]["metrics_status"] == "scored"
    assert item["preview"]["metrics"] == evaluate_topology(PREDICTION, TRUTH)
    assert len([call for call in stub.calls if call[1].endswith("/preview/download")]) == 2
    assert report["preview_scored"] == 1 and report["scored"] == 1


_BAD_TOPOLOGY = {"modules": [], "strings": [], "electrical_topology": {"string_connections": []}}


@pytest.mark.parametrize("target", ["preview", "delivery"])
def test_invalid_download_topology_is_not_scored(tmp_path: Path, target: str) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    if target == "preview":
        delivery = _download("d-1", "completed")
        stub = _Stub(
            jobs=[
                _job("running", available=True, first=FIRST_PREVIEW_AT, version="pv-1"),
                _job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                     index=_delivery_index("d-1", delivery)),
            ],
            pages=[_page()],
            previews=[_download("pv-1", "completed", _BAD_TOPOLOGY)],
            deliveries=[delivery],
        )
    else:
        stub = _success_stub(delivery=_download("d-1", "completed", _BAD_TOPOLOGY))
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    if target == "preview":
        assert item["preview"]["metrics_status"] == "invalid_prediction"
        assert "topology.modules" in item["preview"]["metrics_error"]
        assert item["preview"]["metrics"] is None
        assert item["delivery"]["metrics_status"] == "scored"
        assert report["preview_scored"] == 0 and report["scored"] == 1
        assert report["valid_deliveries"] == 1
    else:
        assert item["preview"]["metrics_status"] == "scored"
        assert item["delivery"]["metrics_status"] == "invalid_prediction"
        assert "topology.modules" in item["delivery"]["metrics_error"]
        assert item["delivery"]["metrics"] is None
        assert item["delivery"]["seconds"] is None
        assert report["preview_scored"] == 1 and report["scored"] == 0
        assert report["metrics"] is None
        assert report["valid_deliveries"] == 0
        assert report["timing"]["delivery_seconds"]["count"] == 0


@pytest.mark.parametrize("status", [404, 409])
def test_official_download_404_and_409_are_not_scored(tmp_path: Path, status: int) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    report = _run(_success_stub(delivery=status), {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["delivery"]["download_status"] == status
    assert item["delivery"]["metrics_status"] == "download_error"
    assert f"HTTP {status}" in item["delivery"]["error"]
    assert item["delivery"]["metrics"] is None
    assert item["delivery"]["seconds"] is None
    assert report["scored"] == 0 and report["unscored"] == 1
    assert report["metrics"] is None
    assert report["preview_scored"] == 1


@pytest.mark.parametrize(
    ("case", "error_fragment"),
    [
        ("provisional", "provisional"),
        ("download_version", "version"),
        ("download_status", "status"),
        ("job_id", "job ID"),
        ("index_job_id", "index"),
        ("missing_index", "published index"),
        ("missing_index_version", "version"),
        ("digest", "digest"),
        ("size", "size"),
    ],
)
def test_inconsistent_official_delivery_is_not_scored_or_timed(
    tmp_path: Path, case: str, error_fragment: str,
) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    document = _download("d-1", "completed")
    index: dict[str, Any] | None = _delivery_index("d-1", document)
    job_id = JOB_ID
    if case == "provisional":
        document["provisional"] = True
        index = _delivery_index("d-1", document)
    elif case == "download_version":
        index = {**index, "version": "d-2"}
    elif case == "download_status":
        document["status"] = "completed_with_unresolved"
        index = _delivery_index("d-1", document)
    elif case == "job_id":
        job_id = "job-2"
        index = _delivery_index("d-1", document, job_id=job_id)
    elif case == "index_job_id":
        index = {**index, "job_id": "job-2"}
    elif case == "missing_index":
        index = None
    elif case == "missing_index_version":
        index = {key: value for key, value in index.items() if key != "version"}
    elif case == "digest":
        index = {**index, "delivery_sha256": "0" * 64}
    elif case == "size":
        index = {**index, "result_size": int(index["result_size"]) + 1}
    stub = _Stub(
        jobs=[_job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                   first_version="pv-1", index=index, job_id=job_id)],
        pages=[_page()],
        previews=[_download("pv-1", "completed")],
        deliveries=[document],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["delivery"]["download_status"] == 200
    assert item["delivery"]["metrics_status"] == "delivery_inconsistent"
    assert error_fragment in item["delivery"]["error"]
    assert item["delivery"]["version"] is None and item["delivery"]["status"] is None
    assert item["delivery"]["metrics"] is None
    assert item["delivery"]["seconds"] is None and item["delivery"]["target_met"] is None
    assert report["finished"] == 1
    assert report["valid_deliveries"] == 0
    assert report["delivery_consistency_failures"] == 1
    assert report["scored"] == 0 and report["unscored"] == 1
    assert report["metrics"] is None
    assert report["timing"]["delivery_seconds"]["count"] == 0
    assert report["preview_scored"] == 1


def test_inconsistent_delivery_without_truth_is_not_timed(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    document = _download("d-1", "completed")
    document["provisional"] = True
    index = _delivery_index("d-1", document)
    stub = _Stub(
        jobs=[_job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                   first_version="pv-1", index=index)],
        pages=[_page()],
        previews=[_download("pv-1", "completed")],
        deliveries=[document],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path, truth=None)]}, tmp_path)

    item = report["results"][0]
    assert item["truth_status"] == "missing"
    assert item["delivery"]["metrics_status"] == "delivery_inconsistent"
    assert report["finished"] == 1 and report["valid_deliveries"] == 0
    assert report["delivery_consistency_failures"] == 1
    assert report["scored"] == 0 and report["unscored"] == 1
    assert report["timing"]["delivery_seconds"]["count"] == 0


def test_minimal_published_index_without_digest_and_size_still_scores(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    delivery = _download("d-1", "completed")
    stub = _Stub(
        jobs=[_job("completed", available=True, first=FIRST_PREVIEW_AT, version="pv-1",
                   first_version="pv-1", index={"version": "d-1"})],
        pages=[_page()],
        previews=[_download("pv-1", "completed")],
        deliveries=[delivery],
    )
    report = _run(stub, {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["delivery"]["metrics_status"] == "scored"
    assert item["delivery"]["valid"] is True
    assert report["valid_deliveries"] == 1
    assert report["delivery_consistency_failures"] == 0
    assert report["timing"]["delivery_seconds"]["count"] == 1


def test_evaluation_timeout_is_recorded_without_scoring(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    stub = _Stub(jobs=[_job("running")], pages=[409])
    now = 0.0

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    report = _run(
        stub, {"booklets": [_booklet(tmp_path)]}, tmp_path,
        poll_interval=0.25, timeout_seconds=1.0, clock=clock, sleep=sleep,
    )
    item = report["results"][0]
    assert item["status"] == "timed_out"
    assert "timed out" in item["error"]
    assert item["preview"]["page_status"] == 409
    assert item["preview"]["metrics_status"] == "unavailable"
    assert item["delivery"]["metrics_status"] == "timed_out"
    assert report["scored"] == 0 and report["metrics"] is None
    assert not any(path.endswith("/download") for _, path in stub.calls)


@pytest.mark.parametrize(("delta", "within_target"), [(120, True), (1801, False)])
def test_preview_timing_uses_server_timestamps_and_30_minute_target(
    tmp_path: Path, delta: int, within_target: bool,
) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    created = datetime.fromisoformat(CREATED_AT)
    first = (created + timedelta(seconds=delta)).isoformat()
    report = _run(_success_stub(first=first), {"booklets": [_booklet(tmp_path)]}, tmp_path)

    item = report["results"][0]
    assert item["preview"]["seconds"] == float(delta)
    assert item["preview"]["timing_source"] == "server_timestamps"
    assert item["preview"]["target_met"] is within_target
    timing = report["timing"]["first_preview_seconds"]
    assert timing["count"] == 1
    assert timing["within_target"] == (1 if within_target else 0)
    assert timing["mean"] == float(delta)
    assert timing["max"] == float(delta)
    assert report["timing"]["target_seconds"] == 1800.0


def test_delivery_timing_is_end_to_end_and_uses_30_minute_target(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    ticks = iter([0.0, 0.0, 1801.0, 1801.0])
    report = _run(
        _success_stub(), {"booklets": [_booklet(tmp_path)]}, tmp_path,
        clock=lambda: next(ticks),
    )

    item = report["results"][0]
    assert item["delivery"]["seconds"] == 1801.0
    assert item["delivery"]["target_met"] is False
    timing = report["timing"]["delivery_seconds"]
    assert timing["count"] == 1 and timing["within_target"] == 0
    assert timing["max"] == 1801.0


def test_delivery_timing_stops_at_http_download_before_local_scoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    stub = _success_stub()
    now = 0.0
    scoring_delivery = False
    original_score = evaluation._score

    def clock() -> float:
        return now

    def slow_score(*args: Any, **kwargs: Any):
        nonlocal now
        result = original_score(*args, **kwargs)
        if scoring_delivery:
            now += 100.0
        return result

    def transport(request: httpx.Request) -> httpx.Response:
        nonlocal now, scoring_delivery
        if request.method == "GET" and request.url.path == f"/jobs/{JOB_ID}/download":
            now = 5.0
            scoring_delivery = True
        return stub(request)

    monkeypatch.setattr(evaluation, "_score", slow_score)
    client = httpx.Client(base_url="http://test", transport=httpx.MockTransport(transport))
    try:
        report = evaluation.run_evaluation(
            {"booklets": [_booklet(tmp_path)]}, client=client, token=TOKEN,
            manifest_dir=tmp_path, poll_interval=0.0, clock=clock,
        )
    finally:
        client.close()

    item = report["results"][0]
    assert item["delivery"]["metrics_status"] == "scored"
    assert item["delivery"]["valid"] is True
    assert item["delivery"]["seconds"] == 5.0
    assert item["delivery"]["target_met"] is True


def test_groups_are_reported_separately(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    manifest = {
        "booklets": [
            _booklet(tmp_path, name="main-book", group="main_acceptance"),
            _booklet(tmp_path, name="regression-book", group="multi_book_regression"),
            _booklet(tmp_path, name="blind-book", group="independent_blind"),
        ]
    }
    report = _run(_success_stub(), manifest, tmp_path)

    assert list(report["groups"]) == list(evaluation.GROUPS)
    for group in evaluation.GROUPS:
        summary = report["groups"][group]
        assert summary["booklets"] == 1
        assert summary["scored"] == 1 and summary["preview_scored"] == 1
        assert summary["metrics"]["booklets"] == 1
        assert summary["metrics"]["full_truth"]["strings"]["strict_f1"] == 1.0
    assert report["booklets"] == 3 and report["scored"] == 3


def test_summarize_actions_offline_and_in_report(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    actions_path = tmp_path / "work" / JOB_ID / "actions.jsonl"
    actions_path.parent.mkdir(parents=True)
    events = [
        {"role": "runtime", "tool": "model_call", "seconds": 1.5, "input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500},
        {"role": "runtime", "tool": "model_error", "seconds": 0.5, "error": "TimeoutError"},
        {"role": "runtime", "tool": "model_call", "seconds": 2.0, "input_tokens": 2000, "output_tokens": 1000, "total_tokens": 3000},
        {"role": "runtime", "tool": "run_end", "status": "delivered", "problems": 0, "seconds": 10.0},
        {"role": "lead", "tool": "view_unit", "args": {"unit_id": "P1"}, "seconds": 0.1},
        {"role": "lead", "tool": "view_unit", "args": {"unit_id": "P1", "bbox": [0, 0, 10, 10]}, "seconds": 0.2},
        {"role": "lead", "tool": "calibrate_region", "args": {"unit_id": "P1"}, "seconds": 0.3},
        {"role": "lead", "tool": "extract", "error": "ValueError"},
        {"role": "lead", "tool": "extract", "args": {"config": {}}, "seconds": 1.0},
        {"role": "lead", "tool": "extract", "args": {"config": {}}, "seconds": 1.1},
        {"role": "lead", "tool": "request_delivery", "decision": "first", "problems": 3},
        {"role": "lead", "tool": "request_delivery", "decision": "second", "problems": 1},
        {"role": "lead", "tool": "request_delivery", "decision": "final", "problems": 0},
    ]
    lines = [json.dumps(event) for event in events] + ["not-json", "[1, 2]"]
    actions_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    unpriced = evaluation.summarize_actions(actions_path)
    assert unpriced["events"] == 13 and unpriced["invalid_lines"] == 2
    assert unpriced["model_calls"] == 2 and unpriced["model_errors"] == 1
    assert unpriced["model_attempts"] == 3 and unpriced["model_error_recoveries"] == 1
    assert unpriced["model_seconds"] == pytest.approx(4.0)
    assert unpriced["input_tokens"] == 3000 and unpriced["output_tokens"] == 1500 and unpriced["total_tokens"] == 4500
    assert unpriced["tool_calls"] == 9 and unpriced["tool_errors"] == 1
    assert unpriced["tool_calls_by_name"] == {
        "calibrate_region": 1, "extract": 3, "request_delivery": 3, "view_unit": 2,
    }
    assert unpriced["tool_seconds"] == pytest.approx(2.7)
    assert unpriced["tool_error_recoveries"] == 1
    assert unpriced["run_seconds"] == 10.0
    assert unpriced["run_status"] == "delivered" and unpriced["run_problems"] == 0
    assert unpriced["crops"] == 1 and unpriced["calibrations"] == 1
    assert unpriced["extract_calls"] == 2 and unpriced["reruns"] == 1
    assert unpriced["delivery_attempts"] == 3
    assert unpriced["delivery_rejections"] == 2 and unpriced["delivery_acceptances"] == 1
    assert unpriced["delivery_problem_reduction"] == 3
    assert unpriced["final_delivery_problems"] == 0
    assert unpriced["model_errors_unrecovered"] == 0
    assert unpriced["model_by_role"] == {
        "unknown": {
            "successes": 2, "errors": 1, "recoveries": 1, "unrecovered_errors": 0,
            "seconds": 4.0, "input_tokens": 3000, "output_tokens": 1500, "total_tokens": 4500,
            "calls_with_tool_requests": 0, "truncated_calls": 0,
        }
    }
    assert unpriced["continuations"] == {"requested": 0, "stopped": 0, "by_role": {}}
    assert unpriced["delegations"] == {
        "started": 0, "graph_created": 0, "graph_reused": 0, "history_inherited": 0, "by_role": {},
    }
    assert unpriced["cost"] is None

    pricing = TokenPricing(input_per_million=2.0, output_per_million=6.0, currency="CNY")
    priced = evaluation.summarize_actions(actions_path, pricing=pricing)
    assert priced["cost"]["input"] == pytest.approx(0.006)
    assert priced["cost"]["output"] == pytest.approx(0.009)
    assert priced["cost"]["total"] == pytest.approx(0.015)
    assert priced["cost"]["currency"] == "CNY"

    report = _run(
        _success_stub(), {"booklets": [_booklet(tmp_path)]}, tmp_path,
        actions_dir=tmp_path / "work", pricing=pricing,
    )
    assert report["results"][0]["actions"] == priced
    assert report["actions"]["booklets"] == 1
    assert report["actions"]["tool_calls"] == 9
    assert report["actions"]["input_tokens"] == 3000
    assert report["actions"]["model_errors_unrecovered"] == 0
    assert report["actions"]["model_by_role"] == unpriced["model_by_role"]
    assert report["actions"]["continuations"] == unpriced["continuations"]
    assert report["actions"]["delegations"] == unpriced["delegations"]
    assert report["actions"]["cost"]["total"] == pytest.approx(0.015)

    missing = _run(
        _success_stub(), {"booklets": [_booklet(tmp_path, actions="missing-actions.jsonl")]}, tmp_path,
    )
    assert missing["results"][0]["actions"] is None
    assert missing["results"][0]["actions_error"] == "actions file not found"


def test_summarize_actions_isolates_roles_and_reports_observable_model_signals(
    tmp_path: Path,
) -> None:
    actions_path = tmp_path / "actions.jsonl"
    events = [
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "main", "agent_role": "lead",
            "finish_reason": "tool_calls", "tool_calls": 2, "seconds": 2.0,
            "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
        },
        {
            "role": "runtime", "tool": "model_error", "agent_kind": "main", "agent_role": "lead",
            "seconds": 1.0, "error": "TimeoutError",
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "subagent", "agent_role": "reviewer",
            "finish_reason": "stop", "tool_calls": 0, "seconds": 3.0,
            "input_tokens": 50, "output_tokens": 10, "total_tokens": 60,
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "subagent", "agent_role": "analyst",
            "finish_reason": "length", "tool_calls": 0, "seconds": 4.0,
            "input_tokens": 70, "output_tokens": 0, "total_tokens": 70,
        },
        {
            "role": "runtime", "tool": "model_error", "agent_kind": "main", "agent_role": "lead",
            "seconds": 1.5, "error": "SECRET_ERROR https://secret.invalid/error",
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "main", "agent_role": "lead",
            "finish_reason": "length", "tool_calls": 0, "seconds": 2.5,
            "input_tokens": 300, "output_tokens": 40, "total_tokens": 340,
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "subagent",
            "agent_role": "general-purpose", "finish_reason": "tool_calls", "tool_calls": 3,
            "seconds": 1.2, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "subagent",
            "agent_role": "SECRET_ROLE https://secret.invalid/role", "finish_reason": "stop",
            "tool_calls": 0, "seconds": 0.5, "input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
        },
        {"role": "runtime", "tool": "continuation_requested", "reason": "length", "attempt": 1},
        {"role": "runtime", "tool": "continuation_requested", "reason": "stage", "attempt": 2},
        {"role": "runtime", "tool": "continuation_stopped", "reason": "limit", "attempts": 2},
        {
            "role": "runtime", "tool": "continuation_requested", "agent_kind": "main",
            "agent_role": "lead", "reason": "length",
        },
        {
            "role": "runtime", "tool": "continuation_stopped", "agent_kind": "main",
            "agent_role": "lead", "reason": "limit",
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "agent_role": "general-purpose", "unit_count": 2,
            "graph_reused": False, "history_inherited": False,
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "agent_role": "general-purpose", "unit_count": 2,
            "graph_reused": True, "history_inherited": True,
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "agent_role": "analyst", "unit_count": 1,
            "graph_reused": True, "history_inherited": False,
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "agent_role": "reviewer", "unit_count": 1,
            "graph_reused": False, "history_inherited": False,
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "unit_count": 1, "graph_reused": False, "history_inherited": False,
        },
        {
            "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
            "agent_role": "SECRET_ROLE https://secret.invalid/role", "unit_count": 1,
            "graph_reused": False, "history_inherited": False,
            "description": "SECRET_DESCRIPTION https://secret.invalid/desc",
            "unit_ids": ["SECRET_UNIT_ID"], "history": "SECRET_HISTORY",
        },
        {
            "role": "lead", "tool": "view_unit",
            "args": {"raw": "RAW_SITE_ANSWER https://secret.invalid/site"}, "seconds": 0.1,
        },
    ]
    actions_path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")

    summary = evaluation.summarize_actions(actions_path)

    assert summary["model_calls"] == 6
    assert summary["model_errors"] == 2
    assert summary["model_attempts"] == 8
    assert summary["model_error_recoveries"] == 1
    assert summary["model_errors_unrecovered"] == 1
    assert summary["input_tokens"] == 531
    assert summary["output_tokens"] == 76
    assert summary["total_tokens"] == 607
    assert summary["model_seconds"] == pytest.approx(15.7)
    assert summary["tool_calls"] == 1 and summary["tool_seconds"] == pytest.approx(0.1)
    assert summary["tool_calls_by_name"] == {"view_unit": 1}
    assert summary["model_by_role"] == {
        "analyst": {
            "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
            "seconds": 4.0, "input_tokens": 70, "output_tokens": 0, "total_tokens": 70,
            "calls_with_tool_requests": 0, "truncated_calls": 1,
        },
        "general-purpose": {
            "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
            "seconds": 1.2, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
            "calls_with_tool_requests": 1, "truncated_calls": 0,
        },
        "lead": {
            "successes": 2, "errors": 2, "recoveries": 1, "unrecovered_errors": 1,
            "seconds": 7.0, "input_tokens": 400, "output_tokens": 60, "total_tokens": 460,
            "calls_with_tool_requests": 1, "truncated_calls": 1,
        },
        "other": {
            "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
            "seconds": 0.5, "input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
            "calls_with_tool_requests": 0, "truncated_calls": 0,
        },
        "reviewer": {
            "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
            "seconds": 3.0, "input_tokens": 50, "output_tokens": 10, "total_tokens": 60,
            "calls_with_tool_requests": 0, "truncated_calls": 0,
        },
    }
    assert summary["continuations"] == {
        "requested": 3,
        "stopped": 2,
        "by_role": {
            "lead": {"requested": 1, "stopped": 1},
            "unknown": {"requested": 2, "stopped": 1},
        },
    }
    assert summary["delegations"] == {
        "started": 6,
        "graph_created": 4,
        "graph_reused": 2,
        "history_inherited": 1,
        "by_role": {
            "analyst": {"started": 1, "graph_created": 0, "graph_reused": 1, "history_inherited": 0},
            "general-purpose": {"started": 2, "graph_created": 1, "graph_reused": 1, "history_inherited": 1},
            "other": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
            "reviewer": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
            "unknown": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
        },
    }
    rendered = json.dumps(summary, ensure_ascii=False)
    assert "SECRET_ROLE" not in rendered
    assert "SECRET_ERROR" not in rendered
    assert "RAW_SITE_ANSWER" not in rendered
    assert "SECRET_DESCRIPTION" not in rendered
    assert "SECRET_UNIT_ID" not in rendered
    assert "SECRET_HISTORY" not in rendered
    assert "secret.invalid" not in rendered


def test_summarize_actions_without_usage_keeps_tokens_and_cost_null(tmp_path: Path) -> None:
    actions_path = tmp_path / "actions.jsonl"
    events = [
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "main", "agent_role": "lead",
            "finish_reason": "stop", "tool_calls": 0, "seconds": 1.25,
        },
        {
            "role": "runtime", "tool": "model_error", "agent_kind": "subagent", "agent_role": "reviewer",
            "seconds": 0.75,
        },
        {
            "role": "runtime", "tool": "model_call", "agent_kind": "subagent", "agent_role": "reviewer",
            "finish_reason": "tool_calls", "tool_calls": 1, "seconds": 2.0,
        },
    ]
    actions_path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    pricing = TokenPricing(input_per_million=1.0, output_per_million=2.0, currency="CNY")

    summary = evaluation.summarize_actions(actions_path, pricing=pricing)

    assert summary["input_tokens"] is None
    assert summary["output_tokens"] is None
    assert summary["total_tokens"] is None
    assert summary["cost"] is None
    assert summary["model_by_role"]["lead"] == {
        "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
        "seconds": 1.25, "input_tokens": None, "output_tokens": None, "total_tokens": None,
        "calls_with_tool_requests": 0, "truncated_calls": 0,
    }
    assert summary["model_by_role"]["reviewer"] == {
        "successes": 1, "errors": 1, "recoveries": 1, "unrecovered_errors": 0,
        "seconds": 2.75, "input_tokens": None, "output_tokens": None, "total_tokens": None,
        "calls_with_tool_requests": 1, "truncated_calls": 0,
    }


def test_report_action_aggregation_keeps_group_and_booklet_boundaries(tmp_path: Path) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    action_files = {
        "a.jsonl": [
            {
                "role": "runtime", "tool": "model_call", "agent_role": "lead",
                "finish_reason": "tool_calls", "tool_calls": 1, "seconds": 1.0,
                "input_tokens": 50, "output_tokens": 10, "total_tokens": 60,
            },
            {"role": "runtime", "tool": "model_error", "agent_role": "lead", "seconds": 0.5},
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "general-purpose", "unit_count": 2,
                "graph_reused": False, "history_inherited": False,
            },
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "general-purpose", "unit_count": 2,
                "graph_reused": True, "history_inherited": True,
            },
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "reviewer", "unit_count": 1,
                "graph_reused": False, "history_inherited": False,
            },
            {
                "role": "runtime", "tool": "continuation_requested", "agent_kind": "main",
                "agent_role": "lead", "reason": "length",
            },
            {
                "role": "runtime", "tool": "continuation_stopped", "agent_kind": "main",
                "agent_role": "lead", "reason": "limit",
            },
        ],
        "b.jsonl": [
            {
                "role": "runtime", "tool": "model_call", "agent_role": "lead",
                "finish_reason": "length", "tool_calls": 0, "seconds": 2.0,
                "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            },
            {"role": "runtime", "tool": "continuation_requested", "reason": "length"},
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "general-purpose", "unit_count": 1,
                "graph_reused": True, "history_inherited": False,
            },
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "analyst", "unit_count": 1,
                "graph_reused": False, "history_inherited": False,
            },
        ],
        "c.jsonl": [
            {
                "role": "runtime", "tool": "model_call", "agent_role": "reviewer",
                "finish_reason": "tool_calls", "tool_calls": 1, "seconds": 3.0,
                "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
            },
            {
                "role": "runtime", "tool": "delegation_started", "agent_kind": "subagent",
                "agent_role": "reviewer", "unit_count": 1,
                "graph_reused": False, "history_inherited": False,
            },
        ],
    }
    for name, events in action_files.items():
        (tmp_path / name).write_text(
            "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
        )
    manifest = {
        "booklets": [
            _booklet(tmp_path, name="a", group="main_acceptance", actions="a.jsonl"),
            _booklet(tmp_path, name="b", group="main_acceptance", actions="b.jsonl"),
            _booklet(tmp_path, name="c", group="independent_blind", actions="c.jsonl"),
        ]
    }

    report = _run(_success_stub(), manifest, tmp_path)

    assert report["booklets"] == 3
    for result in report["results"]:
        assert "booklets" not in result["actions"]
    assert report["results"][0]["actions"]["model_by_role"]["lead"]["unrecovered_errors"] == 1
    assert report["results"][0]["actions"]["delegations"] == {
        "started": 3,
        "graph_created": 2,
        "graph_reused": 1,
        "history_inherited": 1,
        "by_role": {
            "general-purpose": {"started": 2, "graph_created": 1, "graph_reused": 1, "history_inherited": 1},
            "reviewer": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
        },
    }
    assert report["results"][1]["actions"]["model_by_role"]["lead"]["recoveries"] == 0

    group_main = report["groups"]["main_acceptance"]
    assert group_main["booklets"] == 2
    assert group_main["actions"]["booklets"] == 2
    assert group_main["actions"]["model_calls"] == 2 and group_main["actions"]["tool_calls"] == 0
    assert group_main["actions"]["model_by_role"]["lead"] == {
        "successes": 2, "errors": 1, "recoveries": 0, "unrecovered_errors": 1,
        "seconds": 3.5, "input_tokens": 150, "output_tokens": 30, "total_tokens": 180,
        "calls_with_tool_requests": 1, "truncated_calls": 1,
    }
    assert group_main["actions"]["continuations"] == {
        "requested": 2, "stopped": 1,
        "by_role": {
            "lead": {"requested": 1, "stopped": 1},
            "unknown": {"requested": 1, "stopped": 0},
        },
    }
    assert group_main["actions"]["delegations"] == {
        "started": 5,
        "graph_created": 3,
        "graph_reused": 2,
        "history_inherited": 1,
        "by_role": {
            "analyst": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
            "general-purpose": {"started": 3, "graph_created": 1, "graph_reused": 2, "history_inherited": 1},
            "reviewer": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
        },
    }
    group_blind = report["groups"]["independent_blind"]
    assert group_blind["actions"]["booklets"] == 1
    assert set(group_blind["actions"]["model_by_role"]) == {"reviewer"}
    assert group_blind["actions"]["delegations"] == {
        "started": 1,
        "graph_created": 1,
        "graph_reused": 0,
        "history_inherited": 0,
        "by_role": {
            "reviewer": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
        },
    }

    assert report["actions"]["booklets"] == 3
    assert report["actions"]["model_calls"] == 3 and report["actions"]["tool_calls"] == 0
    assert report["actions"]["model_errors_unrecovered"] == 1
    assert report["actions"]["model_by_role"]["lead"] == {
        "successes": 2, "errors": 1, "recoveries": 0, "unrecovered_errors": 1,
        "seconds": 3.5, "input_tokens": 150, "output_tokens": 30, "total_tokens": 180,
        "calls_with_tool_requests": 1, "truncated_calls": 1,
    }
    assert report["actions"]["model_by_role"]["reviewer"] == {
        "successes": 1, "errors": 0, "recoveries": 0, "unrecovered_errors": 0,
        "seconds": 3.0, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
        "calls_with_tool_requests": 1, "truncated_calls": 0,
    }
    assert report["actions"]["continuations"] == group_main["actions"]["continuations"]
    assert report["actions"]["delegations"] == {
        "started": 6,
        "graph_created": 4,
        "graph_reused": 2,
        "history_inherited": 1,
        "by_role": {
            "analyst": {"started": 1, "graph_created": 1, "graph_reused": 0, "history_inherited": 0},
            "general-purpose": {"started": 3, "graph_created": 1, "graph_reused": 2, "history_inherited": 1},
            "reviewer": {"started": 2, "graph_created": 2, "graph_reused": 0, "history_inherited": 0},
        },
    }


def test_cli_group_filter_writes_report_without_network(tmp_path: Path, monkeypatch, capsys) -> None:
    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH)
    manifest_path = _write_json(
        tmp_path / "manifest.json",
        {
            "booklets": [
                _booklet(tmp_path, name="main-book", group="main_acceptance"),
                _booklet(tmp_path, name="regression-book", group="multi_book_regression"),
                _booklet(tmp_path, name="blind-book", group="independent_blind"),
            ]
        },
    )
    stub = _success_stub()
    real_client = httpx.Client

    def fake_client(*, base_url: str, timeout: float) -> httpx.Client:
        assert base_url == "http://test"
        assert timeout == 60.0
        return real_client(base_url=base_url, transport=httpx.MockTransport(stub))

    monkeypatch.setattr(evaluation.httpx, "Client", fake_client)
    output = tmp_path / "report.json"
    code = evaluation.main([
        str(manifest_path), "--base-url", "http://test", "--token", TOKEN,
        "--output", str(output), "--group", "independent_blind",
    ])

    assert code == 0
    assert capsys.readouterr().out == ""
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["booklets"] == 1
    assert report["results"][0]["name"] == "blind-book"
    assert report["results"][0]["group"] == "independent_blind"
    assert list(report["groups"]) == ["independent_blind"]
    assert TOKEN not in output.read_text(encoding="utf-8")
    posts = [item for item in stub.requests if item["method"] == "POST"]
    assert len(posts) == 1 and posts[0]["headers"]["authorization"] == f"Bearer {TOKEN}"


class _FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[str] = []

    def __call__(self, job_id: str) -> None:
        self.jobs.append(job_id)


class _ApiStorage:
    def __init__(self) -> None:
        self.inputs: dict[str, dict[str, bytes]] = {}
        self.preview_calls: list[tuple[int | None, int | None]] = []
        self.preview_downloads: list[str] = []
        self.delivery_downloads: list[str] = []

    def put_inputs(self, job_id: str, files: dict[str, bytes]) -> dict[str, str]:
        self.inputs[job_id] = dict(files)
        return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}

    def delete_inputs(self, job_id: str) -> None:
        self.inputs.pop(job_id, None)

    def preview(self, job_id: str, index: dict[str, Any], page: int | None = None,
                page_size: int | None = None) -> dict[str, Any]:
        self.preview_calls.append((page, page_size))
        page = 1 if page is None else page
        page_size = 50 if page_size is None else page_size
        topology = PREDICTION_TWO
        total = len(topology["strings"])
        pages = (total + page_size - 1) // page_size
        start = (page - 1) * page_size
        strings = topology["strings"][start:start + page_size]
        string_ids = {item["string_id"] for item in strings}
        module_ids = {member for item in strings for member in item["member_ids"]}
        records = [
            {
                "ordinal": start + offset,
                "string_id": item["string_id"],
                "string": item,
                "connection": next(
                    row for row in topology["electrical_topology"]["string_connections"]
                    if row["string_id"] == item["string_id"]
                ),
            }
            for offset, item in enumerate(strings)
        ]
        return {
            "schema_version": 1,
            "job_id": job_id,
            "version": index["version"],
            "provisional": True,
            "status": "completed",
            "working_status": "completed",
            "page": page,
            "page_size": page_size,
            "total": total,
            "pages": pages,
            "has_more": page < pages,
            "records": records,
            "items": records,
            "topology": {
                "modules": {key: value for key, value in topology["modules"].items() if key in module_ids},
                "strings": strings,
                "electrical_topology": {
                    "string_connections": [
                        row for row in topology["electrical_topology"]["string_connections"]
                        if row["string_id"] in string_ids
                    ],
                },
            },
        }

    def download_preview(self, job_id: str, index: dict[str, Any]) -> bytes:
        self.preview_downloads.append(job_id)
        return json.dumps(_download("pv-1", "completed", PREDICTION_TWO)).encode("utf-8")

    def download(self, job_id: str, index: dict[str, Any]) -> bytes:
        self.delivery_downloads.append(job_id)
        return _json_bytes(_download("d-1", "completed", PREDICTION_TWO))


def test_asgi_api_lifecycle_with_testclient_and_paginated_preview(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("pydantic_settings")
    pytest.importorskip("multipart")
    from fastapi.testclient import TestClient
    from pydantic import SecretStr

    from pv_service.api import create_app
    from pv_service.database import Repository
    from pv_service.settings import ServiceSettings

    _write_inputs(tmp_path)
    _write_json(tmp_path / "truth.json", TRUTH_TWO)
    settings = ServiceSettings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'service.db'}",
        redis_url="redis://localhost:6379/0",
        mongodb_uri="mongodb://localhost:27017",
        minio_endpoint="localhost:9000",
        minio_access_key="test-access",
        minio_secret_key=SecretStr("test-minio-secret"),
        minio_secure=False,
        minio_bucket="pv-results",
        work_root=tmp_path / "work",
        api_tokens={"evaluator": TOKEN},
    )
    repo = Repository(settings)
    storage = _ApiStorage()
    queue = _FakeQueue()
    app = create_app(settings, repository=repo, storage=storage, enqueue=queue)
    manifest = {"booklets": [_booklet(tmp_path, name="asgi-book")]}

    with TestClient(app) as client:
        state: dict[str, Any] = {"phase": 0}

        def advance(_delay: float) -> None:
            job_id = queue.jobs[-1]
            if state["phase"] == 0:
                queued = client.get(f"/jobs/{job_id}", headers=AUTH)
                assert queued.status_code == 200
                assert queued.json()["preview_available"] is False
                assert client.get(f"/jobs/{job_id}/preview", headers=AUTH).status_code == 409
                job = repo.get(job_id)
                assert job is not None
                first = (datetime.fromisoformat(job["created_at"]) + timedelta(seconds=90)).isoformat()
                assert repo.claim(job_id, "attempt-1")
                preview_index = {
                    "version": "pv-1",
                    "filename": f"{job_id}-preview.json",
                    "content_type": "application/json",
                }
                preview_state = {
                    "available": True, "first_available_at": first, "version": "pv-1", "index": preview_index,
                }
                assert repo.progress(job_id, "attempt-1", "running", {"preview": preview_state})
                state["preview"] = preview_state
                state["phase"] = 1
            elif state["phase"] == 1:
                delivery_index = {
                    **_delivery_index(
                        "d-1", _download("d-1", "completed", PREDICTION_TWO), job_id=job_id,
                    ),
                    "filename": f"{job_id}-d-1.json",
                    "content_type": "application/json",
                }
                assert repo.finish(
                    job_id, "attempt-1", "completed",
                    {"version": "d-1", "preview": state["preview"]}, index=delivery_index,
                )
                state["phase"] = 2

        report = evaluation.run_evaluation(
            manifest, client=client, token=TOKEN, manifest_dir=tmp_path,
            poll_interval=1.0, timeout_seconds=30.0, sleep=advance,
        )

    expected_metrics = evaluate_topology(PREDICTION_TWO, TRUTH_TWO)
    assert state["phase"] == 2
    assert report["booklets"] == 1 and report["finished"] == 1
    assert report["scored"] == 1 and report["preview_scored"] == 1
    assert report["valid_deliveries"] == 1 and report["delivery_consistency_failures"] == 0
    assert report["metrics"] == aggregate_metrics([{"metrics": expected_metrics}])
    item = report["results"][0]
    assert item["job_id"] == queue.jobs[0]
    assert item["preview"]["available"] is True
    assert item["preview"]["page_status"] == 200
    assert item["preview"]["download_status"] == 200
    assert item["preview"]["version"] == "pv-1"
    assert item["preview"]["seconds"] == 90.0
    assert item["preview"]["timing_source"] == "server_timestamps"
    assert item["preview"]["metrics"] == expected_metrics
    assert item["delivery"]["status"] == "completed"
    assert item["delivery"]["version"] == "d-1"
    assert item["delivery"]["download_status"] == 200
    assert item["delivery"]["metrics"] == expected_metrics
    assert item["delivery"]["valid"] is True
    assert storage.preview_calls == [(1, 1)]
    assert storage.preview_downloads == [queue.jobs[0]]
    assert storage.delivery_downloads == [queue.jobs[0]]
    repo.engine.dispose()
