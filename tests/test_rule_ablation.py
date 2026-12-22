"""Prompt-rule ablation harness: variant construction, reporting, and CLI planning."""

import json
from pathlib import Path

import pytest
pytest.importorskip("pv_agent.runtime")

from pv_agent import rule_ablation, runtime


def test_prompt_variants_remove_exact_rules_and_restore_baseline():
    baseline = runtime.LEAD_PROMPT
    for name, rule in rule_ablation.RULES.items():
        assert baseline.count(rule["text"]) == 1, name
        variant = rule_ablation.prompt_variant([name])
        assert rule["text"] not in variant
        assert len(baseline) - len(variant) == len(rule["text"])
    combined = rule_ablation.prompt_variant(list(rule_ablation.RULES))
    assert all(rule["text"] not in combined for rule in rule_ablation.RULES.values())
    assert runtime.LEAD_PROMPT == baseline
    with pytest.raises(ValueError, match="Unknown ablation rule"):
        rule_ablation.prompt_variant(["missing-rule"])


def test_run_ablation_invokes_runner_and_restores_prompt(tmp_path):
    source = tmp_path / "book.pdf"
    source.write_bytes(b"%PDF-1.7\nfake\n")
    original = runtime.LEAD_PROMPT
    seen = []

    def fake_runner(path, references, *, workspace, budget_seconds, expected, label_pattern):
        seen.append((workspace.name, runtime.LEAD_PROMPT, dict(references)))
        return {"status": "completed", "elapsed_seconds": 1.25, "vlm_calls": 3, "tool_calls": 5}

    report = rule_ablation.run_ablation(
        source, {"ref1": source}, rules=["count-reextract", "bounded-output"],
        repeats=2, workspace=tmp_path / "runs", runner=fake_runner,
    )
    assert len(seen) == 6
    assert runtime.LEAD_PROMPT == original
    assert [entry["variant"] for entry in report["results"][::2]] == [
        "baseline", "count-reextract", "bounded-output"
    ]
    assert all(entry["metrics"]["status"] == "completed" for entry in report["results"])
    assert report["plan"]["baseline_chars"] == len(original)
    baseline_prompts = [prompt for _, prompt, _ in seen[:2]]
    assert all(prompt == original for prompt in baseline_prompts)
    count_prompts = [prompt for _, prompt, _ in seen[2:4]]
    bounded_prompts = [prompt for _, prompt, _ in seen[4:6]]
    assert all(rule_ablation.RULES["count-reextract"]["text"] not in prompt for prompt in count_prompts)
    assert all(rule_ablation.RULES["bounded-output"]["text"] in prompt for prompt in count_prompts)
    assert all(rule_ablation.RULES["bounded-output"]["text"] not in prompt for prompt in bounded_prompts)
    assert all(rule_ablation.RULES["count-reextract"]["text"] in prompt for prompt in bounded_prompts)
    assert seen[0][2] == {"ref1": source}


def test_cli_list_and_plan(capsys):
    assert rule_ablation.main(["list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert {item["id"] for item in listed["rules"]} == set(rule_ablation.RULES)
    assert rule_ablation.main(["plan"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["baseline_chars"] == len(runtime.LEAD_PROMPT)
    assert {item["rule"] for item in planned["variants"]} == set(rule_ablation.RULES)
    assert all(item["removed_chars"] > 0 for item in planned["variants"])


def test_documented_ablation_plan_matches_current_prompt():
    documented = json.loads((Path(__file__).parents[1] / "docs" / "verification" / "rule-ablation-plan.json").read_text(encoding="utf-8"))
    assert documented == rule_ablation.plan()


def test_count_and_delivery_guidance_stays_consistent_across_surfaces():
    from pv_agent.experience import METHOD_LIBRARY

    skill = (Path(__file__).parents[1] / "SKILL.md").read_text(encoding="utf-8")
    booklet = (Path(__file__).parents[1] / "pv_agent" / "skills" / "pv-booklet" / "SKILL.md").read_text(encoding="utf-8")
    body = METHOD_LIBRARY["record_string_count"]["body"]
    surfaces = {"runtime": runtime.LEAD_PROMPT, "skill": skill, "booklet": booklet, "experience": body}
    for token in ("record_string_count", "source_ref", "difference_basis", "independent_review_id"):
        assert all(token in value for value in surfaces.values()), token
    for surface in ("booklet", "experience"):
        assert "整幅非叠加原图" in surfaces[surface]
    for surface in ("runtime", "skill", "experience"):
        assert "数量一致" in surfaces[surface]
    for token in ("confirm_booklet", "request_delivery", "record_string_count", "independent_review"):
        for surface in ("runtime", "skill", "booklet"):
            assert token in surfaces[surface]


def test_documented_real_ablation_artifact_matches_plan_and_has_metrics():
    artifact = json.loads(
        (Path(__file__).parents[1] / "docs" / "verification" / "rule-ablation-real-2026-12-22.json").read_text(encoding="utf-8")
    )
    assert artifact["plan"] == rule_ablation.plan()
    assert [entry["variant"] for entry in artifact["results"]] == [
        "baseline", "count-reextract", "bounded-output"
    ]
    for entry in artifact["results"]:
        assert entry["metrics"]["status"] in {"completed", "completed_with_unresolved", "incomplete"}
        assert entry["tokens"]["input"] > 0
        assert entry["action_counts"]["model_calls"] == entry["metrics"]["vlm_calls"]
