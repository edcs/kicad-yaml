"""board.texts, board.vias and pcb.labels: loader + PCB writer."""

from pathlib import Path
import tempfile
import textwrap

import pytest

from kicad_yaml import kicad_net_patch  # noqa: F401
from kicad_yaml import kicad_property_patch  # noqa: F401
from kicad_yaml.layout import ResolvedComponent
from kicad_yaml.libraries import LibraryResolver
from kicad_yaml.loader import load_design, LoadError
from kicad_yaml.pcb import placed_label_positions, write_pcb
from kicad_yaml.schema import (
    Board, BoardText, BoardVia, Design, LabelPlacement, Layer, Project, Sheet,
)
from kiutils.board import Board as KiBoard

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_SHARE = FIXTURES / "fake_kicad_share"


# --------------------------------------------------------------------------
# loader
# --------------------------------------------------------------------------

_BASE_YAML = """\
project: {{name: t}}
board:
  size: [50, 30]
{board_extra}
global_nets: [VCC, GND]
templates:
  c: {{symbol: "Fake:FakeC", footprint: "Fake:FakeSMD", value: 100n}}
sheets:
  main:
    components:
      - ref: C1
        template: c
        pcb: {pcb}
        pin_nets: {{"1": VCC, "2": GND}}
"""


def _yaml(board_extra: str = "", pcb: str = "{position: [10, 15]}") -> str:
    return _BASE_YAML.format(
        board_extra=textwrap.indent(textwrap.dedent(board_extra), "  "),
        pcb=pcb,
    )


def test_board_texts_parse_with_defaults():
    design = load_design(_yaml("""
        texts:
          - text: "TP1 VCC"
            position: [5, 6]
          - text: "back label"
            position: [7, 8]
            layer: B.SilkS
            size: [0.8, 0.8]
            thickness: 0.12
            rotation: 90
            justify: right
            mirror: false
    """))
    t1, t2 = design.board.texts
    assert t1.text == "TP1 VCC"
    assert t1.position == (5.0, 6.0)
    assert t1.layer == "F.SilkS"
    assert t1.size is None
    assert t1.thickness == 0.15
    assert t1.rotation == 0.0
    assert t1.justify is None
    assert t1.mirror is None
    assert t2.layer == "B.SilkS"
    assert t2.size == (0.8, 0.8)
    assert t2.thickness == 0.12
    assert t2.rotation == 90.0
    assert t2.justify == "right"
    assert t2.mirror is False


def test_board_text_layer_aliases_are_normalised():
    design = load_design(_yaml("""
        texts:
          - {text: a, position: [1, 1], layer: F.Silkscreen}
          - {text: b, position: [1, 2], layer: B.Silkscreen}
    """))
    assert [t.layer for t in design.board.texts] == ["F.SilkS", "B.SilkS"]


def test_board_text_rejects_unknown_key_and_bad_justify():
    with pytest.raises(LoadError):
        load_design(_yaml("texts:\n  - {text: a, position: [1, 1], colour: red}\n"))
    with pytest.raises(LoadError):
        load_design(_yaml("texts:\n  - {text: a, position: [1, 1], justify: middle}\n"))
    with pytest.raises(LoadError):
        load_design(_yaml("texts:\n  - {position: [1, 1]}\n"))


def test_board_vias_parse_with_defaults():
    design = load_design(_yaml("""
        vias:
          - {net: VCC, position: [3, 4]}
          - {net: GND, position: [5, 6], size: 0.8, drill: 0.4}
    """))
    v1, v2 = design.board.vias
    assert (v1.net, v1.position, v1.size, v1.drill) == ("VCC", (3.0, 4.0), 0.6, 0.3)
    assert (v2.net, v2.position, v2.size, v2.drill) == ("GND", (5.0, 6.0), 0.8, 0.4)


def test_board_via_rejects_missing_net_and_unknown_key():
    with pytest.raises(LoadError):
        load_design(_yaml("vias:\n  - {position: [1, 1]}\n"))
    with pytest.raises(LoadError):
        load_design(_yaml("vias:\n  - {net: VCC, position: [1, 1], layer: F.Cu}\n"))


def test_pcb_labels_parse():
    design = load_design(_yaml(pcb=(
        "{position: [10, 15], rotation: 90, "
        "labels: {reference: {offset: [0, -2.5], rotation: 180}, "
        "value: {offset: [1, 2]}}}"
    )))
    labels = design.sheets["main"].components[0].pcb.labels
    assert labels["reference"].offset == (0.0, -2.5)
    assert labels["reference"].rotation == 180.0
    assert labels["value"].offset == (1.0, 2.0)
    assert labels["value"].rotation == 0.0


def test_pcb_labels_default_empty_and_reject_bad_keys():
    design = load_design(_yaml())
    assert design.sheets["main"].components[0].pcb.labels == {}
    with pytest.raises(LoadError):
        load_design(_yaml(pcb="{position: [1, 1], labels: {datasheet: {offset: [0, 0]}}}"))
    with pytest.raises(LoadError):
        load_design(_yaml(pcb="{position: [1, 1], labels: {reference: {rotation: 90}}}"))


# --------------------------------------------------------------------------
# PCB writer
# --------------------------------------------------------------------------

def _design(**board_kwargs) -> Design:
    return Design(
        project=Project(name="t"),
        board=Board(size=(50.0, 30.0), **board_kwargs),
        global_nets=["VCC", "GND"],
        templates={},
        sheets={"main": Sheet(paper="A4")},
    )


def _component(ref="C1", rotation=0.0, layer=Layer.FRONT, labels=None) -> ResolvedComponent:
    return ResolvedComponent(
        ref=ref,
        sheet_id="main",
        symbol_lib_name="Fake:FakeC",
        footprint_lib_name="Fake:FakeSMD",
        value="100n",
        pcb_position=(10.0, 15.0),
        pcb_layer=layer,
        pcb_rotation=rotation,
        pin_nets={"1": "VCC", "2": "GND"},
        no_connect_pins=[],
        sch_position=(100.0, 100.0),
        pcb_labels=labels or {},
    )


def _write(design, resolved, out):
    write_pcb(
        design, resolved, net_order=["VCC", "GND"], output=out,
        libraries=LibraryResolver(kicad_share=FAKE_SHARE),
    )
    return KiBoard.from_file(str(out))


def _gr_texts(board):
    return [g for g in board.graphicItems if type(g).__name__ == "GrText"]


def test_board_texts_written_front_and_back():
    design = _design(
        reference_font_size=(0.8, 0.8),
        texts=[
            BoardText(text="front", position=(5.0, 6.0)),
            BoardText(text="back", position=(7.0, 8.0), layer="B.SilkS",
                      rotation=90.0, justify="right", size=(1.2, 1.0)),
            BoardText(text="unmirrored", position=(1.0, 1.0), layer="B.SilkS",
                      mirror=False),
        ],
    )
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        board = _write(design, [], out)
        raw = out.read_text()
    texts = {t.text: t for t in _gr_texts(board)}
    assert set(texts) == {"front", "back", "unmirrored"}

    front = texts["front"]
    assert front.layer == "F.SilkS"
    assert (front.position.X, front.position.Y) == (5.0, 6.0)
    # size falls back to board.reference_font_size
    assert (front.effects.font.height, front.effects.font.width) == (0.8, 0.8)
    assert front.effects.font.thickness == 0.15
    assert not front.effects.justify.mirror

    back = texts["back"]
    assert back.layer == "B.SilkS"
    assert back.position.angle == 90.0
    assert back.effects.justify.horizontally == "right"
    assert back.effects.justify.mirror          # auto-mirrored on B.*
    # size is [width, height], like board.reference_font_size
    assert (back.effects.font.width, back.effects.font.height) == (1.2, 1.0)

    assert not texts["unmirrored"].effects.justify.mirror
    assert "(gr_text" in raw


def test_board_vias_written_and_supersede_preserved_copies():
    design = _design(vias=[
        BoardVia(net="VCC", position=(12.3456, 20.0), size=0.6, drill=0.3),
        BoardVia(net="GND", position=(30.0, 10.0), size=0.8, drill=0.4),
    ])
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        board = _write(design, [], out)
        vias = [t for t in board.traceItems if type(t).__name__ == "Via"]
        assert len(vias) == 2
        by_pos = {(v.position.X, v.position.Y): v for v in vias}
        assert by_pos[(12.3456, 20.0)].drill == 0.3
        assert by_pos[(12.3456, 20.0)].net == 1      # VCC is net 1
        assert by_pos[(30.0, 10.0)].net == 2
        assert by_pos[(30.0, 10.0)].size == 0.8
        assert set(by_pos[(30.0, 10.0)].layers) == {"F.Cu", "B.Cu"}

        # Simulate the user having a hand-placed via at the same spot with a
        # different drill (e.g. an old 0.35 mm hole): the YAML entry wins and
        # the file ends up with exactly one via there.
        design.board.vias[0].drill = 0.35
        board = _write(design, [], out)
        vias = [t for t in board.traceItems if type(t).__name__ == "Via"]
        assert len(vias) == 2
        drills = sorted(v.drill for v in vias)
        assert drills == [0.35, 0.4]


def _ref_at(board, ref):
    fp = next(f for f in board.footprints if f.properties["Reference"] == ref)
    raw = fp._rawProperties["Reference"]
    at = next(s for s in raw[3:] if isinstance(s, list) and s[0] == "at")
    return (float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0)


def _value_at(board, ref):
    fp = next(f for f in board.footprints if f.properties["Reference"] == ref)
    raw = fp._rawProperties["Value"]
    at = next(s for s in raw[3:] if isinstance(s, list) and s[0] == "at")
    return (float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0)


def test_labels_override_reference_and_value_placement():
    labels = {
        "reference": LabelPlacement(offset=(0.0, -2.95), rotation=180.0),
        "value": LabelPlacement(offset=(0.0, 3.25)),
    }
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        # rotation 90 would normally rotate the library default; an explicit
        # label offset is in board coordinates and is written verbatim.
        board = _write(_design(), [_component(rotation=90.0, labels=labels)], out)
    assert _ref_at(board, "C1") == (0.0, -2.95, 180.0)
    assert _value_at(board, "C1") == (0.0, 3.25, 0.0)


def test_labels_absent_keeps_library_default_rotated():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        board = _write(_design(), [_component(rotation=90.0)], out)
    # FakeSMD's reference sits at (0, -2); rotated 90 in KiCad's frame it
    # lands at (2, 0) with angle 270 — exactly what placed_label_positions
    # predicts.
    libs = LibraryResolver(kicad_share=FAKE_SHARE)
    expected = placed_label_positions(libs.footprint("Fake:FakeSMD"), 90.0, Layer.FRONT)
    x, y, a = _ref_at(board, "C1")
    ex, ey, ea = expected["Reference"]
    assert (round(x, 6), round(y, 6), a) == (round(ex, 6), round(ey, 6), ea)
    assert (round(ex, 6), round(ey, 6), ea) == (2.0, 0.0, 270.0)


def test_placed_label_positions_matches_back_side_build():
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        board = _write(_design(), [_component(rotation=45.0, layer=Layer.BACK)], out)
    libs = LibraryResolver(kicad_share=FAKE_SHARE)
    expected = placed_label_positions(libs.footprint("Fake:FakeSMD"), 45.0, Layer.BACK)
    x, y, a = _ref_at(board, "C1")
    ex, ey, ea = expected["Reference"]
    assert (round(x, 6), round(y, 6), round(a, 6)) == (round(ex, 6), round(ey, 6), round(ea, 6))
    fp = board.footprints[0]
    assert fp.layer == "B.Cu"
