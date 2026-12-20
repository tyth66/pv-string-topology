from copy import deepcopy

import numpy as np
import pytest

from pv_topology.tools.original_text import pdf_text
from pv_topology.tools.reference_views import registered_captions, repeated_wiring


@pytest.mark.parametrize("prefix, line, expected", [
    ([10, 5, 30, 15], 1, "N321ZC04"),
    ([10, 5, 30, 15], 2, "ZC04"),
    ([-40, 5, -20, 15], 1, "ZC04"),
])
def test_counted_caption_without_legend_requires_close_words_on_same_line(prefix, line, expected):
    words = [dict(text="N321", bbox_pt=prefix, line=[1, line]),
             dict(text="ZC04(23)", bbox_pt=[33, 5, 73, 15], line=[1, 1])]
    label, = pdf_text({"words": words})["labels"]
    assert label["code"] == expected and label["count"] == 23
    assert "inverter" not in label


def views(labelled=True):
    units = [dict(kind="page", unit_id=uid, source_ref=dict(source_id="main")) for uid in ("A", "B")]
    decisions = {"A": dict(decision="extract"), "B": dict(decision="reference", origin="automatic")}
    observation = {"A": dict(paths=[], labels=[]), "B": dict(paths=[], labels=[])}
    strings, matches = [], []
    transform = np.array([[0, -2], [2, 0]]) if labelled else np.eye(2) * 2

    def project(bounds):
        corners = np.asarray(bounds).reshape(2, 2) @ transform + [100, 300]
        return np.sort(corners, axis=0).flatten().tolist()

    for i, (x, y) in enumerate(((0, 0), (50, 0), (0, 40), (50, 40))):
        cells = [[x + j * 10, y, x + j * 10 + 10, y + 20] for j in range(3)]
        axis = [[x + 5, y + 10], [x + 25, y + 10]]
        observation["A"]["paths"].append(dict(axis=axis, outlines=cells))
        observation["B"]["paths"].append(dict(axis=(np.array(axis[::-1]) @ transform + [100, 300]).tolist(),
                                                outlines=[project(c) for c in cells[::-1]]))
        code = f"AB-{i}"
        label = dict(code=code, count=3, bbox=[x, y + 4, x + 20, y + 10])
        observation["A"]["labels"].append(label)
        if labelled:
            observation["B"]["labels"].append(dict(label, bbox=project(label["bbox"])))
        ids = [f"{code}-{j}" for j in range(3)]
        matches.append((ids.copy(), None))
        strings.append(dict(string_id=code, string_uid=code, member_ids=ids.copy()))
    return dict(units=units, decisions=decisions), observation, {"A": True}, strings, lambda uid: matches


@pytest.mark.parametrize("case", ["rotated", "no_labels", "wrong_code", "count", "changed_turn", "shifted_cell",
                                   "partial", "uncertain", "other_source", "manual", "two_primaries", "retraced"])
def test_registered_background_requires_a_unique_complete_passage(case):
    ledger, obs, members, strings, matches = views(case != "no_labels")
    view = obs["B"]
    if case == "wrong_code":
        view["labels"][0]["code"] = "AB-X"
    elif case == "count":
        view["labels"][0]["count"] = 4
    elif case == "changed_turn":
        view["paths"][0]["axis"].insert(1, [130, 270])
    elif case == "shifted_cell":
        view["paths"][0]["outlines"][0][0] += 3
    elif case == "partial":
        view["paths"][0]["outlines"].pop()
    elif case == "uncertain":
        matches("A")[0][0][0] = None
    elif case == "other_source":
        ledger["units"][1]["source_ref"]["source_id"] = "other"
    elif case == "manual":
        ledger["decisions"]["B"]["origin"] = "agent"
    elif case == "two_primaries":
        ledger["units"].append(dict(ledger["units"][0], unit_id="C"))
        ledger["decisions"]["C"] = ledger["decisions"]["A"]
        obs["C"] = deepcopy(obs["A"])
        members["C"] = True
    elif case == "retraced":
        view["paths"].append(view["paths"][0])
    result = repeated_wiring(ledger, obs, members, strings, matches)
    if case in ("other_source", "manual", "two_primaries"):
        assert not result
    else:
        match, = result["B"]
        start = 0 if case in ("rotated", "no_labels") else 1
        assert match["path_pairs"] == [[i, i] for i in range(start, 4)]
        checked, disputed = registered_captions(result, obs, matches, strings)
        if case in ("wrong_code", "count"):
            assert disputed["B", 0]["string_id"] == "AB-0"
            assert "AB-0" not in checked


@pytest.mark.parametrize("case", ["both", "rival", "same_wrong_count", "far", "single_view"])
def test_registered_caption_needs_count_and_local_support_on_both_pages(case):
    ledger, obs, members, strings, matches = views(case != "single_view")
    if case == "rival":
        obs["B"]["paths"].append(dict(obs["B"]["paths"][0], axis=[[122, 250], [122, 290]]))
    if case == "same_wrong_count":
        for page in obs.values():
            page["labels"][0]["count"] = 4
    if case == "far":
        obs["A"]["labels"][0]["bbox"] = [0, 30, 20, 35]
        obs["B"]["labels"][0]["bbox"] = [160, 260, 170, 300]
    result = repeated_wiring(ledger, obs, members, strings, matches)
    checked, _ = registered_captions(result, obs, matches, strings)
    assert ("AB-0" in checked) is (case == "both")
