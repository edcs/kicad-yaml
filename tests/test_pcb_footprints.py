"""PCB writer: footprint placement and back-side flip."""

from pathlib import Path
import tempfile

from kicad_yaml import kicad_net_patch  # noqa: F401
from kicad_yaml.layout import ResolvedComponent
from kicad_yaml.libraries import LibraryResolver
from kicad_yaml.pcb import write_pcb
from kicad_yaml.schema import Board, Design, Layer, Project, Sheet
from kiutils.board import Board as KiBoard

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_SHARE = FIXTURES / "fake_kicad_share"


def _design() -> Design:
    return Design(
        project=Project(name="t"),
        board=Board(size=(50.0, 30.0)),
        global_nets=["VCC", "GND"],
        templates={},
        sheets={"main": Sheet(paper="A4")},
    )


def test_front_footprint_placed():
    resolved = [
        ResolvedComponent(
            ref="C1",
            sheet_id="main",
            symbol_lib_name="Fake:FakeC",
            footprint_lib_name="Fake:FakeSMD",
            value="100n",
            pcb_position=(10.0, 15.0),
            pcb_layer=Layer.FRONT,
            pcb_rotation=0.0,
            pin_nets={"1": "VCC", "2": "GND"},
            no_connect_pins=[],
            sch_position=(100.0, 100.0),
        ),
    ]
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        write_pcb(
            _design(), resolved, net_order=["VCC", "GND"], output=out,
            libraries=LibraryResolver(kicad_share=FAKE_SHARE),
        )
        board = KiBoard.from_file(str(out))
    assert len(board.footprints) == 1
    fp = board.footprints[0]
    assert fp.properties["Reference"] == "C1"
    assert fp.properties["Value"] == "100n"
    assert fp.layer == "F.Cu"
    assert fp.position.X == 10.0 and fp.position.Y == 15.0
    pad_nets = {p.number: p.net.name for p in fp.pads if p.net}
    assert pad_nets == {"1": "VCC", "2": "GND"}


def test_back_footprint_layer_flipped_and_rotation_inverted():
    resolved = [
        ResolvedComponent(
            ref="R1",
            sheet_id="main",
            symbol_lib_name="Fake:FakeR",
            footprint_lib_name="Fake:FakeSMD",
            value="330",
            pcb_position=(20.0, 25.0),
            pcb_layer=Layer.BACK,
            pcb_rotation=90.0,      # clockwise as seen from the back
            pin_nets={"1": "VCC", "2": "GND"},
            no_connect_pins=[],
            sch_position=(100.0, 100.0),
        ),
    ]
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        write_pcb(
            _design(), resolved, net_order=["VCC", "GND"], output=out,
            libraries=LibraryResolver(kicad_share=FAKE_SHARE),
        )
        board = KiBoard.from_file(str(out))
    fp = board.footprints[0]
    assert fp.layer == "B.Cu"
    # kicad-yaml bakes footprint rotation into the pad/graphic positions
    # themselves (working around a KiCad rendering bug with rotated SMD
    # pads on the back layer), so the footprint's stored angle is 0 and
    # each pad carries the rotation on its own `at`.
    assert fp.position.angle == 0.0
    for pad in fp.pads:
        if pad.position is None:
            continue
        # 90 on the back turns pads counter-clockwise as seen from the front
        assert pad.position.angle == 90.0
    # All pad layers are B.*
    for pad in fp.pads:
        assert all(l.startswith("B.") for l in pad.layers if not l.startswith("*"))
    # FpText effects.justify.mirror should be True
    from kiutils.items.fpitems import FpText
    fp_texts = [g for g in fp.graphicItems if isinstance(g, FpText)]
    assert any(t.effects and t.effects.justify and t.effects.justify.mirror
               for t in fp_texts)


def test_back_footprint_pads_x_mirrored():
    """A part placed on the back must have its pad X-coords mirrored so the
    chip's physical pins land on the pads the schematic wired them to.

    The fake SMD footprint has pad 1 at local (-0.5, 0) and pad 2 at
    (+0.5, 0).  When placed on the front with no rotation, pad 1 stays at
    local X = -0.5.  When placed on the back, KiCad's native "flip to back"
    operation X-mirrors the footprint (matching how a chip physically lands
    when you put the same part on the other side of the board), so pad 1
    must end up at local X = +0.5 in the .kicad_pcb file.

    Without this, every IC on the back layer ends up wired to the
    mirror-image pin of what the schematic intended (e.g. an ESP32 module's
    3V3 trace lands on a GPIO instead of pin 2).
    """
    resolved = [
        ResolvedComponent(
            ref="U1",
            sheet_id="main",
            symbol_lib_name="Fake:FakeR",
            footprint_lib_name="Fake:FakeSMD",
            value="x",
            pcb_position=(10.0, 15.0),
            pcb_layer=Layer.BACK,
            pcb_rotation=0.0,
            pin_nets={"1": "VCC", "2": "GND"},
            no_connect_pins=[],
            sch_position=(100.0, 100.0),
        ),
    ]
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "t.kicad_pcb"
        write_pcb(
            _design(), resolved, net_order=["VCC", "GND"], output=out,
            libraries=LibraryResolver(kicad_share=FAKE_SHARE),
        )
        board = KiBoard.from_file(str(out))
    fp = board.footprints[0]
    pads_by_num = {p.number: p for p in fp.pads if p.position is not None}
    assert pads_by_num["1"].position.X == 0.5, (
        f"pad 1 should be X-mirrored to +0.5 on back layer, "
        f"got {pads_by_num['1'].position.X}"
    )
    assert pads_by_num["2"].position.X == -0.5
    # Y is unchanged by the mirror.
    assert pads_by_num["1"].position.Y == 0
    assert pads_by_num["2"].position.Y == 0
