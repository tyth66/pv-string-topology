"""Fault-injection evidence CLI regression tests."""

import json

import pytest
pytest.importorskip("pv_service.lab")

from pv_service import lab


@pytest.mark.parametrize("scenario", sorted(lab.SCENARIOS))
def test_lab_scenarios_produce_passing_evidence(tmp_path, scenario):
    report = lab.reproduce(scenario, workspace=tmp_path / scenario)
    assert report["ok"] is True
    assert report["scenario"] == scenario
    assert report["invariants"]
    assert all(item["ok"] for item in report["invariants"])
    assert report["events"]
    assert report["duration_ms"] >= 0


def test_lab_cli_writes_output_and_exit_code(tmp_path, capsys):
    output = tmp_path / "evidence.json"
    code = lab.main([
        "reproduce", "enqueue-ack-lost",
        "--workspace", str(tmp_path / "work"),
        "--output", str(output),
    ])
    captured = capsys.readouterr()
    assert code == 0
    assert json.loads(captured.out)["ok"] is True
    assert json.loads(output.read_text(encoding="utf-8"))["scenario"] == "enqueue-ack-lost"


def test_lab_cli_lists_scenarios_and_rejects_unknown(capsys):
    assert lab.main(["list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert set(listed["scenarios"]) == {
        "backup-remove-denied", "claim-timeout-exhausted",
        "enqueue-ack-lost", "orphan-input-cleanup",
    }
    with pytest.raises(SystemExit):
        lab.main(["reproduce", "missing-scenario"])


def test_lab_suite_writes_evidence_files(tmp_path, capsys):
    assert lab.main(["suite", "--output-dir", str(tmp_path / "evidence")]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is True
    assert set(summary["scenarios"]) == set(lab.SCENARIOS)
    for name in lab.SCENARIOS:
        path = tmp_path / "evidence" / f"{name}.json"
        assert path.is_file()
        assert json.loads(path.read_text(encoding="utf-8"))["ok"] is True
