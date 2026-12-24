import pytest

from pv_topology.evaluation.association import evaluate_association


def _fixture():
    rows = {
        "draw-a": ("X-1", "confirmed", "dev-a"),
        "draw-b": ("X-9", "confirmed", "dev-b"),
        "draw-c": ("X-3", "candidate", "dev-c"),
        "draw-d1": ("DUP-1", "confirmed", "dev-d"),
        "draw-d2": ("DUP-1", "confirmed", "dev-e"),
    }
    strings = {}
    for drawing_uid, (code, status, device_id) in rows.items():
        strings[drawing_uid] = {
            "original_code": code, "status": status, "drawing_string_uid": drawing_uid, "module_uids": [], "device_string_id": device_id if status == "confirmed" else None,
        }
    mapping = {"strings": strings, "summary": {
        "drawing_strings": 5, "active_strings": 5, "confirmed_strings": 4, "attached_modules": 0,
        "unresolved_device_inverters": [], "unmatched_device_strings": [], "candidate_device_strings": ["dev-c"],
    }}

    def device_string(string_id, active, association):
        return {"id": string_id, "isMain": active, "association": association}

    def confirmed(uid):
        return device_string(strings[uid]["device_string_id"], True, dict(strings[uid]))

    projected = [
        confirmed("draw-a"),
        confirmed("draw-b"),
        device_string("dev-c", True, {"status": "candidate", "candidates": [], "module_uids": None}),
        confirmed("draw-d1"),
        confirmed("draw-d2"),
        device_string("dev-idle", False, {"status": "idle", "candidates": [], "module_uids": None}),
    ]
    projection = {"inverters": [{"mppts": [{"strings": projected}]}]}
    return mapping, projection


def test_partial_truth_separates_wrong_confirmed_missing_and_ambiguous():
    mapping, projection = _fixture()
    truth = {
        "dev-a": {"original_code": "X-1"},
        "dev-b": {"original_code": "X-2"},
        "dev-c": {"original_code": "X-3"},
        "dev-d": {"original_code": "DUP-1"},
        "dev-e": {"original_code": "DUP-1", "drawing_string_uid": "draw-d2"},
        "dev-absent": {"original_code": "Z-1"},
    }
    assert evaluate_association(mapping, projection, truth)["metrics"] == {
        "labeled_strings": 6,
        "correct": 2,
        "wrong_confirmed": ["dev-b"],
        "missing": ["dev-absent", "dev-c"],
        "ambiguous": ["dev-d"],
    }


@pytest.mark.parametrize("fault, message", [
    ("idle", "Idle device string"),
    ("duplicate", "Duplicate module attachment"),
    ("unconfirmed", "Unconfirmed device string"),
])
def test_idle_duplicate_and_unconfirmed_attachments_are_rejected(fault, message):
    mapping, projection = _fixture()
    strings = projection["inverters"][0]["mppts"][0]["strings"]
    if fault == "idle":
        strings[-1]["association"]["module_uids"] = ["m-idle"]
    elif fault == "duplicate":
        strings[0]["association"]["module_uids"] = ["m-shared"]
        strings[1]["association"]["module_uids"] = ["m-shared"]
    else:
        strings[2]["association"]["module_uids"] = ["m-candidate"]
    with pytest.raises(ValueError, match=message):
        evaluate_association(mapping, projection)


def test_missing_truth_is_none_and_malformed_truth_is_rejected():
    mapping, projection = _fixture()
    assert evaluate_association(mapping, projection, {})["metrics"] is None
    with pytest.raises(ValueError, match="original_code"):
        evaluate_association(mapping, projection, {"dev-a": {}})
