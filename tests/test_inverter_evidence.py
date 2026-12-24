from hashlib import sha256

import pymupdf
import pytest

from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.tools.inverter_evidence import verify_models


@pytest.fixture(params=[0, 90])
def table(request):
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=420)
        page.set_rotation(request.param)
        for offset, code in enumerate(("INV01", "INV02")):
            top = 20 + 100 * offset
            for x, y, text in [(20, top, "Inverter"), (210, top, "Model"), (330, top, "Modules"),
                               (20, top+30, code), (210, top+28, "MAX 50KTL3-"),
                               (210, top+41, "X LV"), (350, top+30, "16")]:
                page.insert_text(pymupdf.Point(x, y) * page.derotation_matrix, text, fontsize=8, rotate=request.param)
        words = page.get_text("words")
        raw = doc.tobytes()
        labels = [w[4] for w in words]
        refs, inverters, rows = [], [], []
        for code in ("INV01", "INV02"):
            index = labels.index(code)
            evidence_uid = "ref-" + code
            box = pymupdf.Rect(words[index][:4]) * page.rotation_matrix
            refs.append(dict(uid=evidence_uid, unit_uid="page", bbox=list(box)))
            inverters.append(dict(uid=code, original_code=code, evidence_uids=[evidence_uid]))
            rows.append(dict(unit_uid="page", code_word=index, model_words=list(range(index+1, index+5))))
    snapshot = StationSnapshot(
        topology=dict(inverters=inverters),
        evidence=dict(sources=[dict(uid="source", sha256=sha256(raw).hexdigest())],
                      units=[dict(uid="page", source_uid="source", kind="pdf_page", page=1)], evidence=refs),
        issues={}, report={},
    )
    return snapshot, {"renamed.bin": raw}, rows


def test_models_bind_complete_multiline_cells_in_display_coordinates(table):
    models = verify_models(*table)
    assert models["INV01"] == dict(table[2][0], model="MAX 50KTL3- X LV", evidence_uid="ref-INV01")
    assert models["INV02"]["evidence_uid"] == "ref-INV02"
    assert verify_models(table[0], {}, []) == {}


def test_models_reject_incomplete_or_foreign_words(table):
    snapshot, files, (first, second) = table
    words = first["model_words"]
    for row in [None, {}, dict(first, device_id="fake"), dict(first, unit_uid="unknown"),
                dict(first, code_word=-1), dict(first, code_word=True), dict(first, model_words=[]),
                dict(first, model_words=words[:-1]), dict(first, model_words=words[::-1]),
                dict(first, model_words=words+[words[-1]+1]), dict(first, model_words=second["model_words"])]:
        with pytest.raises(ValueError):
            verify_models(snapshot, files, [row])


def test_models_reject_duplicate_rows_codes_changed_inputs_and_wrong_bbox(table):
    snapshot, files, rows = table
    with pytest.raises(ValueError, match="Duplicate"):
        verify_models(snapshot, files, rows + rows)
    with pytest.raises(ValueError, match="digest"):
        verify_models(snapshot, {"wrong.pdf": b"changed"}, rows)
    snapshot.evidence["evidence"][0]["bbox"][0] += 10
    with pytest.raises(ValueError, match="bbox"):
        verify_models(*table)
    snapshot.topology["inverters"].append(snapshot.topology["inverters"][0])
    with pytest.raises(ValueError, match="identify"):
        verify_models(*table)


def test_model_index_proposes_only_anchored_code_cells(table):
    from pv_topology.tools.inverter_evidence import model_candidates

    snapshot, files, rows = table
    for inv in snapshot.topology["inverters"]:
        inv["access_diagram"] = dict(status="present", evidence_uids=inv["evidence_uids"])
    assert [r["locator"] for r in model_candidates(snapshot, files)] == rows
    snapshot.evidence["evidence"][0]["bbox"][0] += 10
    assert [r["locator"] for r in model_candidates(snapshot, files)] == rows[1:]
