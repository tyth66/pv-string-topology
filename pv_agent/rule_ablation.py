"""Controlled prompt-rule ablation runner for the booklet agent.

Examples::
    python -m pv_agent.rule_ablation list
    python -m pv_agent.rule_ablation plan book.pdf
    python -m pv_agent.rule_ablation run book.pdf --rule preserve-conflicts --repeat 3
"""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

import argparse
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import cli, runtime


RULES: dict[str, dict[str, str]] = {
    "preserve-conflicts": {
        "source": "runtime.LEAD_PROMPT",
        "text": "文字与图面冲突时保留两者及位置，成员顺序缺证时保留缺口，不补造证据。",
        "claim": "比较有无该句时冲突和缺证缺口的保留情况，以及把缺失证据写成已确认的次数。",
    },
    "unresolved-evidence": {
        "source": "runtime.LEAD_PROMPT",
        "text": "无法唯一确认的关系保留未决并说明依据。",
        "claim": "比较有无该句时无法唯一确认关系的处理（保留未决或强行确认）与返工成本。",
    },
}


def prompt_variant(removed: Sequence[str] = (), base_prompt: str | None = None) -> str:
    """Return the lead prompt with the named rule sentences removed."""
    text = runtime.LEAD_PROMPT if base_prompt is None else base_prompt
    for rule_id in removed:
        if rule_id not in RULES:
            raise ValueError(f"Unknown ablation rule: {rule_id}")
        snippet = RULES[rule_id]["text"]
        count = text.count(snippet)
        if count != 1:
            raise ValueError(f"Ablation rule {rule_id!r} matched {count} times in LEAD_PROMPT")
        text = text.replace(snippet, "")
    return text


def plan(rules: Sequence[str] | None = None, base_prompt: str | None = None) -> dict[str, Any]:
    names = list(rules or RULES)
    baseline = prompt_variant((), base_prompt)
    variants = []
    for name in names:
        variant = prompt_variant([name], base_prompt)
        variants.append({
            "rule": name,
            "claim": RULES[name]["claim"],
            "removed_chars": len(baseline) - len(variant),
            "prompt_chars": len(variant),
            "prompt_bytes": len(variant.encode("utf-8")),
        })
    return {"baseline_chars": len(baseline), "baseline_bytes": len(baseline.encode("utf-8")), "variants": variants}


def _summary(report: Mapping[str, Any]) -> dict[str, Any]:
    return {key: report.get(key) for key in (
        "status", "error", "elapsed_seconds", "vlm_calls", "tool_calls", "bundle_path",
    ) if key in report}


@boundary_adapter
def run_ablation(
    source: Path,
    references: Mapping[str, Path] | None = None,
    *,
    rules: Sequence[str] | None = None,
    repeats: int = 1,
    workspace: Path = Path("runs/rule-ablation"),
    budget_seconds: float = 900,
    expected: int | None = None,
    label_pattern: str | None = None,
    runner: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run baseline and one-rule-removed variants against a fixed booklet task."""
    if repeats < 1:
        raise ValueError("repeats must be positive")
    names = list(rules or RULES)
    for name in names:
        if name not in RULES:
            raise ValueError(f"Unknown ablation rule: {name}")
    execute = runner or cli.run_local
    variants: list[tuple[str, list[str]]] = [("baseline", [])] + [(name, [name]) for name in names]
    original_prompt = runtime.LEAD_PROMPT
    baseline_prompt = original_prompt
    results: list[dict[str, Any]] = []
    try:
        for variant_name, removed in variants:
            runtime.LEAD_PROMPT = prompt_variant(removed, baseline_prompt)
            for index in range(repeats):
                target = Path(workspace) / variant_name / f"run-{index + 1}"
                target.mkdir(parents=True, exist_ok=True)
                kwargs = {
                    "workspace": target,
                    "budget_seconds": budget_seconds,
                    "expected": expected,
                    "label_pattern": label_pattern,
                }
                try:
                    report = execute(source, dict(references or {}), **kwargs)
                except Exception as error:
                    report = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
                results.append({
                    "variant": variant_name,
                    "removed_rules": removed,
                    "run": index + 1,
                    "prompt_chars": len(runtime.LEAD_PROMPT),
                    "metrics": _summary(report),
                    "run_dir": str(target.resolve()),
                })
    finally:
        runtime.LEAD_PROMPT = original_prompt
    return {
        "schema_version": 1,
        "source": str(Path(source).resolve()),
        "repeats": repeats,
        "plan": plan(names, baseline_prompt),
        "results": results,
    }


def _rules_help() -> str:
    return "\n".join(f"  {name}: {RULES[name]['claim']}" for name in sorted(RULES))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list ablation rules")
    plan_parser = sub.add_parser("plan", help="show prompt size changes without running a model")
    plan_parser.add_argument("source", type=Path, nargs="?")
    run_parser = sub.add_parser("run", help="run baseline and ablations on one booklet")
    run_parser.add_argument("source", type=Path)
    run_parser.add_argument("--reference", action="append", default=[], metavar="NAME=PATH")
    run_parser.add_argument("--rule", action="append", choices=sorted(RULES), default=None)
    run_parser.add_argument("--repeat", type=int, default=1)
    run_parser.add_argument("--workspace", type=Path, default=Path("runs/rule-ablation"))
    run_parser.add_argument("--budget-seconds", type=float, default=900)
    run_parser.add_argument("--expected", type=int)
    run_parser.add_argument("--label-pattern")
    run_parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "list":
        payload = {"rules": [{"id": name, **RULES[name]} for name in sorted(RULES)]}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.command == "plan":
        print(json.dumps(plan(args.rule if hasattr(args, "rule") else None), ensure_ascii=False, indent=2))
        return 0
    references = {}
    for value in args.reference:
        name, _, path = value.partition("=")
        if not path or name in references:
            parser.error("Each --reference needs a unique NAME=PATH")
        references[name] = Path(path)
    if not Path(args.source).is_file():
        parser.error(f"Drawing not found: {args.source}")
    report = run_ablation(
        Path(args.source), references, rules=args.rule, repeats=args.repeat,
        workspace=args.workspace, budget_seconds=args.budget_seconds,
        expected=args.expected, label_pattern=args.label_pattern,
    )
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
