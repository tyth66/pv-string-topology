from pv_topology.contracts.devices import build_devices
from pv_topology.contracts.drawing import Drawing
from pv_topology.topology.checks import _connection_electrical_issues


def test_conflict_issues_expose_candidates_without_confirming_the_string():
    ref = dict(unit_id="P11", page=11, bbox=[10, 10, 20, 20])
    zone = dict(source_ref=ref, string_count=4, module_count=64, inverters=["INV16"],
                conflicting_codes=["S07", "S08"], conflict_mppts=["MPPT5", "MPPT6", "MPPT7", "MPPT8"],
                review_refs=[ref])
    row = dict(string_id="S07@P11-wire60836", route_id="route", region_id="P11-R1", source_ref=ref,
               inverter_id=None, inverter_status="unresolved", inverter_basis="inverter_unresolved",
               mppt=None, mppt_status="unresolved", mppt_basis="access_assignment",
               terminal=None, terminal_status="unresolved", terminal_basis="access_assignment", partition=zone)

    issues = {issue["type"]: issue for issue in _connection_electrical_issues(row)}

    assert row["inverter_id"] is row["mppt"] is None
    assert "system_candidates" not in row
    assert issues["missing_inverter"]["candidate_inverter_ids"] == ["INV16"]
    assert issues["missing_mppt"]["candidate_mppts"] == ["MPPT5", "MPPT6", "MPPT7", "MPPT8"]
    assert "INV16/MPPT8" in issues["missing_mppt"]["description"]


def test_swappable_inverter_issues_keep_paired_candidates():
    ref = dict(unit_id="P5", page=5, bbox=[10, 10, 20, 20])
    zone = dict(source_ref=ref, string_count=4, module_count=60, inverters=["INV01", "INV02"],
                inverter_choices=dict(orders=[["INV01", "INV02"], ["INV02", "INV01"]], zones=[]),
                review_refs=[ref])
    row = dict(string_id="S02@P5-wire35860", route_id="route", region_id="P5-R1", source_ref=ref,
               inverter_id=None, inverter_status="unresolved", inverter_basis="inverter_unresolved",
               mppt=None, mppt_status="unresolved", mppt_basis="access_assignment",
               terminal=None, terminal_status="unresolved", terminal_basis="access_assignment", partition=zone,
               system_candidates=[["INV01", "MPPT2"], ["INV02", "MPPT2"]])

    issues = {issue["type"]: issue for issue in _connection_electrical_issues(row)}

    assert issues["missing_inverter"]["reason"] == "interchangeable_inverters"
    assert issues["missing_inverter"]["candidate_inverter_ids"] == ["INV01", "INV02"]
    assert issues["missing_mppt"]["candidate_mppts"] == ["MPPT2"]
    assert issues["missing_inverter"]["inverter_choices"] == zone["inverter_choices"]


def test_partition_local_mppt_candidates_do_not_cross_inverters():
    ref = dict(unit_id="P11", page=11, bbox=[10, 10, 20, 20])
    manifest = dict(source={})
    scope = dict(units=[dict(unit_id="P11", source_ref=ref, signals=dict(bounds=[0, 0, 100, 100]))], decisions={})
    drawing = Drawing("job", None, scope, manifest)
    evidence = drawing.observe(ref, "候选分区")
    tracks = [dict(code=f"MPPT{i}", source_ref=ref) for i in range(1, 10)]
    system = [dict(inverter_id=inv, source_refs=[ref], tracks=tracks,
                   capacity=dict(module_count=64, source_ref=ref)) for inv in ("INV15", "INV16")]
    zone = dict(source_ref=ref, string_count=4, module_count=64, inverters=["INV16"],
                conflicting_codes=["S07", "S08"], conflict_mppts=["MPPT5", "MPPT6", "MPPT7", "MPPT8"])
    row = dict(string_uid="u1", string_id="S07@P11-wire60836", route_id="route", region_id="P11-R1",
               source_ref=ref, inverter_id=None, inverter_status="unresolved", inverter_basis="inverter_unresolved",
               mppt=None, mppt_status="unresolved", mppt_basis="access_assignment", terminal=None,
               terminal_status="unresolved", terminal_basis="access_assignment", partition=zone)
    reviews = {
        (row["string_id"], "inverter"): dict(refs=[evidence], resolution="候选 INV16", candidate_inverter_ids=["INV16"]),
        (row["string_id"], "mppt"): dict(refs=[evidence], resolution="候选 MPPT5-8",
                                          candidate_mppts=["MPPT5", "MPPT6", "MPPT7", "MPPT8"]),
    }
    work = dict(system_inverters=system, connection_observations=[row])
    strings = {row["string_id"]: dict(uid="s1", evidence_uids=["ev1"])}

    devices, relations = build_devices(work, manifest, strings, drawing, lambda *args: None, reviews)
    link, = relations["string_connections"]
    inverter_uid = next(d["uid"] for d in devices["inverters"] if d["code"] == "INV16")
    parent = {r["source_uid"]: r["target"]["target_uid"] for r in relations["mppt_inverters"]}

    assert link["inverter"]["status"] == link["mppt"]["status"] == "unresolved"
    assert link["inverter"]["candidates"] == [inverter_uid]
    assert len(link["mppt"]["candidates"]) == 4
    assert all(parent[uid] == inverter_uid for uid in link["mppt"]["candidates"])
