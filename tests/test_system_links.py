"""Device identity needs a typed symbol and an independent view of the same code."""

from types import SimpleNamespace

from pv_topology.tools.cross_page import check_cross_page


def test_legend_types_only_the_matching_wiring_symbol():
    units = [dict(unit_id=uid, source_ref=dict(source_id="main", page=n))
             for n, uid in enumerate(("overview", "wire"), 1)]
    plan = SimpleNamespace(ledger=dict(units=units, decisions=dict(
        overview=dict(roles=["system"]), wire=dict(roles=["wiring"]))), pending=set())
    mark = dict(code="K01", bbox=[1, 2, 3, 4], fill=[0, 1, 0])
    legend = dict(prefix="K", bbox=[1, 20, 50, 30], fill=mark["fill"])
    label = dict(code="K01-1", text="K01-1", bbox=[7, 8, 9, 10], count=None)
    data = dict(overview=dict(labels=[], group_markers=[mark]),
                wire=dict(labels=[label], group_markers=[mark], inverter_legends=[legend]))
    work = dict(strings=[], connection_observations=[])

    def markers():
        return check_cross_page(plan, data, work, [])["cross_page"]["group_markers"][0]

    assert markers()["legend_bbox"] == legend["bbox"]
    legend["prefix"] = "N"
    assert "legend_bbox" not in markers()
    legend["prefix"] = "K"
    plan.ledger["decisions"]["overview"]["roles"] = ["drawing"]
    assert "legend_bbox" not in markers()


def test_native_system_tracks_are_local_to_their_inverter():
    from pv_topology.tools.system_links import native_devices

    words = [dict(text=text, bbox_pt=[x, y, x + 40, y + 10]) for text, x, y in (
        ("INV01", 10, 0), ("MPPT1", 10, 20), ("MPPT2", 10, 35),
        ("INV02", 120, 0), ("MPPT1", 120, 20), ("MPPT1", 120, 35),
        ("INV03", 10, 80), ("MPPT7", 10, 100), ("MPPT3", 210, 20))]
    assert [(d["code"], [p["code"] for p in d["tracks"]]) for d in native_devices(words)] == [
        ("INV01", ["MPPT1", "MPPT2"]), ("INV02", []), ("INV03", ["MPPT7"])]


def test_system_link_respects_path_label_colour_and_explicit_assignments():
    from pv_topology.tools.system_links import apply_system_links

    units = [dict(unit_id=uid, source_ref=dict(source_id="main", page=n))
             for n, uid in enumerate(("overview", "wire"), 1)]
    plan = SimpleNamespace(ledger=dict(units=units), pending=set())
    marker = dict(group="K01", wiring="wire", reference="overview", boxes=[[1, 1, 2, 2], [4, 4, 6, 6]],
                  legend_bbox=[7, 8, 11, 10], duplicate_labels=["K01-6"])
    strings, links, routes = [], [], []
    for n in range(1, 8):
        sid = f"K01-{n}"
        strings.append(dict(string_uid=sid, string_id=sid, group_id="K01", label_text=sid,
                            source_ref=dict(unit_id="wire", source_id="main"),
                            evidence_status=dict(inverter_id="unresolved"),
                            membership_reverse_status="insufficient" if n == 3 else "supported"))
        links.append(dict(string_uid=sid, string_id=sid, inverter_id=None, inverter_status="unresolved",
                          inverter_basis="inverter_unresolved", mppt=None, terminal=None))
        routes.append(dict(string_id=sid, source_color=[0, 0, int(n != 4)]))
    links[-1].update(inverter_id="K09", inverter_status="confirmed", inverter_basis="explicit")
    work = dict(strings=strings, connection_observations=links, summary=dict(strings_with_inverter=1))
    issues = []
    result = apply_system_links(plan, work, dict(routes=routes), [marker], {f"K01-{i}" for i in (1, 2, 3, 4, 6, 7)}, issues)
    assert [l["inverter_id"] for l in result["connection_observations"]] == ["K01", "K01", None, None, None, None, "K09"]
    assert all(l["mppt"] is None and l["terminal"] is None for l in result["connection_observations"])
    assert result["summary"]["strings_with_inverter"] == 3
    assert result["strings"][0]["evidence_status"]["inverter_id"] == "confirmed"
    assert links[0]["inverter_id"] is None and strings[0]["evidence_status"]["inverter_id"] == "unresolved"
    assert [r["unit_id"] for r in result["system_inverters"][0]["source_refs"]] == ["wire", "overview", "wire"]
    assert issues[0]["type"] == "original_access_conflict"
    assert "inverter_candidate" not in result["connection_observations"][5]
    assert result["connection_observations"][2]["inverter_candidate"] == "K01"


def test_local_numbers_need_unique_note_and_unique_path_on_the_same_sheet():
    from pv_topology.tools.system_links import note_devices, apply_system_links

    units = [dict(unit_id="wire", source_ref=dict(source_id="main", page=2))]
    plan = SimpleNamespace(ledger=dict(units=units, decisions=dict(wire=dict(roles=["wiring"]))), pending=set())
    data = dict(native_devices=[dict(code=c, bbox=[2, 3, 4, 5]) for c in ("INV01", "INV02")],
                connection_notes={"INV01": [dict(code="MPPT1", heading=[1, 1, 2, 2], strings=["S01", "S02"], bbox=[1, 1, 8, 2])],
                                  "INV02": [dict(code="MPPT1", heading=[1, 1, 2, 2], strings=["S01"], bbox=[2, 5, 9, 6])]},
                labels=[dict(code=c, bbox=[3, 4, 5, 6]) for c in ("S01", "S02", "S01")])
    devices = list(note_devices(plan, {"wire": data}, [], []))
    assert len(devices) == 2
    strings, links = [], []
    for k, sid in enumerate(("S01", "S02", "S01")):
        strings.append(dict(string_uid=k, string_id=f"{sid}@{k}", original_code=sid, group_id=None,
                            label_text=sid+"(12)", declared_module_count=12, module_count=12,
                            membership_reverse_status="supported", source_ref=dict(unit_id="wire"), evidence_status={}))
        links.append(dict(string_uid=k, inverter_basis="inverter_unresolved", inverter_id=None, mppt=None,
                          mppt_basis="access_assignment", terminal=None, inverter_status="unresolved"))
    result = apply_system_links(plan, dict(strings=strings, connection_observations=links, summary={}),
                                dict(routes=[]), [], {0, 1, 2}, [], devices)
    assert [(r["inverter_id"], r["mppt"]) for r in result["connection_observations"]] == [
        (None, None), ("INV01", "MPPT1"), (None, None)]
    assert result["connection_observations"][0]["system_candidates"] == [
        ["INV01", "MPPT1"], ["INV02", "MPPT1"]]
    data["connection_notes"]["INV02"][0]["strings"] = ["S02", "S03"]
    assert not list(note_devices(plan, {"wire": data}, [], []))

    data["connection_notes"]["INV02"][0]["strings"] = ["S02"]
    issues = []
    observed = list(note_devices(plan, {"wire": data}, [], issues))
    assert len(observed) == 2
    assert issues[0]["reason"] == "system_label_counts"
    assert issues[0]["extra_on_plan"] == {"S01": 1} and issues[0]["extra_in_notes"] == {"S02": 1}
    assert issues[0]["source_refs"]


def test_no_cross_file_or_duplicate_system_identity():
    from pv_topology.tools.system_links import system_views

    units = [dict(unit_id=uid, source_ref=dict(source_id="A", page=n))
             for n, uid in enumerate(("wire", "sys"), 1)]
    plan = SimpleNamespace(ledger=dict(units=units, decisions=dict(
        wire=dict(roles=["wiring"]), sys=dict(roles=["system"]))), pending=set())
    heading = dict(code="INV01", bbox=[10, 20, 30, 40], tracks=[dict(code="MPPT1", bbox=[10, 55, 30, 60])])
    obs = dict(wire=dict(native_devices=[heading]), sys=dict(native_devices=[heading]))
    assert len(list(system_views(plan, obs))) == 1
    units[1]["source_ref"]["source_id"] = "B"
    assert not list(system_views(plan, obs))
    units[1]["source_ref"]["source_id"] = "A"
    obs["sys"]["native_devices"].append(heading)
    assert not list(system_views(plan, obs))

    obs["sys"]["native_devices"].pop()
    units.append(dict(unit_id="overview", source_ref=dict(source_id="A", page=3)))
    plan.ledger["decisions"]["overview"] = dict(roles=["system"])
    obs["overview"] = dict(native_devices=[dict(heading, tracks=[])])
    view, = system_views(plan, obs)
    assert view["reference"] == "sys"
    obs["overview"]["native_devices"][0] = heading
    assert not list(system_views(plan, obs))


def test_stroke_note_requires_connecting_words_and_a_matching_inverter():
    from pv_topology.extract.pdf.connection_notes import connection_notes

    # A single-stroke 1 goes from the upper left to the lower right.
    def strokes(x, count):
        return dict(type="s", items=[["l", (x, 2), (x + 2, 10)]] * count, bbox_pt=[x, 0, x + 2, 10])

    heading = [1, 3, 2, 3, 3, 3, 14, 1, 6, 13, 3]
    text = [19, 3, 3]
    connect = [5, 9, 8, 1, 8, 1, 2, 1, 2, 2, 1, 7, 5, 7, 5, 8]
    track = [4, 10, 10, 1, 1, 3, 3]
    paths = [strokes(i*2, n) for i, n in enumerate(heading + text + connect + track)]
    paths[-1] = strokes(paths[-1]["bbox_pt"][0] + 1, 3)
    note, = connection_notes(paths, {"INV11"})["INV11"]
    assert note["strings"] == ["S11"] and note["code"] == "MPPT11"
    assert not connection_notes(paths, {"INV12"})
    del paths[len(heading) + len(text)]
    assert not connection_notes(paths, {"INV11"})


def test_system_string_anchor_checks_rendered_indices_and_native_code(monkeypatch):
    from pv_topology.extract.pdf import system_strings

    def read(code="S01", start="S1S2", end="S14S15", native="SO!"):
        chars = [(c, x + i * 5, y) for x, y, text in (
            (30, 60, native), (50, 50, "S1"), (70, 50, "S2"), (95, 50, "S14"), (120, 50, "S15"))
                 for i, c in enumerate(text)]
        results = iter((end, start, code))
        monkeypatch.setattr(system_strings, "_read", lambda page, rect: next(results))
        return system_strings.first_string(None, chars, [200, 10, 290, 45])

    anchor = read()
    assert (anchor["code"], anchor["module_count"]) == ("S01", 15)
    assert anchor["bbox"][0] < 30 and anchor["bbox"][2] == 290
    assert read(end="S14S16") is None
    assert read(end="S13S15") is None
    assert read(native="S02") is None
    assert read(start="S1S3") is None
    assert read(code="SO!") is None
