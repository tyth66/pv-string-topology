"""Compare a committed TLC state graph with a freshly generated one, ignoring node ids."""

from __future__ import annotations

import re
import sys
from pathlib import Path

NODE = re.compile(r'^\s*(-?\d+)\s+\[label="(.*)"(?:,style = filled)?\];?$')
EDGE = re.compile(
    r'^\s*(-?\d+)\s*->\s*(-?\d+)\s+\[label="(.*)",color="black",fontcolor="black"\];?$'
)


def normalized(path: Path) -> tuple[list[str], list[tuple[str, str, str]]]:
    labels = {}
    edges = []
    for line in path.read_text(encoding="utf-8").splitlines():
        node = NODE.match(line)
        if node:
            labels[node.group(1)] = node.group(2)
            continue
        edge = EDGE.match(line)
        if edge:
            edges.append((edge.group(1), edge.group(2), edge.group(3)))
    missing = [node_id for edge in edges for node_id in edge[:2] if node_id not in labels]
    if missing:
        raise SystemExit(f"{path}: edge references unknown nodes: {missing[:5]}")
    nodes = sorted(labels.values())
    graph = sorted((label, labels[source], labels[target]) for source, target, label in edges)
    return nodes, graph


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        raise SystemExit("usage: check-tla-dot.py COMMITTED GENERATED")
    committed, generated = Path(argv[1]), Path(argv[2])
    if normalized(committed) != normalized(generated):
        print(f"{committed} is stale; regenerate with TLC -dump dot from the current model", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
