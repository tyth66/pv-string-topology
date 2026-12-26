from dataclasses import replace

from pv_topology.engineering.plan_references import identify_references, mark_styles
from pv_topology.engineering.wiring import Route


def _match(*, split=False, count=2, shift=0, other=3, second=None):
    code = "N1ZC01"
    title = {"text": "光伏总平面布置图"}
    words = [title]
    rows = []
    for n, (x, y) in enumerate([(0, 0), (30, 0), (0, 30), (30, 30)][:other+1], 1):
        start = f"N{n}"
        text = f"ZC01({count})"
        if n == 1 and split:
            words.extend([dict(text=start, bbox_pt=[x, y, x+3, y+4], line=[n, 0]),
                          dict(text=text, bbox_pt=[x+3, y, x+10, y+4], line=[n, 0])])
        else:
            words.append(dict(text=start+text, bbox_pt=[x, y, x+10, y+4], line=[n, 0]))
        a, b = x*2, y*2 + (shift if n == 1 else 0)
        rows.append(Route(start+"ZC01", (0, 0, 40, 20), [(0, 0, 20, 20), (20, 0, 40, 20)], False,
                          [n], label_bbox=(a, b, a+20, b+8), polyline=[(10, 10), (30, 10)]))
    route = Route("N1" if split else code, (0, 0, 20, 10), [(0, 0, 10, 10), (10, 0, 20, 10)],
                  False, [8], label_bbox=tuple(words[1]["bbox_pt"]), polyline=[(5, 5), (15, 5)],
                  evidence={"counted_array": {"count": 2}})
    if second:
        rows[0] = replace(rows[0], panels=[rows[0].panels[0], second])
    return [entry for _, _, entry in identify_references(
        {"A": [route]}, {"A": words, "B": []}, {"B": rows}, set())]


def test_repeated_overview_requires_unique_complete_native_caption_and_geometry():
    assert _match(split=True)[0]["code"] == "N1ZC01"
    assert _match(shift=5)[0]["primary"] == "B"
    assert not _match(shift=12)
    assert not _match(count=3)
    assert not _match(shift=5, other=2)
    assert not _match(second=(20, 22, 40, 42))


def test_grey_reference_lead_needs_anchors_and_one_adjacent_verified_endpoint():
    positions = [(0, 0), (20, 0), (0, 40), (20, 40)]
    rows = [Route(f"N{n}ZC01", (x, y, x+20, y+10), [(x, y, x+10, y+10), (x+10, y, x+20, y+10)],
                  False, [n], label_bbox=(x, y, x+4, y+4), polyline=[(x+5, y+5), (x+21, y+5)])
            for n, (x, y) in enumerate(positions, 1)]
    words = [dict(text=row.code, bbox_pt=row.label_bbox) for row in rows]
    route = replace(rows[0], panels=[*rows[0].panels, rows[1].panels[0]],
                    polyline=[(5, 5), (25, 5)], evidence={"layers": ["组串回路"], "gray": True})

    def matches(candidate=route, captions=words):
        return [entry for _, _, entry in identify_references(
            {"A": [candidate]}, {"A": captions, "B": []}, {"B": rows}, set())]

    assert matches()[0]["shared_lead_with"] == rows[1].code
    assert not matches(captions=words[:-1])
    assert not matches(captions=[*words, words[0]])
    assert not matches(replace(route, panels=[*rows[0].panels, rows[1].panels[1]]))
    assert not matches(replace(route, evidence={"layers": ["组串回路"], "gray": False}))
    assert not matches(replace(route, directed=True))
    rows[0].polyline[-1] = (19, 5)
    assert not matches()


def test_substation_title_alone_cannot_exclude_a_pair_of_rectangles():
    layout = [(20, 35, 20, 37), (18, 37, 22, 37), (18.5, 38, 21.5, 38), (19, 39, 21, 39)]
    paths = [dict(type="s", items=[["l"]], bbox_pt=b, seqno=n) for n, b in enumerate(layout, 1)]

    def matches(strokes, words):
        route = Route("A", (0, 0, 22, 35), [(0, 0, 15, 4), (18, 6, 22, 35)], False, [5],
                      polyline=[(2, 2), (20, 2), (20, 20)])
        mark_styles({"words": words, "paths": strokes}, [route])
        return [entry for _, _, entry in identify_references({"A": [route]}, {"A": words}, {}, set())]

    title = [{"text": "箱变电气一次图"}]
    assert matches(paths, title)[0]["earth_seqnos"] == [1, 2, 3, 4]
    assert not matches(paths[:-1], title)
    assert not matches(paths, [])
    assert not matches(paths, [*title, dict(text="N01ZC01", bbox_pt=(1, 1, 3, 3))])
    assert not matches([*paths[:-1], dict(paths[-1], bbox_pt=(18, 39, 22, 39))], title)
