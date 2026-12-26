"""Tests for the sync command."""

from pathlib import Path

import pytest

from kicad_yaml import build
from kicad_yaml.cli import main
from kicad_yaml.sync import (
    FootprintPosition, read_pcb_positions, recover_rotation,
)

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_SHARE = FIXTURES / "fake_kicad_share"


class TestReadPcbPositions:
    """read_pcb_positions extracts ref -> position data from a .kicad_pcb."""

    def test_reads_positions_from_built_pcb(self, tmp_path):
        yaml_path = FIXTURES / "integration_flat.yaml"
        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success

        pcb_path = tmp_path / "integration_flat.kicad_pcb"
        positions = read_pcb_positions(pcb_path)

        # R1 is explicit: position [5, 5], back layer
        assert "R1" in positions
        r1 = positions["R1"]
        assert r1.x == pytest.approx(5.0)
        assert r1.y == pytest.approx(5.0)
        assert r1.layer == "B.Cu"
        # Rotation is baked, so stored angle should be 0
        assert r1.angle == pytest.approx(0.0)

        # Grid components are also present (the reader doesn't filter)
        assert "LED1" in positions
        assert "C1" in positions

    def test_missing_pcb_raises(self):
        with pytest.raises(FileNotFoundError):
            read_pcb_positions(Path("/nonexistent/board.kicad_pcb"))


import shutil

from kiutils.board import Board as KiBoard
from kiutils.footprint import Footprint, Pad
from kiutils.items.common import Position
from ruamel.yaml import YAML

from kicad_yaml.sync import sync_positions


class TestSyncPositions:
    """sync_positions updates YAML in-place from PCB positions."""

    def _build_and_get_paths(self, tmp_path):
        """Build a PCB from integration_flat.yaml, return (yaml_copy, pcb_path)."""
        yaml_src = FIXTURES / "integration_flat.yaml"
        yaml_copy = tmp_path / "design.yaml"
        shutil.copy(yaml_src, yaml_copy)

        result = build(yaml_copy, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "integration_flat.kicad_pcb"
        return yaml_copy, pcb_path

    def test_position_update(self, tmp_path):
        yaml_path, pcb_path = self._build_and_get_paths(tmp_path)

        # Move R1 in the PCB
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.X = 25.0
        r1.position.Y = 10.0
        board.to_file(str(pcb_path))

        # Sync
        outcome = sync_positions(yaml_path, pcb_path)
        assert len(outcome.changes) == 1
        assert outcome.changes[0].ref == "R1"

        # Verify YAML updated
        yaml = YAML(typ="safe")
        data = yaml.load(yaml_path)
        r1_pcb = data["sheets"]["main"]["components"][0]["pcb"]
        assert r1_pcb["position"] == [25.0, 10.0]

    def test_rotation_update(self, tmp_path):
        yaml_path, pcb_path = self._build_and_get_paths(tmp_path)

        # Rotate R1 in KiCad (it's on back layer, yaml rotation=90)
        # KiCad's stored angle runs the same way as `rotation` on the back
        # layer (checked against pcbnew), so 315 there takes 90 to 45.
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.angle = 315.0
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert len(outcome.changes) == 1

        yaml = YAML(typ="safe")
        data = yaml.load(yaml_path)
        r1_pcb = data["sheets"]["main"]["components"][0]["pcb"]
        assert r1_pcb["rotation"] == 45.0

    def test_grid_components_skipped(self, tmp_path):
        yaml_path, pcb_path = self._build_and_get_paths(tmp_path)

        # Move a grid component — should be ignored
        board = KiBoard.from_file(str(pcb_path))
        led1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "LED1")
        led1.position.X = 999.0
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path)
        assert len(outcome.changes) == 0

    def test_no_changes(self, tmp_path):
        yaml_path, pcb_path = self._build_and_get_paths(tmp_path)

        # Read original YAML bytes
        original = yaml_path.read_text()

        outcome = sync_positions(yaml_path, pcb_path)
        assert len(outcome.changes) == 0

        # YAML should be byte-identical
        assert yaml_path.read_text() == original

    def test_preserves_yaml_structure(self, tmp_path):
        """Non-position content (templates, grids, pin_nets) survives sync."""
        yaml_path, pcb_path = self._build_and_get_paths(tmp_path)

        # Move R1
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.X = 30.0
        board.to_file(str(pcb_path))

        sync_positions(yaml_path, pcb_path)

        # Verify other YAML content intact
        yaml = YAML(typ="safe")
        data = yaml.load(yaml_path)
        assert data["project"]["name"] == "integration_flat"
        assert data["global_nets"] == ["VCC", "GND"]
        assert "fake_led" in data["templates"]
        r1_comp = data["sheets"]["main"]["components"][0]
        assert r1_comp["pin_nets"] == {"1": "MCU_DATA", "2": "D0"}
        assert r1_comp["template"] == "fake_r"
        # Grid still present
        assert len(data["sheets"]["main"]["grids"]) == 1


class TestSyncCli:
    """CLI integration for the sync subcommand."""

    def test_sync_command_ok(self, tmp_path, monkeypatch, capsys):
        yaml_src = FIXTURES / "integration_flat.yaml"
        yaml_copy = tmp_path / "design.yaml"
        shutil.copy(yaml_src, yaml_copy)
        monkeypatch.setenv("KICAD_SHARE", str(FAKE_SHARE))

        # Build first so we have a PCB
        exit_code = main(["build", str(yaml_copy)])
        assert exit_code == 0
        capsys.readouterr()  # clear build output

        # Now sync (no changes expected since we just built)
        exit_code = main(["sync", str(yaml_copy)])
        assert exit_code == 0
        out = capsys.readouterr().out
        assert "no position changes" in out.lower()

    def test_sync_command_missing_pcb(self, tmp_path, monkeypatch, capsys):
        # Write a YAML but don't build
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text((FIXTURES / "integration_flat.yaml").read_text())
        monkeypatch.setenv("KICAD_SHARE", str(FAKE_SHARE))

        exit_code = main(["sync", str(yaml_path)])
        assert exit_code == 1
        err = capsys.readouterr().err
        assert "error" in err.lower()

    def test_sync_command_missing_yaml(self, monkeypatch, capsys):
        monkeypatch.setenv("KICAD_SHARE", str(FAKE_SHARE))
        exit_code = main(["sync", "/nonexistent/design.yaml"])
        assert exit_code == 1
        err = capsys.readouterr().err
        assert "error" in err.lower()


class TestSyncOutput:
    """The sync command prints per-component change details."""

    def test_prints_position_changes(self, tmp_path, monkeypatch, capsys):
        yaml_src = FIXTURES / "integration_flat.yaml"
        yaml_copy = tmp_path / "design.yaml"
        shutil.copy(yaml_src, yaml_copy)
        monkeypatch.setenv("KICAD_SHARE", str(FAKE_SHARE))

        # Build
        assert main(["build", str(yaml_copy)]) == 0
        capsys.readouterr()

        # Move R1 in the PCB
        pcb_path = tmp_path / "integration_flat.kicad_pcb"
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.X = 25.0
        r1.position.Y = 10.0
        board.to_file(str(pcb_path))

        # Sync
        assert main(["sync", str(yaml_copy)]) == 0
        out = capsys.readouterr().out
        assert "R1" in out
        assert "25.0" in out
        assert "10.0" in out


class TestSyncWarnings:
    """Sync warns about refs present in YAML but missing from PCB."""

    def test_warns_on_missing_pcb_ref(self, tmp_path, monkeypatch, capsys):
        # Create a YAML with a component that won't be in the PCB
        yaml_text = """\
project:
  name: warn_test
board:
  size: [50, 30]
global_nets: [VCC, GND]
templates:
  fc:
    symbol: Fake:FakeC
    footprint: Fake:FakeSMD
sheets:
  main:
    paper: A4
    components:
      - ref: C1
        template: fc
        pcb: {position: [10, 10]}
        pin_nets: {"1": VCC, "2": GND}
"""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(yaml_text)
        monkeypatch.setenv("KICAD_SHARE", str(FAKE_SHARE))

        # Build to get PCB
        assert main(["build", str(yaml_path)]) == 0

        # Now add a second component to the YAML (not in PCB)
        yaml_text_v2 = yaml_text.rstrip() + """
      - ref: C2
        template: fc
        pcb: {position: [20, 10]}
        pin_nets: {"1": VCC, "2": GND}
"""
        yaml_path.write_text(yaml_text_v2)

        # Sync — should warn about C2 missing from PCB
        capsys.readouterr()
        assert main(["sync", str(yaml_path)]) == 0
        output = capsys.readouterr()
        assert "C2" in output.err
        assert "not found" in output.err.lower()


class TestSyncGeometryRotationRecovery:
    """sync recovers a footprint's total user rotation by comparing board
    pad geometry against the library footprint, instead of trusting the
    stored PCB angle as a one-shot delta. This is what makes repeated
    ``sync`` runs against the same (un-rebuilt) .kicad_pcb idempotent."""

    def test_sync_twice_without_build_is_idempotent(self, tmp_path):
        yaml_text = """\
project:
  name: rot_front_test
board:
  size: [40, 30]
global_nets: [VCC, GND]
templates:
  fr:
    symbol: Fake:FakeR
    footprint: Fake:FakeSMD
sheets:
  main:
    paper: A4
    components:
      - ref: R1
        template: fr
        pcb:
          position: [10, 10]
          layer: front
          rotation: 90
        pin_nets: {"1": VCC, "2": GND}
"""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(yaml_text)

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "rot_front_test.kicad_pcb"

        # Simulate the user rotating the part a further 90 deg (CCW, in
        # kicad-yaml's own `rotation:` sense) in KiCad after the build.
        # KiCad records this as the footprint's own position.angle; it
        # does not touch the already-baked pad coordinates written by the
        # build. The value written is -90, not +90: KiCad's file-format
        # angle composes with local pad coordinates using the OPPOSITE
        # sign from kicad-yaml's own `rotation:` convention — verified
        # directly against pcbnew (pcbnew.LoadBoard + fp.Rotate() +
        # pad.GetPosition()); see recover_rotation's docstring and
        # TestSyncRealDaughterboard, which anchors this against a real,
        # physically-manufactured board.
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.angle = -90.0
        board.to_file(str(pcb_path))

        outcome1 = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome1.warnings == []
        yaml = YAML(typ="safe")
        data = yaml.load(yaml_path)
        assert data["sheets"]["main"]["components"][0]["pcb"]["rotation"] == 180.0

        # Second sync against the *same*, untouched PCB file must not
        # drift further. Before the fix this compounded the stored delta
        # again and produced 270.
        outcome2 = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome2.warnings == []
        data2 = yaml.load(yaml_path)
        assert data2["sheets"]["main"]["components"][0]["pcb"]["rotation"] == 180.0

    def test_sync_recovers_rotation_from_geometry_when_yaml_is_stale(self, tmp_path):
        yaml_text = """\
project:
  name: rot_stale_test
board:
  size: [40, 30]
global_nets: [VCC, GND]
templates:
  fr:
    symbol: Fake:FakeR
    footprint: Fake:FakeSMD
sheets:
  main:
    paper: A4
    components:
      - ref: R1
        template: fr
        pcb:
          position: [10, 10]
          layer: front
        pin_nets: {"1": VCC, "2": GND}
"""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(yaml_text)

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "rot_stale_test.kicad_pcb"

        # Hand-edit the YAML's rotation to a wrong value without rebuilding.
        rt_yaml = YAML(typ="rt")
        rt_yaml.preserve_quotes = True
        rt_yaml.indent(mapping=2, sequence=4, offset=2)
        doc = rt_yaml.load(yaml_path)
        doc["sheets"]["main"]["components"][0]["pcb"]["rotation"] = 270
        rt_yaml.dump(doc, yaml_path)

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome.warnings == []
        assert len(outcome.changes) == 1
        assert outcome.changes[0].new_rotation == 0.0

        safe_yaml = YAML(typ="safe")
        data = safe_yaml.load(yaml_path)
        # 0 rotation is stored as an absent key (see _format_rotation).
        assert "rotation" not in data["sheets"]["main"]["components"][0]["pcb"]

    def test_sync_back_layer_rotation_recovered(self, tmp_path):
        yaml_text = """\
project:
  name: rot_back_test
board:
  size: [40, 30]
global_nets: [VCC, GND]
templates:
  fr:
    symbol: Fake:FakeR
    footprint: Fake:FakeSMD
sheets:
  main:
    paper: A4
    components:
      - ref: R1
        template: fr
        pcb:
          position: [10, 10]
          layer: back
          rotation: 90
        pin_nets: {"1": VCC, "2": GND}
"""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(yaml_text)

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "rot_back_test.kicad_pcb"

        # Same simulated further-90-in-KiCad as the front-layer test (see
        # its comment for why the file value is -90, not +90).
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.position.angle = -90.0
        board.to_file(str(pcb_path))

        outcome1 = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome1.warnings == []
        yaml = YAML(typ="safe")
        data = yaml.load(yaml_path)
        # On the back layer, resolve_rotation_for_layer negates the user
        # rotation before it is stored, so the same simulated stored-angle
        # bump composes to a different total than on the front layer (0,
        # i.e. no rotation key, rather than 180). What matters here is
        # that it is stable across repeated syncs.
        assert "rotation" not in data["sheets"]["main"]["components"][0]["pcb"]

        outcome2 = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome2.warnings == []
        data2 = yaml.load(yaml_path)
        assert "rotation" not in data2["sheets"]["main"]["components"][0]["pcb"]

    def test_sync_symmetric_footprint_keeps_yaml_rotation(self, tmp_path):
        yaml_text = """\
project:
  name: rot_symmetric_test
board:
  size: [40, 30]
global_nets: [VCC, GND]
templates:
  ftp:
    symbol: Fake:FakeC
    footprint: Fake:FakeTP
sheets:
  main:
    paper: A4
    components:
      - ref: TP1
        template: ftp
        pcb:
          position: [10, 10]
          layer: front
          rotation: 37
        pin_nets: {"1": VCC}
"""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(yaml_text)

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "rot_symmetric_test.kicad_pcb"

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome.changes == []
        assert outcome.warnings == []

        safe_yaml = YAML(typ="safe")
        data = safe_yaml.load(yaml_path)
        assert data["sheets"]["main"]["components"][0]["pcb"]["rotation"] == 37

    def test_sync_keeps_yaml_rotation_with_warning_when_no_fit(self, tmp_path):
        yaml_src = FIXTURES / "integration_flat.yaml"
        yaml_copy = tmp_path / "design.yaml"
        shutil.copy(yaml_src, yaml_copy)

        result = build(yaml_copy, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "integration_flat.kicad_pcb"

        # Corrupt one of R1's pads so no candidate rotation can fit the
        # board geometry, and give it a stored angle that must not be
        # mistaken for a rotation delta.
        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        r1.pads[0].position.X = 999.0
        r1.position.angle = 45.0
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_copy, pcb_path, kicad_share=FAKE_SHARE)

        assert any("R1" in w for w in outcome.warnings)
        assert outcome.changes == []

    def test_unconfirmed_rotation_leaves_labels_alone(self, tmp_path):
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("lab", "front", None))
        before = yaml_path.read_text()
        assert build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE).success
        pcb_path = tmp_path / "lab.kicad_pcb"
        board = KiBoard.from_file(str(pcb_path))
        board.footprints[0].pads[0].position.X = 9.0
        board.footprints[0].position.angle = 90.0
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)

        assert outcome.warnings and outcome.label_changes == []
        assert yaml_path.read_text() == before

    @pytest.mark.parametrize("rotation", [0.0, 90.0, 180.0, 270.0])
    def test_yaml_rotation_wins_when_pads_fit_several_angles(self, rotation):
        """Four pads with one number look the same at every right angle."""
        ring = [("1", 2.0, 0.0), ("1", -2.0, 0.0), ("1", 0.0, 2.0), ("1", 0.0, -2.0)]
        library = Footprint()
        library.pads = [Pad(number=n, position=Position(x, y)) for n, x, y in ring]
        board = FootprintPosition(x=0, y=0, angle=0, layer="F.Cu", pads=ring)
        assert recover_rotation("H1", board, rotation, library) == (rotation, None)

    def test_sync_without_kicad_never_changes_rotation(self, tmp_path, monkeypatch):
        """With no footprint library there is nothing to check a rotation
        against, so sync must leave it alone rather than guess."""
        monkeypatch.delenv("KICAD_SHARE", raising=False)
        monkeypatch.setattr(
            "kicad_yaml.libraries._auto_detect_kicad_share", lambda: None,
        )
        real = FIXTURES / "real_daughterboard"
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text((real / "design.yaml").read_text())

        outcome = sync_positions(yaml_path, real / "daughterboard.kicad_pcb")

        assert outcome.changes == []
        assert outcome.warnings
        assert yaml_path.read_text() == (real / "design.yaml").read_text()

    @pytest.mark.parametrize("layer", ["front", "back"])
    @pytest.mark.parametrize("built,turned", [(0, 30), (15, 30), (90, 37)])
    def test_sync_recovers_arbitrary_angles(self, tmp_path, layer, built, turned):
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("anyangle", layer, built))
        assert build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE).success
        pcb_path = tmp_path / "anyangle.kicad_pcb"
        board = KiBoard.from_file(str(pcb_path))
        _set_kicad_rotation(board.footprints[0], float(turned))
        board.to_file(str(pcb_path))
        sign = 1 if layer == "front" else -1

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)

        assert outcome.warnings == []
        assert outcome.changes[0].new_rotation == (built + sign * turned) % 360
        again = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert again.changes == [] and again.warnings == []

    def test_sync_skips_a_part_flipped_to_the_other_side(self, tmp_path):
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("flipped", "front", None))
        before = yaml_path.read_text()
        assert build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE).success
        pcb_path = tmp_path / "flipped.kicad_pcb"
        board = KiBoard.from_file(str(pcb_path))
        board.footprints[0].layer = "B.Cu"
        board.footprints[0].position.X += 5
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)

        assert outcome.changes == []
        assert any("R1" in w and "layer" in w for w in outcome.warnings)
        assert yaml_path.read_text() == before


import math

import pytest as _pytest  # local alias avoids shadowing the module-level `pytest` import


def _yaml_for_rotation_test(name: str, layer: str, rotation) -> str:
    rot_line = f"          rotation: {rotation}\n" if rotation else ""
    return f"""\
project:
  name: {name}
board:
  size: [40, 30]
global_nets: [VCC, GND]
templates:
  fr:
    symbol: Fake:FakeR
    footprint: Fake:FakeSMD
sheets:
  main:
    paper: A4
    components:
      - ref: R1
        template: fr
        pcb:
          position: [10, 10]
          layer: {layer}
{rot_line}        pin_nets: {{"1": VCC, "2": GND}}
"""


def _local_pads(pcb_path, ref="R1"):
    """Read a footprint's baked local pad positions, asserting the stored
    angle is 0 (i.e. the board really is freshly built / fully baked, not
    carrying an un-rebuilt manual rotation)."""
    board = KiBoard.from_file(str(pcb_path))
    fp = next(f for f in board.footprints if f.properties["Reference"] == ref)
    assert (fp.position.angle or 0.0) == 0.0
    return {p.number: (p.position.X, p.position.Y) for p in fp.pads}


def _rotate(pt, angle_deg):
    theta = math.radians(angle_deg)
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    x, y = pt
    return (x * cos_t - y * sin_t, x * sin_t + y * cos_t)


def _set_kicad_rotation(footprint, theta_ccw: float) -> None:
    """Simulate the user further-rotating an already-built footprint by
    ``theta_ccw`` degrees, CCW in kicad-yaml's own `rotation:` sense,
    using KiCad's GUI rotate tool.

    KiCad does not touch local pad coordinates when a footprint is
    rotated in the UI — it only changes the footprint's own stored
    ``position.angle`` (see recover_rotation's docstring). What value it
    writes there is -theta_ccw, not +theta_ccw: verified directly against
    pcbnew (pcbnew.LoadBoard + fp.Rotate() + pad.GetPosition() /
    fp.GetOrientationDegrees()) — kicad-yaml's own `_bake_footprint_rotation`
    formula for `rotation: R` on the front layer produces the exact same
    absolute pad geometry as loading a rotation-0 build into pcbnew and
    calling fp.Rotate() by -R, which pcbnew then stores as `(at x y -R)`.
    This helper exists specifically so tests simulate what KiCad actually
    writes, rather than an intuitive-but-wrong direct assignment — see
    the code-review history in the git log for kicad_yaml/sync.py for the
    real-board bug this caused.
    """
    footprint.position.angle = -theta_ccw % 360.0
    if footprint.position.angle > 180.0:
        footprint.position.angle -= 360.0


class TestSyncRotationSignConvention:
    """Discriminating regression tests for how sync combines a footprint's
    baked (library-comparison) rotation with a further stored angle added
    in KiCad. 180-apart candidates (e.g. 90 vs 270) are geometrically
    distinguishable for the asymmetric-pad-numbering FakeSMD footprint, so
    these catch a sign error that direction-blind cases (0/180) cannot.

    Every "further rotate by theta CCW" step below goes through
    `_set_kicad_rotation`, which writes the stored angle the way real
    KiCad does (see its docstring) rather than a naive `= theta`, since a
    naive assignment is exactly what let the original version of these
    tests pass against a version of `recover_rotation` that had the sign
    backwards (caught only by TestSyncRealDaughterboard, built from an
    actual physically-manufactured board)."""

    def test_sync_recovers_90_not_270(self, tmp_path):
        """Build at rotation 0, then have KiCad further-rotate the part
        by +90 CCW — total user rotation must be 90, not 270."""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("sign_t1", "front", None))

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "sign_t1.kicad_pcb"

        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        _set_kicad_rotation(r1, 90.0)
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome.warnings == []
        assert len(outcome.changes) == 1
        assert outcome.changes[0].new_rotation == 90.0

    def test_sync_recovers_0_from_90_plus_negative_90(self, tmp_path):
        """Build at rotation 90, then have KiCad further-rotate the part
        by -90 CCW — total user rotation must be back to 0."""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("sign_t2", "front", 90))

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "sign_t2.kicad_pcb"

        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        _set_kicad_rotation(r1, -90.0)
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome.warnings == []
        assert len(outcome.changes) == 1
        assert outcome.changes[0].new_rotation == 0.0

    def test_sync_back_layer_reproduces_build_geometry(self, tmp_path):
        """Build at rotation 90 on the back layer, have KiCad
        further-rotate the part by +90 CCW, sync, then rebuild from the
        synced YAML. The rebuilt pads must exactly reproduce the
        (stored-angle-rotated) geometry the board actually had at sync
        time — this is the property that actually matters, and it
        sidesteps having to hand-derive the back-layer expected rotation
        value."""
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(_yaml_for_rotation_test("sign_t3", "back", 90))

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / "sign_t3.kicad_pcb"
        pads_before = _local_pads(pcb_path)

        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        _set_kicad_rotation(r1, 90.0)
        board.to_file(str(pcb_path))

        outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
        assert outcome.warnings == []

        result2 = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result2.success
        pads_after = _local_pads(pcb_path)

        for num, pt in pads_before.items():
            expected = _rotate(pt, 90.0)
            actual = pads_after[num]
            assert actual == _pytest.approx(expected, abs=1e-3), (
                f"pad {num}: expected {expected}, got {actual}"
            )

    @_pytest.mark.parametrize("build_rotation", [0, 90, 180, 270])
    @_pytest.mark.parametrize("theta_ccw", [-90, 0, 90, 180])
    @_pytest.mark.parametrize("layer", ["front", "back"])
    def test_sync_rotation_round_trip_property(
        self, tmp_path, build_rotation, theta_ccw, layer,
    ):
        """For every combination of an initial build rotation, a further
        KiCad rotation (theta_ccw degrees, CCW in kicad-yaml's own
        `rotation:` sense — see `_set_kicad_rotation`), and layer: build,
        apply the further rotation the way KiCad does, sync, then build
        again. The second build's baked pad geometry must exactly equal
        the first build's pads rotated by theta_ccw — i.e. sync must
        recover *exactly* the rotation that reproduces what the board
        actually looked like when synced, regardless of front/back sign
        conventions. This is the strongest possible self-consistency
        check on sync's rotation math (see TestSyncRealDaughterboard for
        the externally-anchored counterpart, which is what actually
        catches a sign error here rather than just checking that build
        and sync agree with *each other*)."""
        name = f"rt_{layer}_{build_rotation}_{theta_ccw}".replace("-", "n")
        yaml_path = tmp_path / "design.yaml"
        yaml_path.write_text(
            _yaml_for_rotation_test(name, layer, build_rotation or None)
        )

        result = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result.success
        pcb_path = tmp_path / f"{name}.kicad_pcb"
        pads_before = _local_pads(pcb_path)

        board = KiBoard.from_file(str(pcb_path))
        r1 = next(fp for fp in board.footprints if fp.properties["Reference"] == "R1")
        _set_kicad_rotation(r1, float(theta_ccw))
        board.to_file(str(pcb_path))

        sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)

        result2 = build(yaml_path, output_dir=tmp_path, kicad_share=FAKE_SHARE)
        assert result2.success
        pads_after = _local_pads(pcb_path)

        for num, pt in pads_before.items():
            expected = _rotate(pt, float(theta_ccw))
            actual = pads_after[num]
            assert actual == _pytest.approx(expected, abs=1e-3), (
                f"{name} pad {num}: expected {expected}, got {actual}"
            )


class TestSyncRealDaughterboard:
    """Regression test built from a real, physically-manufactured board
    (see tests/fixtures/real_daughterboard/). Its design.yaml already
    holds the ground-truth-correct total rotations for every part —
    verified externally by building from it and matching every pad of
    the real board to pcbnew's own reported absolute positions to
    0.5 micron. So `sync` against a copy of this exact PCB must report
    no changes at all, except U1: its thermal-via pads were hand-edited
    on the real board, so geometry recovery legitimately can't find a
    fit and the YAML value is kept with an expected warning.

    This test exists because a purely synthetic round-trip test (see
    TestSyncRotationSignConvention) cannot catch a systematic sign error
    in how a footprint's stored KiCad angle is interpreted: if both the
    simulated "KiCad rotation" and the recovery formula share the same
    (possibly wrong) sign convention, a self-consistency check passes
    even though it disagrees with what real KiCad actually writes. Only
    real, KiCad-authored board data — cross-checked against pcbnew
    itself — can anchor that convention. See recover_rotation's
    docstring for the pcbnew-verified frame-of-reference details."""

    REAL_BOARD = FIXTURES / "real_daughterboard"

    @staticmethod
    def _copy_fixture(src: Path, dst: Path) -> None:
        # The fixture files are read-only; sync may now legitimately write
        # the YAML (label placements), so the working copies must be writable.
        shutil.copy(src, dst)
        dst.chmod(0o644)

    def test_sync_reports_no_changes_except_expected_u1_warning(self, tmp_path):
        yaml_path = tmp_path / "design.yaml"
        pcb_path = tmp_path / "daughterboard.kicad_pcb"
        self._copy_fixture(self.REAL_BOARD / "design.yaml", yaml_path)
        self._copy_fixture(self.REAL_BOARD / "daughterboard.kicad_pcb", pcb_path)

        original_yaml_text = yaml_path.read_text()

        outcome = sync_positions(
            yaml_path, pcb_path, kicad_share=self.REAL_BOARD / "kicad_share",
        )

        assert outcome.changes == []
        assert outcome.missing_refs == []

        # U1's thermal-via pads were hand-edited on the real board, so its
        # geometry legitimately can't fit any candidate rotation; that's
        # the one and only expected warning.
        assert len(outcome.warnings) == 1
        assert "U1" in outcome.warnings[0]

        # The board's silkscreen references were dragged around by hand in
        # KiCad, so sync records those (and only those) as label placements;
        # the YAML otherwise stays as it was, and a second sync is a no-op.
        assert outcome.label_changes
        assert all("label" in text for text in outcome.label_changes)
        synced_text = yaml_path.read_text()
        assert synced_text != original_yaml_text

        # Semantically, the only difference is the added `labels` mappings.
        from ruamel.yaml import YAML as _Y
        before = _Y(typ="safe").load(original_yaml_text)
        after = _Y(typ="safe").load(synced_text)
        n_labels = 0
        for sheet in after["sheets"].values():
            for comp in sheet.get("components") or []:
                if "labels" in comp["pcb"]:
                    n_labels += 1
                    del comp["pcb"]["labels"]
        assert n_labels == len({t.split(":")[0] for t in outcome.label_changes})
        assert after == before

        again = sync_positions(
            yaml_path, pcb_path, kicad_share=self.REAL_BOARD / "kicad_share",
        )
        assert again.changes == [] and again.label_changes == []
        assert yaml_path.read_text() == synced_text

    def test_sync_command_reports_no_position_changes_on_real_board(
        self, tmp_path, monkeypatch, capsys,
    ):
        yaml_path = tmp_path / "design.yaml"
        pcb_path = tmp_path / "daughterboard.kicad_pcb"
        self._copy_fixture(self.REAL_BOARD / "design.yaml", yaml_path)
        self._copy_fixture(self.REAL_BOARD / "daughterboard.kicad_pcb", pcb_path)
        monkeypatch.setenv("KICAD_SHARE", str(self.REAL_BOARD / "kicad_share"))

        exit_code = main(["sync", str(yaml_path)])
        assert exit_code == 0
        out = capsys.readouterr().out
        assert "no position changes" in out.lower()
