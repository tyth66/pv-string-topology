"""Adopted program for the two-page trial. No access to a candidate or answer key."""
import json
from pathlib import Path

import pymupdf

from pv_topology.engineering import access, facts, wiring, workspace


def compute(unit, page):
    values = {}
    shapes = [p["rect"] for p in page.get_drawings() if p["items"][0][0] == "re"]
    names = {tuple(rect): f"m{i:02d}" for i, rect in enumerate(shapes, 1)}
    for route in wiring.observe(page):
        assert route.directed
        key = "/relations/Ser" + route.code.split("-")[-1]
        order = [names[rect] for rect in route.panels]
        identity = dict(unit_id=unit, code=route.code, seqnos=route.seqnos,
                        outlines={names[rect]: list(rect) for rect in route.panels})
        values[key + "/membership"] = dict(value=order, identity=identity)
        values[key + "/order"] = order
        values[key + "/edges"] = [list(pair) for pair in zip(order, order[1:])]
    return values


if __name__ == "__main__":
    unit = workspace.page("U1")
    assert not Path("facts.json").exists() and not Path("/inputs/truth.json").exists()
    assert not Path("/inputs/observations.json").exists()
    assert unit.primitives() and callable(facts.diff)
    with pymupdf.open(unit.path) as pdf:
        assert access.observe(pdf[1])
        Path("computed.json").write_text(json.dumps(compute("U1", pdf[0])))
