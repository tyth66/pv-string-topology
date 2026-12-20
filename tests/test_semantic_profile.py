import ezdxf
import pymupdf

from pv_topology.extract.access.dxf_tables import extract_tables
from pv_topology.extract.discovery import pdf_candidates
from pv_topology.extract.semantics import SemanticProfile, is_device_value
from pv_topology.tools.cad_access import observe_grids


def _table_document():
    doc = ezdxf.new()
    layout = doc.modelspace()
    for y in (0, 10, 20):
        layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
    for x in (10, 20):
        layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
    layout.add_text("INV1 PV table", dxfattribs={"layer": "grid", "insert": (15, 25)})
    layout.add_text("Tracker1", dxfattribs={"layer": "grid", "insert": (12, 15)})
    layout.add_text("INV1-01", dxfattribs={"layer": "grid", "insert": (14, 15)})
    layout.add_text("12 modules per string", dxfattribs={"layer": "counts", "insert": (18, 15)})
    return layout


def test_port_names_are_not_promoted_to_inverter_values():
    assert is_device_value("INV1")
    assert not is_device_value("MPPT1")
    assert not is_device_value("PORT2")
    profile = SemanticProfile.from_mapping({"cad_mppt_patterns": [r"(?ix)^tracker\s*([0-9]+)$"]})
    assert not is_device_value("Tracker1", profile)


def test_non_default_cad_vocabulary_is_a_profile_change():
    profile = SemanticProfile.from_mapping({
        "cad_access_header_patterns": [r"(?ix)^([a-z0-9#]+)\s+pv\s+table$"],
        "cad_mppt_patterns": [r"(?ix)^tracker\s*([0-9]+)$"],
        "cad_count_patterns": [r"(?ix)^([0-9]+)\s+modules\s+per\s+string$"],
    })
    default_tables, _ = extract_tables(_table_document(), "grid", {"grid", "counts"}, 0.05)
    tables, issues = extract_tables(_table_document(), "grid", {"grid", "counts"}, 0.05,
                                    semantics=profile)

    assert default_tables == []
    assert issues == []
    table, = tables
    row, = table["rows"]
    assert (table["group_id"], row["string_id"], row["mppt_candidates"][0]["mppt"],
            row["count_candidates"][0]["count"]) == (
        "INV1", "INV1-01", "MPPT1", 12)


def test_custom_cad_vocabulary_reaches_independent_grid_observation(tmp_path):
    from pv_topology.extract.access.region import read_region_access
    from pv_topology.extract.discovery import cad_candidates
    from pv_topology.tools.cad_access import verified_grids

    doc = ezdxf.new()
    layout = doc.modelspace()
    for y in (-10, -20, -30, -40):
        layout.add_line((0, y), (100, y), dxfattribs={"layer": "grid"})
    for x in (0, 10, 38, 60, 80, 100):
        layout.add_line((x, -10), (x, -40), dxfattribs={"layer": "grid"})

    def text(value, x, y):
        layout.add_text(value, dxfattribs={"layer": "grid", "insert": (x, y), "height": 1})

    text("INV1 PV table", 44, -5)
    for x, value in zip((3, 14, 42, 64, 84), ("No", "Circuit", "Tracker", "Capacity", "Quantity")):
        text(value, x, -16)
    text("1", 3, -26)
    text("INV1-01", 14, -26)
    text("Tracker1", 42, -26)
    text("12 modules per string", 84, -26)
    text("2", 3, -36)
    text("INV1-02", 14, -36)
    text("Tracker2", 42, -36)
    text("12 modules per string", 84, -36)

    profile = SemanticProfile.from_mapping({
        "headers": {"string": ["Circuit"], "mppt": ["Tracker"], "count": ["Quantity"]},
        "cad_access_header_patterns": [r"(?ix)^([a-z0-9#]+)\s+pv\s+table$"],
        "cad_mppt_patterns": [r"(?ix)^tracker\s*([0-9]+)$"],
        "cad_count_patterns": [r"(?ix)^([0-9]+)\s+modules\s+per\s+string$"],
        "sequence_headers": ["No"],
    })

    observed = observe_grids(layout, profile)
    grid, = observed.values()
    assert (grid["group"], len(grid["rows"]), grid["slots"]) == ("INV1", 2, 2)
    doc.saveas(tmp_path / "schedule.dxf")
    layout_info = cad_candidates(tmp_path / "schedule.dxf", semantics=profile)["layouts"][0]
    assert not layout_info["string_anchors"]
    region = {"unit_id": "L1", "region_id": "R1", "source_id": "main", "layout": "Model",
              "access": {"access_table_layer": "grid", "access_text_layer": ["grid"]}}
    table = read_region_access(tmp_path / "schedule.dxf", region, semantics=profile)
    assert [(row["inverter_id"], row["mppt"]) for row in table["rows"]] == [("INV1", "MPPT1"), ("INV1", "MPPT2")]
    issues = []
    assert len(verified_grids({"L1": {"cad_grids": observed}}, table["rows"], issues)) == 1
    assert not issues


def test_custom_pdf_vocabulary_reaches_page_discovery(tmp_path):
    path = tmp_path / "custom.pdf"
    document = pymupdf.open()
    page = document.new_page()
    for text, point in (("PV connection schedule", (40, 40)), ("Device", (40, 80)),
                        ("Circuit", (100, 80)), ("Tracker", (160, 80)),
                        ("Quantity", (220, 80)), ("INV1-01", (100, 120))):
        page.insert_text(point, text)
    document.save(path)
    document.close()

    profile = SemanticProfile.from_mapping({
        "access_titles": ["PV connection schedule"],
        "headers": {"inverter": ["Device"], "string": ["Circuit"], "mppt": ["Tracker"],
                    "count": ["Quantity"]},
        "string_patterns": [r"(?i)^INV[0-9]+-[0-9]+$"],
    })
    result = pdf_candidates(path, tmp_path / "out", profile)
    page_record = result["pages"][0]
    assert page_record["access_title_hints"] == ["PV connection schedule"]
    assert page_record["string_label_count"] == 1
    assert "heading_bounds" in page_record
