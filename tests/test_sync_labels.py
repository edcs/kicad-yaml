"""sync: reference/value label placement round-trips through pcb.labels."""

from pathlib import Path
import shutil

from ruamel.yaml import YAML

from kicad_yaml import build, kicad_property_patch  # noqa: F401
from kicad_yaml.sync import sync_positions
from kiutils.board import Board as KiBoard

FIXTURES = Path(__file__).parent / "fixtures"
FAKE_SHARE = FIXTURES / "fake_kicad_share"

_YAML = """\
project:
  name: lbl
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
        pcb: {position: [10, 10], rotation: 90}
        pin_nets: {"1": VCC, "2": GND}
      - ref: R2
        template: fr
        pcb: {position: [20, 10]}
        pin_nets: {"1": VCC, "2": GND}
"""


def _project(tmp_path) -> tuple[Path, Path]:
    yaml_path = tmp_path / "design.yaml"
    yaml_path.write_text(_YAML)
    result = build(yaml_path, kicad_share=FAKE_SHARE)
    assert result.success, result.errors
    return yaml_path, tmp_path / "lbl.kicad_pcb"


def _set_label_at(pcb_path: Path, ref: str, name: str, x, y, angle=None) -> None:
    """Simulate the user dragging/rotating a label in KiCad: rewrite the
    property's ``(at ...)`` and save the board."""
    board = KiBoard.from_file(str(pcb_path))
    fp = next(f for f in board.footprints if f.properties["Reference"] == ref)
    raw = fp._rawProperties[name]
    for i, sub in enumerate(raw):
        if isinstance(sub, list) and sub and sub[0] == "at":
            raw[i] = ["at", x, y] + ([angle] if angle is not None else [])
    board.to_file(str(pcb_path))


def _get_label_at(pcb_path: Path, ref: str, name: str):
    board = KiBoard.from_file(str(pcb_path))
    fp = next(f for f in board.footprints if f.properties["Reference"] == ref)
    at = next(s for s in fp._rawProperties[name][3:] if isinstance(s, list) and s[0] == "at")
    return (float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0)


def _labels(yaml_path: Path, ref: str):
    doc = YAML(typ="safe").load(yaml_path)
    comp = next(c for c in doc["sheets"]["main"]["components"] if c["ref"] == ref)
    return comp["pcb"].get("labels")


def test_fresh_build_syncs_no_labels(tmp_path):
    yaml_path, pcb_path = _project(tmp_path)
    outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    assert outcome.changes == []
    assert outcome.label_changes == []
    assert _labels(yaml_path, "R1") is None
    assert _labels(yaml_path, "R2") is None


def test_moved_reference_label_is_written_and_round_trips(tmp_path):
    yaml_path, pcb_path = _project(tmp_path)
    # R1 is rotated 90 so its library default is not at the raw library
    # offset — a moved label must still come back as a board-frame offset.
    _set_label_at(pcb_path, "R1", "Reference", 0.5, -3.25, 180)
    _set_label_at(pcb_path, "R2", "Value", 1.0, 2.5)

    outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    assert outcome.changes == []            # positions untouched
    assert len(outcome.label_changes) == 2
    assert _labels(yaml_path, "R1") == {"reference": {"offset": [0.5, -3.25], "rotation": 180.0}}
    assert _labels(yaml_path, "R2") == {"value": {"offset": [1.0, 2.5]}}

    # Idempotent: a second sync against the same board changes nothing.
    text_before = yaml_path.read_text()
    outcome2 = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    assert outcome2.changes == [] and outcome2.label_changes == []
    assert yaml_path.read_text() == text_before

    # A rebuild reproduces the user's placement exactly.
    result = build(yaml_path, kicad_share=FAKE_SHARE)
    assert result.success, result.errors
    assert _get_label_at(pcb_path, "R1", "Reference") == (0.5, -3.25, 180.0)
    assert _get_label_at(pcb_path, "R2", "Value") == (1.0, 2.5, 0.0)

    # And the YAML still lists positions/rotations untouched.
    doc = YAML(typ="safe").load(yaml_path)
    r1 = doc["sheets"]["main"]["components"][0]
    assert r1["pcb"]["position"] == [10, 10] and r1["pcb"]["rotation"] == 90


def test_label_returned_to_default_removes_key(tmp_path):
    yaml_path, pcb_path = _project(tmp_path)
    _set_label_at(pcb_path, "R2", "Reference", 3.0, 3.0)
    sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    assert _labels(yaml_path, "R2") == {"reference": {"offset": [3.0, 3.0]}}

    # FakeSMD's reference default is (0, -2, 0); put it back.
    _set_label_at(pcb_path, "R2", "Reference", 0, -2, 0)
    outcome = sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    assert len(outcome.label_changes) == 1
    assert _labels(yaml_path, "R2") is None


def test_label_offset_follows_unbaked_kicad_rotation(tmp_path):
    """If the user rotates a footprint in KiCad *and* moves its label, the
    stored footprint angle is non-zero and the label's file coordinates are
    in the rotated local frame. sync must still record a board-frame offset."""
    yaml_path, pcb_path = _project(tmp_path)
    board = KiBoard.from_file(str(pcb_path))
    fp = next(f for f in board.footprints if f.properties["Reference"] == "R2")
    fp.position.angle = -90.0           # what KiCad stores for a 90° CCW turn
    # KiCad's rotate tool leaves local text coordinates alone and bumps the
    # absolute text angle by the same amount (verified with pcbnew).
    for name in ("Reference", "Value"):
        raw = fp._rawProperties[name]
        for i, sub in enumerate(raw):
            if isinstance(sub, list) and sub and sub[0] == "at":
                if name == "Value":
                    raw[i] = ["at", sub[1], sub[2], 270]      # untouched by the user
                else:
                    # ...then the user drags the reference: local (2, 0) under
                    # stored angle -90 maps to the board frame with the same
                    # transform sync applies to pads: rotate by +90 → (0, 2)
                    raw[i] = ["at", 2.0, 0.0, 0]
    board.to_file(str(pcb_path))

    sync_positions(yaml_path, pcb_path, kicad_share=FAKE_SHARE)
    doc = YAML(typ="safe").load(yaml_path)
    r2 = next(c for c in doc["sheets"]["main"]["components"] if c["ref"] == "R2")
    assert r2["pcb"]["rotation"] == 90
    # Default for a 90° build would be (2, 0, 90); the user's label sits at
    # board offset (0, 2) with angle 0, so it is recorded. The untouched
    # value label matches the default (angle 270 ≡ 90 for upright text) and
    # is not.
    assert r2["pcb"]["labels"] == {"reference": {"offset": [0.0, 2.0]}}


def test_sync_survives_missing_library(tmp_path):
    yaml_path, pcb_path = _project(tmp_path)
    _set_label_at(pcb_path, "R2", "Reference", 3.0, 3.0)
    empty_share = tmp_path / "empty_share"
    (empty_share / "footprints").mkdir(parents=True)
    (empty_share / "symbols").mkdir(parents=True)
    outcome = sync_positions(yaml_path, pcb_path, kicad_share=empty_share)
    # No library → no way to know the default; labels are left alone and
    # the user gets a warning rather than a crash.
    assert _labels(yaml_path, "R2") is None
    assert outcome.warnings
