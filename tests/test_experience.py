import json
from pathlib import Path
from pathlib import PurePosixPath

import pytest

import pv_agent.experience as experience
from pv_agent.experience import (
    METHOD_LIBRARY,
    collect_task_candidates,
    import_candidate,
    load_verified_experience,
    main,
    promote_candidate,
    verify_candidate,
)
from pv_topology.evaluation.topology_eval import evaluate_topology
from pv_topology.workspace import TaskStore


def _topology_pair(site_marker="SITE_SECRET"):
    inverter = f"INV-{site_marker}"
    predicted = {
        "modules": {
            "P1": {"center": [0.0, 0.0]},
            "P2": {"center": [10.0, 0.0]},
            "P3": {"center": [20.0, 0.0]},
        },
        "strings": [
            {
                "string_id": "A",
                "member_ids": ["P1", "P2"],
                "ordered_module_ids": ["P1", "P2"],
                "edges": [["P1", "P2"]],
            },
            {
                "string_id": "B",
                "member_ids": ["P3"],
                "ordered_module_ids": ["P3"],
                "edges": [],
            },
        ],
        "electrical_topology": {
            "string_connections": [
                {"string_id": "A", "inverter_id": inverter, "mppt": "MPPT-1", "terminal": "PV-1"},
                {"string_id": "B", "inverter_id": inverter, "mppt": "MPPT-2", "terminal": "PV-2"},
            ],
        },
    }
    truth = {
        "modules": [
            {"id": "T1", "center": [0.0, 0.0]},
            {"id": "T2", "center": [10.0, 0.0]},
            {"id": "T3", "center": [20.0, 0.0]},
        ],
        "strings": [
            {"id": "S1", "module_ids": ["T1", "T2"], "inverter_id": inverter, "mppt": "MPPT-1", "terminal": "PV-1"},
            {"id": "S2", "module_ids": ["T3"], "inverter_id": inverter, "mppt": "MPPT-2", "terminal": "PV-2"},
        ],
    }
    return predicted, truth


def _write_samples(path: Path, samples):
    path.write_text(json.dumps({"schema_version": 1, "samples": samples}), encoding="utf-8")


def _write_extraction_workspace(workspace: Path, task_id: str, issues):
    task_dir = TaskStore(workspace).task_directory(task_id, create=True)
    (task_dir / "result").mkdir(exist_ok=True)
    (task_dir / "result" / "issues.json").write_text(json.dumps({
        "schema_version": 1,
        "issues": issues,
        "open": sum(issue.get("status") == "open" for issue in issues),
        "unresolved": sum(issue.get("status") == "unresolved" for issue in issues),
    }), encoding="utf-8")
    (workspace / "booklet.json").write_text(json.dumps({"task_id": task_id}), encoding="utf-8")
    (workspace / "actions.jsonl").write_text(
        json.dumps({"role": "runtime", "tool": "booklet_bound", "task_id": task_id}) + "\n",
        encoding="utf-8",
    )
    return task_dir


def _one_sample(task_id, sample_id="reg-01"):
    predicted, truth = _topology_pair()
    return {
        "sample_id": sample_id,
        "task_id": task_id,
        "predicted": predicted,
        "truth": truth,
    }


def test_load_verified_experience_returns_empty_without_configuration_or_entries(tmp_path: Path):
    assert load_verified_experience(None) == {}
    assert load_verified_experience(tmp_path / "missing") == {}
    assert load_verified_experience(tmp_path) == {}


def test_collect_task_candidates_uses_only_safe_task_audit_codes(tmp_path: Path):
    store = tmp_path / "experience"
    task_dir = tmp_path / "task-audit"
    (task_dir / "result").mkdir(parents=True)
    task_id = "a" * 32
    (task_dir / "booklet.json").write_text(
        json.dumps({"task_id": task_id, "source": "SENSITIVE_DRAWING_NAME.pdf"}),
        encoding="utf-8",
    )
    (task_dir / "actions.jsonl").write_text(
        "\n".join([
            json.dumps({"role": "runtime", "tool": "booklet_bound", "task_id": task_id}),
            json.dumps({"role": "lead", "tool": "run_python", "script": "SENSITIVE_RAW_CODE"}),
            json.dumps({"role": "lead", "tool": "independent_review"}),
        ]) + "\n",
        encoding="utf-8",
    )
    (task_dir / "result" / "issues.json").write_text(
        json.dumps({"issues": [{
            "type": "access_table_conflict",
            "description": "SENSITIVE_SITE_ANSWER",
            "source_ref": {"path": "/SENSITIVE/ABSOLUTE/PATH"},
        }]}),
        encoding="utf-8",
    )

    candidates = collect_task_candidates(task_dir, store)
    assert {item["method_id"] for item in candidates} == {
        "access_table_reconciliation",
        "independent_final_check",
    }
    assert all(len(item["source_task_hashes"]) == 1 for item in candidates)
    assert all(item["source_sample_hashes"] == [] for item in candidates)
    assert (store / "candidates").is_dir()
    assert not (store / "verified").exists()
    stored_text = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((store / "candidates").glob("*.json"))
    )
    for secret in ("SENSITIVE", "/", ".pdf", task_id):
        assert secret not in stored_text
    assert load_verified_experience(store) == {}


def test_collect_task_candidates_rejects_corrupt_audit_without_partial_candidates(tmp_path: Path):
    store = tmp_path / "experience"
    task_dir = tmp_path / "broken-task"
    task_dir.mkdir()
    (task_dir / "booklet.json").write_text(json.dumps({"task_id": "a" * 32}), encoding="utf-8")
    (task_dir / "actions.jsonl").write_text('{"tool":"run_python"}\nnot-json\n', encoding="utf-8")

    with pytest.raises(ValueError, match="line 2"):
        collect_task_candidates(task_dir, store, method_ids=["independent_final_check"])
    assert not (store / "candidates").exists()


def test_import_candidate_allows_only_finite_safe_schema(tmp_path: Path):
    store = tmp_path / "experience"
    source_task = "a" * 32
    valid = {
        "method_id": "independent_final_check",
        "problem_types": ["string_coverage"],
        "source_task_ids": [source_task],
        "source_sample_ids": ["station143-orig-01"],
    }
    candidate = import_candidate(store, valid)
    assert candidate["candidate_id"].startswith("cand_")
    assert candidate["kind"] == "candidate"
    assert (store / "candidates" / f"{candidate['candidate_id']}.json").is_file()
    assert import_candidate(store, valid) == candidate
    candidate_text = (store / "candidates" / f"{candidate['candidate_id']}.json").read_text(encoding="utf-8")
    assert source_task not in candidate_text
    assert "station143-orig-01" not in candidate_text

    for field, value in (
        ("description", "SENSITIVE_MODEL_SELF_REPORT"),
        ("verified", True),
        ("metrics", {"passed": True}),
    ):
        with pytest.raises(ValueError, match="unsupported fields"):
            import_candidate(store, {**valid, field: value})
    with pytest.raises(ValueError, match="generic method vocabulary"):
        import_candidate(store, {**valid, "method_id": "freeform_model_method"})
    with pytest.raises(ValueError, match="at least one source"):
        import_candidate(store, {**valid, "source_task_ids": [], "source_sample_ids": []})


def test_verify_and_promote_use_topology_eval_and_expose_only_static_skill(tmp_path: Path):
    store = tmp_path / "experience"
    source_task = "a" * 32
    independent_task = "b" * 32
    candidate = import_candidate(store, {
        "method_id": "access_table_reconciliation",
        "problem_types": ["access_table_conflict"],
        "source_task_ids": [source_task],
    })
    sample = _one_sample(independent_task)
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [sample])

    report = verify_candidate(store, candidate["candidate_id"], samples_path)
    expected_metrics = evaluate_topology(sample["predicted"], sample["truth"])
    assert report["samples"][0]["metrics"] == expected_metrics
    assert report["passed"] is True
    assert load_verified_experience(store) == {}
    report_text = (store / "reports" / f"{candidate['candidate_id']}.json").read_text(encoding="utf-8")
    assert "SITE_SECRET" not in report_text
    assert "reg-01" not in report_text
    assert source_task not in report_text
    assert independent_task not in report_text
    assert str(tmp_path) not in report_text
    candidate_text = (store / "candidates" / f"{candidate['candidate_id']}.json").read_text(encoding="utf-8")
    assert source_task not in candidate_text

    record = promote_candidate(
        store,
        candidate["candidate_id"],
        samples_path,
        reviewed_by="reviewer-1",
    )
    assert record["kind"] == "verified_experience"
    assert record["reviewed_by"] == "reviewer-1"
    assert (store / "candidates" / f"{candidate['candidate_id']}.json").is_file()

    verified_text = (store / "verified" / "access_table_reconciliation.json").read_text(encoding="utf-8")
    assert "SITE_SECRET" not in verified_text
    assert source_task not in verified_text
    assert independent_task not in verified_text

    loaded = load_verified_experience(store)
    skill_path = "/skills/experience-access-table-reconciliation/SKILL.md"
    assert set(loaded) == {skill_path}
    parts = PurePosixPath(skill_path).parts
    assert parts == ("/", "skills", "experience-access-table-reconciliation", "SKILL.md")
    assert loaded[skill_path].startswith("---\nname: experience-access-table-reconciliation\n")
    assert "接入表" in loaded[skill_path]
    assert "SITE_SECRET" not in loaded[skill_path]
    assert load_verified_experience(store / "verified") == loaded
    assert promote_candidate(
        store,
        candidate["candidate_id"],
        samples_path,
        reviewed_by="reviewer-1",
    ) == record


def test_promotion_rejects_source_overlap_failed_regression_and_forged_report(tmp_path: Path):
    store = tmp_path / "experience"
    source_task = "a" * 32
    independent_task = "b" * 32
    candidate = import_candidate(store, {
        "method_id": "series_edge_order_check",
        "source_task_ids": [source_task],
        "source_sample_ids": ["orig-01"],
    })

    for overlapping in (_one_sample(source_task, "reg-01"), _one_sample(independent_task, "orig-01")):
        overlap_path = tmp_path / f"overlap-{overlapping['sample_id']}-{overlapping['task_id'][:1]}.json"
        _write_samples(overlap_path, [overlapping])
        with pytest.raises(ValueError, match="overlap candidate source"):
            verify_candidate(store, candidate["candidate_id"], overlap_path)

    failing = _one_sample(independent_task)
    failing["predicted"]["strings"][0]["edges"] = [["P1", "P3"]]
    failing["predicted"]["strings"].append({
        "string_id": "STATION143-PRED-SECRET",
        "member_ids": [],
        "ordered_module_ids": [],
        "edges": [],
    })
    failing["truth"]["strings"].append({
        "id": "STATION143-TRUTH-SECRET",
        "module_ids": ["UNKNOWN-MODULE"],
    })
    failing_path = tmp_path / "failing.json"
    _write_samples(failing_path, [failing])
    report = verify_candidate(store, candidate["candidate_id"], failing_path)
    assert report["passed"] is False

    report_path = store / "reports" / f"{candidate['candidate_id']}.json"
    report_text = report_path.read_text(encoding="utf-8")
    assert "STATION143" not in report_text
    assert "SITE_SECRET" not in report_text
    forged = json.loads(report_text)
    forged["passed"] = True
    report_path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ValueError, match="fresh topology_eval"):
        promote_candidate(
            store,
            candidate["candidate_id"],
            failing_path,
            reviewed_by="reviewer-1",
        )
    assert load_verified_experience(store) == {}


def test_empty_truth_or_prediction_cannot_be_promoted(tmp_path: Path):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    valid_sample = _one_sample("b" * 32)
    invalid_samples = []

    empty_truth = json.loads(json.dumps(valid_sample))
    empty_truth["truth"] = {"modules": [], "strings": []}
    invalid_samples.append((empty_truth, "truth must contain"))

    empty_prediction = json.loads(json.dumps(valid_sample))
    empty_prediction["predicted"]["modules"] = {}
    empty_prediction["predicted"]["strings"] = []
    invalid_samples.append((empty_prediction, "predicted must contain"))

    empty_truth_string = json.loads(json.dumps(valid_sample))
    empty_truth_string["truth"]["strings"][0]["module_ids"] = []
    invalid_samples.append((empty_truth_string, "truth strings must reference"))

    for index, (sample, message) in enumerate(invalid_samples):
        samples_path = tmp_path / f"empty-{index}.json"
        _write_samples(samples_path, [sample])
        with pytest.raises(ValueError, match=message):
            verify_candidate(store, candidate["candidate_id"], samples_path)
        assert not (store / "reports" / f"{candidate['candidate_id']}.json").exists()


def test_cli_runs_candidate_verify_and_promote_end_to_end(tmp_path: Path, capsys):
    store = tmp_path / "experience"
    candidate_path = tmp_path / "candidate.json"
    candidate_path.write_text(json.dumps({
        "method_id": "record_string_count",
        "problem_types": ["count_mismatch"],
        "source_task_ids": ["a" * 32],
    }), encoding="utf-8")
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])

    assert main(["import", "--store", str(store), "--input", str(candidate_path)]) == 0
    imported = json.loads(capsys.readouterr().out)
    candidate_id = imported["candidate_id"]
    assert imported["status"] == "candidate"

    assert main([
        "verify", "--store", str(store), "--candidate-id", candidate_id, "--samples", str(samples_path),
    ]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["passed"] is True
    assert verified["report"] == f"reports/{candidate_id}.json"

    assert main([
        "promote", "--store", str(store), "--candidate-id", candidate_id,
        "--samples", str(samples_path), "--reviewed-by", "reviewer-1",
    ]) == 0
    promoted = json.loads(capsys.readouterr().out)
    assert promoted["status"] == "verified"
    assert promoted["skill_path"] == "/skills/experience-record-string-count/SKILL.md"
    assert set(load_verified_experience(store)) == {promoted["skill_path"]}
    body = load_verified_experience(store)[promoted["skill_path"]]
    assert (
        "record_string_count(count, unit_id, source_ref, basis, difference_basis=None, "
        "independent_review_id=None)"
    ) in body
    assert "非叠加" in body and "difference_basis" in body and "independent_review_id" in body


def test_string_count_guidance_distinguishes_first_value_from_revisions():
    body = METHOD_LIBRARY["record_string_count"]["body"]
    assert "independent_review_id=None" in body
    assert "没有外部或先前预期时的首份自主预期可直接记录" in body
    assert "修订外部 `expected` 或先前记录值时，必须填写 `difference_basis`" in body
    assert "整幅非叠加原图" in body and "数量一致" in body


def test_runtime_guidance_distinguishes_first_value_from_revisions():
    runtime = pytest.importorskip("pv_agent.runtime")

    line = next(line for line in runtime.LEAD_PROMPT.splitlines() if line.startswith("2. "))
    assert "首个自主值" in line and "record_string_count(count, unit_id, source_ref, basis)" in line
    assert "difference_basis" in line and "independent_review_id" in line
    assert "数量一致" in line


def test_collect_cli_reads_real_extraction_workspace_and_deduplicates_unresolved_issues(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    task_id = "a" * 32
    _write_extraction_workspace(workspace, task_id, [
        {"issue_id": "issue-1", "type": "count_mismatch", "status": "unresolved"},
        {"issue_id": "issue-2", "type": "count_mismatch", "status": "unresolved"},
        {"issue_id": "issue-3", "type": "unresolved", "status": "unresolved"},
        {"issue_id": "issue-4", "type": "count_mismatch", "status": "open"},
    ])
    store = tmp_path / "experience"

    assert main(["collect", "--store", str(store), "--task-dir", str(workspace)]) == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["count"] == 2
    stored = {
        item["method_id"]: item
        for path in sorted((store / "candidates").glob("*.json"))
        for item in [json.loads(path.read_text(encoding="utf-8"))]
    }
    assert set(stored) == {"record_string_count", "unresolved_field_closure"}
    assert stored["record_string_count"]["problem_types"] == ["count_mismatch"]
    assert stored["unresolved_field_closure"]["problem_types"] == ["unresolved"]
    assert len(stored["record_string_count"]["source_task_hashes"]) == 1
    assert load_verified_experience(store) == {}

    assert main(["collect", "--store", str(store), "--task-dir", str(workspace)]) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated == collected
    assert len(list((store / "candidates").glob("*.json"))) == 2


def test_cli_collect_verify_promote_load_from_extraction_workspace(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    _write_extraction_workspace(workspace, "a" * 32, [
        {"issue_id": "issue-1", "type": "count_mismatch", "status": "unresolved"},
    ])
    store = tmp_path / "experience"
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])

    assert main([
        "collect", "--store", str(store), "--task-dir", str(workspace),
        "--method-id", "record_string_count",
    ]) == 0
    collected = json.loads(capsys.readouterr().out)
    assert collected["count"] == 1
    candidate_id = collected["candidate_ids"][0]

    assert main([
        "verify", "--store", str(store), "--candidate-id", candidate_id,
        "--samples", str(samples_path),
    ]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["passed"] is True

    assert main([
        "promote", "--store", str(store), "--candidate-id", candidate_id,
        "--samples", str(samples_path), "--reviewed-by", "reviewer-1",
    ]) == 0
    promoted = json.loads(capsys.readouterr().out)
    assert promoted["status"] == "verified"
    loaded = load_verified_experience(store)
    assert set(loaded) == {promoted["skill_path"]}
    assert "independent_review_id=None" in loaded[promoted["skill_path"]]


def test_verify_rejects_duplicate_sample_ids_and_sample_tasks(tmp_path):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    duplicate_sample_id = tmp_path / "duplicate-sample.json"
    _write_samples(duplicate_sample_id, [
        _one_sample("b" * 32, "reg-01"),
        _one_sample("c" * 32, "reg-01"),
    ])
    duplicate_task_id = tmp_path / "duplicate-task.json"
    _write_samples(duplicate_task_id, [
        _one_sample("b" * 32, "reg-01"),
        _one_sample("b" * 32, "reg-02"),
    ])

    for path in (duplicate_sample_id, duplicate_task_id):
        with pytest.raises(ValueError, match="duplicated"):
            verify_candidate(store, candidate["candidate_id"], path)
    assert not (store / "reports" / f"{candidate['candidate_id']}.json").exists()


def test_skill_change_hides_old_record_and_allows_fresh_regression(tmp_path, monkeypatch):
    method_id = "record_string_count"
    skill_path = "/skills/experience-record-string-count/SKILL.md"
    monkeypatch.setitem(METHOD_LIBRARY, method_id, {
        **METHOD_LIBRARY[method_id],
        "body": "旧版通用方法正文。",
    })
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": method_id,
        "source_task_ids": ["a" * 32],
    })
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])
    verify_candidate(store, candidate["candidate_id"], samples_path)
    old = promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1")
    assert load_verified_experience(store) == {skill_path: (
        "---\nname: experience-record-string-count\ndescription: 自主确定并记录预期组串数\n---\n\n"
        "旧版通用方法正文。\n"
    )}

    monkeypatch.setitem(METHOD_LIBRARY, method_id, {
        **METHOD_LIBRARY[method_id],
        "body": "新版通用方法正文。",
    })
    assert load_verified_experience(store) == {}
    verify_candidate(store, candidate["candidate_id"], samples_path)
    new = promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-2")
    assert new["skill_sha256"] != old["skill_sha256"]
    loaded = load_verified_experience(store)
    assert "新版通用方法正文。" in loaded[skill_path]

    other = import_candidate(store, {"method_id": method_id, "source_task_ids": ["d" * 32]})
    verify_candidate(store, other["candidate_id"], samples_path)
    with pytest.raises(ValueError, match="different verified experience"):
        promote_candidate(store, other["candidate_id"], samples_path, reviewed_by="reviewer-3")
    assert load_verified_experience(store) == loaded


def test_promotion_does_not_overwrite_malformed_verified_record(tmp_path):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])
    verify_candidate(store, candidate["candidate_id"], samples_path)
    verified_path = store / "verified" / "record_string_count.json"
    verified_path.parent.mkdir(parents=True)
    malformed = '{"schema_version": 1}\n'
    verified_path.write_text(malformed, encoding="utf-8")

    with pytest.raises(ValueError, match="different verified experience"):
        promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1")
    assert verified_path.read_text(encoding="utf-8") == malformed


def test_loader_ignores_tampered_or_unknown_verified_entries(tmp_path: Path):
    directory = tmp_path / "verified"
    directory.mkdir()
    (directory / "unknown.json").write_text(json.dumps({
        "schema_version": 1,
        "kind": "verified_experience",
        "method_id": "../../escape",
        "candidate_id": "cand_" + "0" * 24,
        "report_sha256": "0" * 64,
        "skill_sha256": "0" * 64,
        "reviewed_by": "reviewer-1",
    }), encoding="utf-8")
    (directory / "broken.json").write_text("not-json", encoding="utf-8")
    assert load_verified_experience(tmp_path) == {}


def test_verify_and_promote_enforce_explicit_statuses_for_annotated_fields(tmp_path: Path):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    independent_task = "b" * 32
    for index, status in enumerate(("unresolved", "unknown")):
        sample = _one_sample(independent_task)
        for row in sample["predicted"]["electrical_topology"]["string_connections"]:
            row.update(inverter_status=status, mppt_status=status, terminal_status=status)
        samples_path = tmp_path / f"status-{index}.json"
        _write_samples(samples_path, [sample])
        report = verify_candidate(store, candidate["candidate_id"], samples_path)
        metrics = report["samples"][0]["metrics"]
        assert report["passed"] is False
        assert metrics["fields"]["inverter_id"]["accuracy"] == 1.0
        assert metrics["full_truth"]["fields"]["inverter_id"]["correct"] == 0
        assert metrics["full_truth"]["fields"]["inverter_id"]["unresolved"] == 2
        with pytest.raises(ValueError, match="independent regression did not pass"):
            promote_candidate(
                store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1",
            )
        assert load_verified_experience(store) == {}

    sample = _one_sample(independent_task)
    connections = sample["predicted"]["electrical_topology"]["string_connections"]
    for key in ("inverter_status", "mppt_status", "terminal_status"):
        connections[0][key] = "confirmed"
        connections[1][key] = "inferred"
    samples_path = tmp_path / "resolved.json"
    _write_samples(samples_path, [sample])
    report = verify_candidate(store, candidate["candidate_id"], samples_path)
    assert report["passed"] is True
    promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1")
    assert set(load_verified_experience(store)) == {
        "/skills/experience-record-string-count/SKILL.md"
    }


def test_historical_and_unannotated_truth_fields_remain_compatible(tmp_path: Path):
    independent_task = "b" * 32
    historical_store = tmp_path / "historical"
    candidate = import_candidate(historical_store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    historical_path = tmp_path / "historical.json"
    _write_samples(historical_path, [_one_sample(independent_task)])
    report = verify_candidate(historical_store, candidate["candidate_id"], historical_path)
    assert report["passed"] is True
    assert report["samples"][0]["metrics"]["full_truth"]["fields"]["inverter_id"]["unresolved"] == 2
    promote_candidate(
        historical_store, candidate["candidate_id"], historical_path, reviewed_by="reviewer-1",
    )
    assert load_verified_experience(historical_store)

    sample = _one_sample(independent_task)
    sample["truth"]["strings"][0].pop("mppt")
    sample["truth"]["strings"][0]["terminal"] = None
    sample["truth"]["strings"][1].pop("mppt")
    sample["truth"]["strings"][1].pop("terminal")
    for row in sample["predicted"]["electrical_topology"]["string_connections"]:
        row.update(inverter_status="confirmed", mppt_status="unresolved", terminal_status="unknown")
    store = tmp_path / "unannotated"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    samples_path = tmp_path / "unannotated.json"
    _write_samples(samples_path, [sample])
    report = verify_candidate(store, candidate["candidate_id"], samples_path)
    assert report["passed"] is True
    metrics = report["samples"][0]["metrics"]
    assert metrics["full_truth"]["fields"]["mppt"]["annotated"] == 0
    assert metrics["full_truth"]["fields"]["terminal"]["annotated"] == 0
    promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1")
    assert load_verified_experience(store)

    partial = _one_sample(independent_task)
    for row in partial["predicted"]["electrical_topology"]["string_connections"]:
        row["inverter_status"] = "confirmed"
    partial_store = tmp_path / "partial"
    partial_candidate = import_candidate(partial_store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    partial_path = tmp_path / "partial.json"
    _write_samples(partial_path, [partial])
    assert verify_candidate(partial_store, partial_candidate["candidate_id"], partial_path)["passed"]


def test_verify_rejects_duplicate_or_missing_component_references(tmp_path: Path):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    independent_task = "b" * 32

    def rejected(name, mutate):
        sample = _one_sample(independent_task)
        mutate(sample)
        samples_path = tmp_path / f"{name}.json"
        _write_samples(samples_path, [sample])
        report = verify_candidate(store, candidate["candidate_id"], samples_path)
        assert report["passed"] is False
        report_text = (store / "reports" / f"{candidate['candidate_id']}.json").read_text(encoding="utf-8")
        assert "SITE_SECRET" not in report_text and "SECRET_REF" not in report_text
        with pytest.raises(ValueError, match="independent regression did not pass"):
            promote_candidate(
                store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1",
            )
        return report

    report = rejected(
        "duplicate-truth-module",
        lambda sample: sample["truth"]["modules"].append({"id": "T1", "center": [99.0, 99.0]}),
    )
    assert len(report["samples"][0]["metrics"]["modules"]["duplicate_truth_ids"]) == 1

    report = rejected(
        "unknown-predicted-member",
        lambda sample: sample["predicted"]["strings"][0]["member_ids"].append("SECRET_REF_P"),
    )
    assert report["samples"][0]["metrics"]["modules"]["unknown_predicted_member_refs"] == 1

    report = rejected(
        "unknown-truth-member",
        lambda sample: sample["truth"]["strings"][0]["module_ids"].append("SECRET_REF_T"),
    )
    assert report["samples"][0]["metrics"]["modules"]["unknown_truth_member_refs"] == 1

    rejected(
        "duplicate-predicted-member",
        lambda sample: sample["predicted"]["strings"][0]["member_ids"].append("P1"),
    )
    rejected(
        "duplicate-truth-member",
        lambda sample: sample["truth"]["strings"][0]["module_ids"].append("T1"),
    )
    rejected(
        "unknown-ordered-member",
        lambda sample: sample["predicted"]["strings"][0]["ordered_module_ids"].append("SECRET_REF_O"),
    )
    rejected(
        "duplicate-edge",
        lambda sample: sample["predicted"]["strings"][0]["edges"].append(["P2", "P1"]),
    )
    rejected(
        "unknown-edge-member",
        lambda sample: sample["predicted"]["strings"][0]["edges"].append(["P1", "SECRET_REF_E"]),
    )

    def overlapping_strings(sample):
        second = sample["predicted"]["strings"][1]
        second["member_ids"] = ["P1", "P3"]
        second["ordered_module_ids"] = ["P1", "P3"]
        second["edges"] = [["P1", "P3"]]
        sample["truth"]["strings"][1]["module_ids"] = ["T1", "T3"]

    rejected("overlapping-string-members", overlapping_strings)
    assert load_verified_experience(store) == {}


def test_rule_and_report_version_changes_require_fresh_review(tmp_path: Path, monkeypatch):
    store = tmp_path / "experience"
    candidate = import_candidate(store, {
        "method_id": "record_string_count",
        "source_task_ids": ["a" * 32],
    })
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])
    report = verify_candidate(store, candidate["candidate_id"], samples_path)
    assert report["rule_version"] == experience._RULE_VERSION
    assert report["thresholds"]["declared_status_field_accuracy"] == 1.0
    verified = promote_candidate(
        store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1",
    )
    assert verified["rule_version"] == experience._RULE_VERSION
    assert load_verified_experience(store)

    report_path = store / "reports" / f"{candidate['candidate_id']}.json"
    stale_report = json.loads(report_path.read_text(encoding="utf-8"))
    stale_report.pop("rule_version")
    report_path.write_text(json.dumps(stale_report), encoding="utf-8")
    with pytest.raises(ValueError, match="fresh topology_eval"):
        promote_candidate(
            store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-2",
        )
    verify_candidate(store, candidate["candidate_id"], samples_path)

    verified_path = store / "verified" / "record_string_count.json"
    legacy_record = json.loads(verified_path.read_text(encoding="utf-8"))
    legacy_record.pop("rule_version")
    verified_path.write_text(json.dumps(legacy_record), encoding="utf-8")
    assert load_verified_experience(store) == {}
    promote_candidate(
        store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-3",
    )
    assert load_verified_experience(store)

    monkeypatch.setattr(experience, "_RULE_VERSION", 2)
    assert load_verified_experience(store) == {}
    with pytest.raises(ValueError, match="fresh topology_eval"):
        promote_candidate(
            store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-4",
        )
    fresh_report = verify_candidate(store, candidate["candidate_id"], samples_path)
    assert fresh_report["rule_version"] == 2
    fresh_record = promote_candidate(
        store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-4",
    )
    assert fresh_record["rule_version"] == 2
    assert load_verified_experience(store)
    for path in store.rglob("*.json"):
        assert "SITE_SECRET" not in path.read_text(encoding="utf-8")


def test_verified_path_is_discoverable_by_deepagents_first_level_scan(tmp_path: Path):
    skills = pytest.importorskip("deepagents.middleware.skills")
    protocol = pytest.importorskip("deepagents.backends.protocol")

    store = tmp_path / "experience"
    candidate = import_candidate(store, {"method_id": "figure_first_evidence", "source_task_ids": ["a" * 32]})
    samples_path = tmp_path / "independent.json"
    _write_samples(samples_path, [_one_sample("b" * 32)])
    verify_candidate(store, candidate["candidate_id"], samples_path)
    promote_candidate(store, candidate["candidate_id"], samples_path, reviewed_by="reviewer-1")
    files = load_verified_experience(store)
    skill_path, body = next(iter(files.items()))

    class Backend:
        def ls(self, path):
            if path == "/skills/":
                directory = PurePosixPath(skill_path).parent.as_posix() + "/"
                return protocol.LsResult(entries=[{"path": directory, "is_dir": True}])
            return protocol.LsResult(entries=[])

        def download_files(self, paths):
            return [
                protocol.FileDownloadResponse(
                    path=path,
                    content=body.encode("utf-8") if path == skill_path else None,
                    error=None if path == skill_path else "file_not_found",
                )
                for path in paths
            ]

    middleware = skills.SkillsMiddleware(backend=Backend(), sources=["/skills/"], system_prompt=None)
    loaded = middleware.before_agent({}, None, {})
    assert [item["name"] for item in loaded["skills_metadata"]] == ["experience-figure-first-evidence"]
    assert loaded["skills_metadata"][0]["path"] == skill_path
