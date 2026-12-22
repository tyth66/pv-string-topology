from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _dot_module():
    path = ROOT / "verification" / "check-tla-dot.py"
    spec = importlib.util.spec_from_file_location("check_tla_dot", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_committed_tla_dot_files_are_parseable():
    module = _dot_module()
    for model in ("JobLifecycle", "AttemptFence"):
        nodes, edges = module.normalized(ROOT / "docs" / "verification" / f"{model}.dot")
        assert nodes
        assert edges
        assert all(node for node in nodes)


def test_tla_dot_check_ignores_node_ids_and_detects_stale_edges(tmp_path):
    module = _dot_module()
    committed = tmp_path / "committed.dot"
    generated = tmp_path / "generated.dot"
    committed.write_text(
        "strict digraph DiskGraph {\n"
        '10 [label="/\\ status = \\"new\\"",style = filled]\n'
        '10 -> 20 [label="Init",color="black",fontcolor="black"];\n'
        '20 [label="/\\ status = \\"done\\""];\n'
        "}\n",
        encoding="utf-8",
    )
    generated.write_text(
        "strict digraph DiskGraph {\n"
        '999 [label="/\\ status = \\"new\\"",style = filled]\n'
        '999 -> -5 [label="Init",color="black",fontcolor="black"];\n'
        '-5 [label="/\\ status = \\"done\\""];\n'
        "}\n",
        encoding="utf-8",
    )
    assert module.normalized(committed) == module.normalized(generated)
    assert module.main(["check-tla-dot.py", str(committed), str(generated)]) == 0

    generated.write_text(
        generated.read_text(encoding="utf-8").replace('label="Init"', 'label="Other"'),
        encoding="utf-8",
    )
    assert module.main(["check-tla-dot.py", str(committed), str(generated)]) == 1
