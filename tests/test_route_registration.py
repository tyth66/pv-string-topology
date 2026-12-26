import json

import pytest
from shapely import box
from shapely.affinity import translate

from pv_topology.engineering.route_registration import register_serpentine


def test_rigid_serpentine_requires_all_bends_full_pitch_and_one_fit():
    cells = [box(x - 5, y - 10, x + 5, y + 10) for y in (0, 21, 42) for x in (0, 10.2, 20.4, 30.6)]
    path = [(x + 7, y) for x, y in ((10.2, 0), (30.6, 0), (30.6, 21), (0, 21), (0, 42), (30.6, 42))]
    result = register_serpentine(path, cells, 11)
    assert result and result.indices == [1, 2, 3, 7, 6, 5, 4, 8, 9, 10, 11]
    assert result.max_residual < 1e-6
    assert register_serpentine(path[::-1], cells, 11).indices == result.indices[::-1]
    assert register_serpentine(path, cells, 10) is None
    assert register_serpentine(result.points, cells, 11) is None
    assert register_serpentine(path[:4], cells, 7) is None
    assert register_serpentine([*path[:2], (33, 21), *path[3:]], cells, 11) is None
    assert register_serpentine(path, cells + [cells[1]], 11) is None
    assert register_serpentine(path, cells[:5] + cells[6:], 10) is None
    assert register_serpentine(path, [translate(c, yoff=4) for c in cells], 11) is None


@pytest.mark.parametrize("signs", ["absent", "elsewhere", "reversed"])
def test_canonical_walk_requires_polarity_at_both_endpoints(tmp_path, signs):
    import pymupdf
    from test_minimal_pipeline import wiring_pdf, wiring_config
    from pv_topology import tools
    from pv_topology.workflow.engine_facts import export_engine_facts
    from pv_topology.workflow.fact_validation import validate
    from pv_topology.workspace.engine_proofs import load_engine_proofs
    from pv_topology.workspace.fact_sources import task_inventory

    source = tmp_path / "book.pdf"
    wiring_pdf(source)
    with pymupdf.open(source) as doc:
        page = doc[0]
        for x, y, right, bottom, word, *_ in page.get_text("words"):
            if word in ("+", "-"):
                page.add_redact_annot((x, y, right, bottom))
        page.apply_redactions(graphics=0)
        if signs == "elsewhere":
            page.insert_text((50, 15), "+", fontsize=8)
            page.insert_text((75, 15), "-", fontsize=8)
        elif signs == "reversed":
            page.insert_text((19, 47), "-", fontsize=8)
            page.insert_text((86, 47), "+", fontsize=8)
        doc.saveIncr()
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, source.name)["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "array"}})
    tools.extract(store, task, wiring_config())
    facts = export_engine_facts(store, task)["facts"]
    series = next(r for r in facts["relations"] if r["kind"] == "series")
    report = validate(json.dumps(facts), context=task_inventory(store.read_task(task)), task_id=task,
                      engine_proofs=load_engine_proofs(store.root / "facts", facts))
    assert not report.blocking
    assert series["membership"]["status"] == "confirmed"
    if signs == "reversed":
        modules = [o for o in facts["objects"] if o["kind"] == "module"]
        right, left = sorted(modules, key=lambda o: o["polygon"][0][0], reverse=True)
        assert series["order"]["value"] == [right["id"], left["id"]]
        edge, = series["edges"]
        assert edge["from"] == right["id"] and edge["to"] == left["id"]
        return
    assert series["order"]["value"] is None and not series["edges"]
    gap = next(g for g in facts["gaps"] if g["target"] == series["id"] and g["field"] == "order")
    assert sorted(gap["candidates"]) == series["membership"]["value"]
