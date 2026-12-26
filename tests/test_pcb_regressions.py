"""Regression tests for board-writer bugs. Expected geometry was checked
against pcbnew 10.0."""

import re
from pathlib import Path

import pytest
from kiutils.board import Board as KiBoard
from kiutils.footprint import DrillDefinition, Footprint, Pad
from kiutils.items.brditems import Segment, Via
from kiutils.items.common import Position
from kiutils.items.fpitems import FpPoly, FpRect
from kiutils.items.gritems import GrPoly

from kicad_yaml import build
from kicad_yaml.pcb import _bake_footprint_rotation, flip_footprint_to_back

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_SHARE = FIXTURES / "fake_kicad_share"
REAL_BOARD = FIXTURES / "real_daughterboard"


def _write_design(path: Path, *components: str) -> Path:
    path.write_text(
        "project: {name: t}\n"
        "board: {size: [100, 100]}\n"
        "global_nets: [GND]\n"
        "templates:\n"
        "  r: {symbol: 'Fake:FakeR', footprint: 'Fake:FakeSMD'}\n"
        "sheets:\n  main:\n    components:\n"
        + "".join(f"      - {c}\n" for c in components)
    )
    return path


def _resistor(ref: str, x: float, net1: str, net2: str, extra: str = "") -> str:
    return (
        f"{{ref: {ref}, template: r, pcb: {{position: [{x}, 20]{extra}}}, "
        f"pin_nets: {{'1': {net1}, '2': {net2}}}}}"
    )


def _build(yaml_path: Path) -> KiBoard:
    result = build(yaml_path, kicad_share=FAKE_SHARE)
    assert result.success, result.errors
    return KiBoard.from_file(str(yaml_path.parent / "t.kicad_pcb"))


@pytest.mark.parametrize("layer,expected", [("front", 330.0), ("back", 30.0)])
def test_pads_turn_the_same_way_as_their_positions(tmp_path, layer, expected):
    yaml_path = _write_design(
        tmp_path / "design.yaml",
        _resistor("R1", 20, "A", "B", f", layer: {layer}, rotation: 30"),
    )
    pads = _build(yaml_path).footprints[0].pads
    assert [p.position.angle for p in pads] == [expected, expected]


def test_rotated_rect_becomes_a_polygon_off_the_right_angles():
    fp = Footprint()
    fp.graphicItems = [
        FpRect(start=Position(-1, -1), end=Position(1, 1), layer="F.CrtYd"),
    ]
    _bake_footprint_rotation(fp, 45.0)
    (poly,) = fp.graphicItems
    assert isinstance(poly, FpPoly)
    assert poly.layer == "F.CrtYd"
    assert max(p.X for p in poly.coordinates) == pytest.approx(2 ** 0.5)


def test_drill_with_only_an_offset_round_trips():
    drill = DrillDefinition.from_sexpr(["drill", ["offset", 1.27, 0]])
    assert drill.to_sexpr() == "(drill (offset 1.27 0))"
    drill = DrillDefinition.from_sexpr(["drill", 0.5, ["offset", 1, 0]])
    assert drill.to_sexpr() == "(drill 0.5 (offset 1 0))"


def test_flip_mirrors_pad_shape_details():
    pad = Pad(number="1", type="smd", shape="custom", position=Position(1, 0),
              layers=["F.Cu"], chamfer=["top_left"],
              drill=DrillDefinition(diameter=0.5, offset=Position(0.2, 0.1)))
    pad.customPadPrimitives = [
        GrPoly(coordinates=[Position(0, 0), Position(2, 0), Position(2, 1)]),
    ]
    fp = Footprint(layer="F.Cu")
    fp.pads = [pad]
    flip_footprint_to_back(fp)
    assert pad.chamfer == ["top_right"]
    assert (pad.drill.offset.X, pad.drill.offset.Y) == (-0.2, 0.1)
    assert [p.X for p in pad.customPadPrimitives[0].coordinates] == [0, -2, -2]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_back_side_keepout_stays_with_its_footprint(tmp_path, rotation):
    """The ESP32 antenna keepout sits at the opposite end to the pads."""
    yaml_path = tmp_path / "design.yaml"
    yaml_path.write_text(
        "project: {name: t}\nboard: {size: [100, 100]}\nglobal_nets: [GND]\n"
        "templates:\n  esp: {symbol: 'Fake:FakeR', footprint: 'RF_Module:ESP32-S3-WROOM-2'}\n"
        "sheets:\n  main:\n    components:\n"
        "      - {ref: U1, template: esp, pin_nets: {'1': GND}, "
        f"pcb: {{position: [50, 50], layer: back, rotation: {rotation}}}}}\n"
    )
    share = tmp_path / "share"
    share.mkdir()
    (share / "symbols").symlink_to(FAKE_SHARE / "symbols")
    (share / "footprints").symlink_to(REAL_BOARD / "kicad_share" / "footprints")
    result = build(yaml_path, kicad_share=share)
    assert result.success, result.errors
    board = KiBoard.from_file(str(tmp_path / "t.kicad_pcb"))

    pads = [p.position for p in board.footprints[0].pads]
    zone = board.zones[0].polygons[0].coordinates
    pad_x = sum(p.X for p in pads) / len(pads)
    pad_y = sum(p.Y for p in pads) / len(pads)
    zone_x = sum(p.X for p in zone) / len(zone) - 50
    zone_y = sum(p.Y for p in zone) / len(zone) - 50
    assert pad_x * zone_x + pad_y * zone_y < -50


FOOTPRINT_WITH_KEEPOUT_AND_GROUP = """\
(footprint "Odd" (version 20240108) (generator pcbnew) (layer "F.Cu")
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))
  (zone (net 0) (net_name "") (layers "*.Cu") (name "") (hatch edge 0.5)
    (connect_pads (clearance 0)) (min_thickness 0.25)
    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed)
      (copperpour not_allowed) (footprints allowed))
    (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))
    (polygon (pts (xy 2 2) (xy 3 2) (xy 3 3))))
  (group "" (uuid "0126d08a-0c20-41f4-9d36-9bd90540bae9")
    (members "3fbdb17e-5f91-412d-a8b2-7d298696b48a"))
)
"""


@pytest.mark.parametrize("layers,expected", [
    (2, ["F.Cu", "B.Cu"]),
    (4, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]),
])
def test_all_copper_keepouts_and_groups_load_in_kicad(tmp_path, layers, expected):
    """KiCad won't open a board whose zone is on "*.Cu", or with a group
    that has no id."""
    lib = tmp_path / "lib" / "Odd.pretty"
    lib.mkdir(parents=True)
    (lib / "Odd.kicad_mod").write_text(FOOTPRINT_WITH_KEEPOUT_AND_GROUP)
    yaml_path = _write_design(
        tmp_path / "design.yaml",
        "{ref: H1, symbol: 'Fake:FakeR', footprint: 'Odd:Odd', "
        "pcb: {position: [20, 20]}, pin_nets: {'1': GND}}",
    )
    text = yaml_path.read_text().replace(
        "size: [100, 100]", f"size: [100, 100], layers: {layers}")
    yaml_path.write_text("library_paths: [lib]\n" + text)
    board = _build(yaml_path)
    assert board.zones[0].layers == expected
    assert not board.footprints[0].groups


def test_preserved_track_keeps_its_net_when_nets_are_renumbered(tmp_path):
    yaml_path = _write_design(
        tmp_path / "design.yaml", _resistor("R1", 20, "A", "B"))
    board = _build(yaml_path)
    net_a = next(n.number for n in board.nets if n.name == "/A")
    board.traceItems.append(Segment(
        start=Position(20, 20), end=Position(25, 20), width=0.2,
        layer="F.Cu", net=net_a, tstamp="11111111-1111-4111-8111-111111111111",
    ))
    board.to_file(str(tmp_path / "t.kicad_pcb"))

    _write_design(yaml_path, _resistor("R0", 10, "X", "Y"),
                  _resistor("R1", 20, "A", "B"))
    rebuilt = _build(yaml_path)

    names = {n.number: n.name for n in rebuilt.nets}
    assert [names[t.net] for t in rebuilt.traceItems] == ["/A"]


def test_build_refuses_to_overwrite_a_board_it_cannot_read(tmp_path):
    yaml_path = _write_design(
        tmp_path / "design.yaml", _resistor("R1", 20, "A", "B"))
    pcb_path = tmp_path / "t.kicad_pcb"
    pcb_path.write_text("(kicad_pcb (version 20260206) (segment")

    result = build(yaml_path, kicad_share=FAKE_SHARE)

    assert not result.success
    assert result.errors[0].code == "PCB-UNREADABLE"
    assert pcb_path.read_text() == "(kicad_pcb (version 20260206) (segment"


@pytest.mark.parametrize("item", [
    '(fp_poly (pts (arc (start 0 0) (mid 1 1) (end 2 0)) (xy 0 0))'
    ' (stroke (width 0.1) (type solid)) (fill none) (layer "F.SilkS"))',
    '(dimension (type aligned) (layer "F.Fab"))',
    '(zone (net 0) (net_name "") (layers "F.Cu") (hatch edge 0.5)'
    ' (polygon (pts (arc (start 0 0) (mid 1 1) (end 2 0)) (xy 0 0))))',
    '(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (primitives'
    ' (gr_poly (pts (arc (start 0 0) (mid 1 1) (end 2 0)) (xy 0 0))'
    ' (width 0) (fill yes))))',
])
def test_unsupported_footprint_items_are_a_structured_error(tmp_path, item):
    lib = tmp_path / "lib" / "Odd.pretty"
    lib.mkdir(parents=True)
    (lib / "Odd.kicad_mod").write_text(
        '(footprint "Odd" (version 20240108) (generator pcbnew) (layer "F.Cu")\n'
        f"  {item}\n)\n")
    yaml_path = _write_design(
        tmp_path / "design.yaml",
        "{ref: H1, symbol: 'Fake:FakeR', footprint: 'Odd:Odd', "
        "pcb: {position: [20, 20]}, pin_nets: {'1': GND}}",
    )
    yaml_path.write_text("library_paths: [lib]\n" + yaml_path.read_text())

    result = build(yaml_path, kicad_share=FAKE_SHARE)

    assert not result.success
    assert "Odd:Odd" in result.errors[0].message


BOARD_VIA = """\
project: {{name: t}}
board: {{size: [50, 50], vias: [{{net: {net}, position: [{x}, 10]}}]}}
global_nets: [GND]
sheets: {{main: {{components: []}}}}
"""


def _via_xs(board: KiBoard) -> list:
    return sorted(t.position.X for t in board.traceItems)


def test_moved_board_via_leaves_no_copy_behind(tmp_path):
    yaml_path = tmp_path / "design.yaml"
    yaml_path.write_text(BOARD_VIA.format(net="GND", x=10))
    board = _build(yaml_path)
    board.traceItems.append(Via(
        position=Position(30, 10), size=0.6, drill=0.3, net=1,
        layers=["F.Cu", "B.Cu"], tstamp="11111111-1111-4111-8111-111111111111"))
    pcb_path = tmp_path / "t.kicad_pcb"
    board.to_file(str(pcb_path))
    # KiCad saves the same id under its newer name.
    pcb_path.write_text(re.sub(r"\(tstamp ([0-9a-f-]+)\)", r'(uuid "\1")',
                               pcb_path.read_text()))

    yaml_path.write_text(BOARD_VIA.format(net="GND", x=20))

    assert _via_xs(_build(yaml_path)) == [20, 30]


def test_unknown_net_on_a_via_is_an_error(tmp_path):
    yaml_path = tmp_path / "design.yaml"
    yaml_path.write_text(BOARD_VIA.format(net="GDN", x=10))
    result = build(yaml_path, kicad_share=FAKE_SHARE)
    assert not result.success
    assert result.errors[0].code == "UNKNOWN-NET"
    assert "GDN" in result.errors[0].message
