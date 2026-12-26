"""Sync PCB positions back into the design YAML.

Reads a .kicad_pcb file, compares footprint positions against the design
YAML, and updates the YAML in-place for any explicit components that moved.
Grid-derived components are skipped.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ruamel.yaml import YAML

from kicad_yaml import kicad_net_patch  # noqa: F401
from kicad_yaml import kicad_property_patch  # noqa: F401
from kicad_yaml.layout import resolve_rotation_for_layer
from kicad_yaml.libraries import LibraryError, LibraryResolver
from kicad_yaml.schema import Layer


@dataclass
class FootprintPosition:
    """Position data for a single footprint read from a .kicad_pcb."""

    x: float
    y: float
    angle: float    # stored KiCad angle (0 if rotation was baked)
    layer: str      # "F.Cu" or "B.Cu"
    # (pad number, local X, local Y) for every pad, exactly as kiutils
    # reports `pad.position` — i.e. relative to the footprint's own origin,
    # *before* `angle` (above) is applied. Used by `recover_rotation` to
    # compare board geometry against the library footprint.
    pads: List[Tuple[str, float, float]] = field(default_factory=list)
    # "Reference" / "Value" → (local X, local Y, absolute angle) of the
    # property text, straight from the file (same frame caveat as `pads`).
    labels: Dict[str, Tuple[float, float, float]] = field(default_factory=dict)


def read_pcb_positions(pcb_path: Path) -> Dict[str, FootprintPosition]:
    """Read all footprint positions from a .kicad_pcb file.

    Returns a dict mapping reference designator to FootprintPosition.
    Raises FileNotFoundError if the PCB file doesn't exist.
    """
    from kiutils.board import Board as KiBoard

    if not pcb_path.exists():
        raise FileNotFoundError(f"PCB file not found: {pcb_path}")

    board = KiBoard.from_file(str(pcb_path))
    positions: Dict[str, FootprintPosition] = {}
    for fp in board.footprints:
        ref = (fp.properties or {}).get("Reference")
        if ref is None:
            continue
        pos = fp.position
        pads: List[Tuple[str, float, float]] = []
        for pad in fp.pads or []:
            pad_pos = getattr(pad, "position", None)
            if pad_pos is None:
                continue
            pads.append((pad.number, pad_pos.X, pad_pos.Y))
        labels: Dict[str, Tuple[float, float, float]] = {}
        raw_props = getattr(fp, "_rawProperties", None) or {}
        for name in ("Reference", "Value"):
            item = raw_props.get(name)
            if not item or len(item) <= 3:
                continue
            for sub in item[3:]:
                if isinstance(sub, list) and len(sub) >= 3 and sub[0] == "at":
                    try:
                        labels[name] = (
                            float(sub[1]), float(sub[2]),
                            (float(sub[3]) % 360.0) if len(sub) > 3 else 0.0,
                        )
                    except (TypeError, ValueError):
                        pass
                    break
        positions[ref] = FootprintPosition(
            x=pos.X if pos else 0.0,
            y=pos.Y if pos else 0.0,
            angle=pos.angle if pos and pos.angle else 0.0,
            layer=fp.layer or "F.Cu",
            pads=pads,
            labels=labels,
        )
    return positions


# Tolerance for the geometry-based rotation fit, in mm. A candidate
# rotation is accepted only if every board pad lands within this distance
# of the correspondingly-numbered transformed library pad.
_GEOM_FIT_TOL_MM = 0.05
# Fits closer together than this count as equally good.
_GEOM_TIE_MM = 0.0005


def _rotate_point(x: float, y: float, angle_deg: float) -> Tuple[float, float]:
    """Rotate (x, y) by angle_deg using EXACTLY the same convention as
    ``pcb._bake_footprint_rotation.rotate_point``: a standard mathematical
    CCW rotation matrix,

        x' = x*cos(theta) - y*sin(theta)
        y' = x*sin(theta) + y*cos(theta)

    Reusing this exact formula (rather than re-deriving one) is what lets
    us treat a further-rotation-in-KiCad (the footprint's stored
    ``position.angle``) as just another application of the same rotation:
    KiCad composes rotations of a footprint's local frame the same way
    regardless of which layer the footprint sits on — front/back is a
    separate mirror operation, not a sign flip on this formula. The sign
    flip that *does* exist for back-layer parts lives one level up, in
    ``resolve_rotation_for_layer`` (it decides what stored angle a given
    user-facing CCW rotation should produce); this helper only ever
    rotates, it never decides the sign.
    """
    theta = math.radians(angle_deg)
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    return (x * cos_t - y * sin_t, x * sin_t + y * cos_t)


def _mirror_x_point(x: float, y: float) -> Tuple[float, float]:
    """X-mirror a point, matching ``pcb.flip_footprint_to_back``'s
    ``_mirror_x`` (position only; pad shape orientation doesn't matter for
    the position-distance comparison ``recover_rotation`` makes)."""
    return (-x, y)


def _library_pad_positions(fp) -> Dict[str, List[Tuple[float, float]]]:
    """Group a kiutils Footprint's pad local positions by pad number.

    A dict value, not a single position, because duplicate pad numbers
    exist on real footprints (e.g. SOT-223 has two pads numbered "2").
    """
    positions: Dict[str, List[Tuple[float, float]]] = {}
    for pad in fp.pads or []:
        pos = getattr(pad, "position", None)
        if pos is None:
            continue
        positions.setdefault(pad.number, []).append((pos.X, pos.Y))
    return positions


def _fit_bake_angle(
    lib_pads: Dict[str, List[Tuple[float, float]]],
    board_pads: List[Tuple[str, float, float]],
    is_back: bool,
) -> Optional[float]:
    """Least-squares bake angle taking the library pads onto the board pads.

    Only pads whose number is unique on both sides take part, because those
    are the only ones with a certain partner. Returns None when they carry no
    orientation information.
    """
    board_by_num: Dict[str, List[Tuple[float, float]]] = {}
    for num, x, y in board_pads:
        board_by_num.setdefault(num, []).append((x, y))
    dot = cross = 0.0
    for num, pts in lib_pads.items():
        matches = board_by_num.get(num, [])
        if len(pts) != 1 or len(matches) != 1:
            continue
        lx, ly = _mirror_x_point(*pts[0]) if is_back else pts[0]
        bx, by = matches[0]
        dot += lx * bx + ly * by
        cross += lx * by - ly * bx
    if math.hypot(dot, cross) < 1e-9:
        return None
    return math.degrees(math.atan2(cross, dot))


def recover_rotation(
    ref: str,
    board_pos: "FootprintPosition",
    yaml_rotation: float,
    library_footprint,
) -> Tuple[float, Optional[str]]:
    """Recover a footprint's total user-facing CCW rotation by comparing
    board pad geometry against the library footprint, at a handful of
    candidate rotations.

    This is idempotent by construction: given the same .kicad_pcb file, it
    always looks at the same pad positions and returns the same answer,
    regardless of how many times it's run or what value happens to already
    be in the YAML (that value is itself only used as one *candidate*, not
    as a base to add a delta to).

    Frame of reference: kiutils reports both a footprint's own
    ``position`` (global X/Y and a stored ``angle``) and each pad's
    ``position`` as coordinates *local* to the footprint, i.e. before the
    footprint's stored ``angle`` is applied. kicad-yaml's own build bakes
    the YAML rotation directly into those local pad coordinates and zeroes
    the stored angle (see ``pcb._bake_footprint_rotation``), so on a
    freshly-built board the stored angle is 0 and a pad's local position
    already reflects the full user rotation. If the user then rotates the
    footprint further in KiCad, KiCad does NOT touch the local pad
    coordinates — it only bumps the footprint's stored ``position.angle``.

    Critically, KiCad's file-format ``angle`` field composes with local
    pad coordinates using the OPPOSITE sign from kicad-yaml's own
    user-facing ``rotation:`` convention. This was verified directly
    against pcbnew (``pcbnew.LoadBoard`` + ``fp.Rotate()`` +
    ``pad.GetPosition()``), not just derived on paper: baking
    ``rotation: R`` on the front layer produces the exact same absolute
    pad geometry as loading a rotation-0 build into pcbnew and rotating it
    by ``-R`` (the file ends up storing ``(at x y -R)``, not ``+R``). So
    the pad's position in the footprint's *unrotated* local frame, right
    now, is ``pad.position`` rotated by the *negative* of
    ``board_pos.angle`` (using the exact same rotation formula the build
    uses to bake rotations in the first place — see ``_rotate_point`` —
    just with the angle negated). We call that a pad's "world" position
    (still relative to the footprint's origin, not the board origin — we
    only care about orientation here, not placement). Two real,
    independently pcbnew-cross-validated boards confirm this to
    sub-micron precision (see tests/fixtures/real_daughterboard and
    ``TestSyncRealDaughterboard``); an earlier version of this function
    used the un-negated stored angle here and silently recovered
    direction-sensitive rotations 180 degrees off on real, KiCad-GUI-
    rotated parts (e.g. 270 instead of 90).

    On the library side, we reproduce exactly what a build would bake in
    for a *candidate* total user rotation: mirror the local pad position
    across X if the footprint is on the back layer (matching
    ``pcb.flip_footprint_to_back``, which mirrors before baking), then
    rotate by ``resolve_rotation_for_layer(candidate, layer)`` (matching
    ``pcb._place_footprint``'s bake step exactly, sign included).

    The candidate whose transformed library pads land closest to the
    board's "world" pad positions (matched by pad number, nearest among
    same-numbered pads to handle duplicates like SOT-223's two "2" pads)
    is the recovered rotation, provided the fit is tight
    (< ``_GEOM_FIT_TOL_MM``). Footprints with no orientation information
    (a single pad, or every pad sitting at the footprint origin) can't be
    disambiguated this way and simply keep whatever rotation the YAML
    already had.

    Returns:
        (new_rotation, warning) — warning is None on a clean geometry fit
        (or a footprint with no orientation information). Otherwise it names
        ``ref`` and the YAML rotation is returned unchanged: a wrong guess
        here would put pads on the wrong nets at the next build.
    """
    layer = board_pos.layer
    stored_angle = board_pos.angle
    is_back = layer == "B.Cu"
    layer_enum = Layer.BACK if is_back else Layer.FRONT

    if library_footprint is None:
        return yaml_rotation, (
            f"{ref}: could not resolve its library footprint, so its "
            f"rotation was not checked; kept the YAML value"
        )

    lib_pads = _library_pad_positions(library_footprint)
    flat_lib_points = [pt for pts in lib_pads.values() for pt in pts]
    if len(flat_lib_points) <= 1 or all(
        abs(x) < _GEOM_FIT_TOL_MM and abs(y) < _GEOM_FIT_TOL_MM
        for x, y in flat_lib_points
    ):
        # Single-pad (e.g. a test point) or every pad at the footprint
        # origin: rotation is unobservable from geometry. Nothing to
        # recover — leave the YAML value exactly as it is.
        return yaml_rotation, None

    # Board pads, brought into the footprint's "world" frame (still
    # relative to the footprint's own origin) by applying the footprint's
    # stored angle to its local pad coordinates.
    #
    # THE SIGN HERE IS NEGATED RELATIVE TO THE NAIVE READING, AND THAT IS
    # DELIBERATE — verified against pcbnew directly (pcbnew.LoadBoard +
    # fp.Rotate(...) + pad.GetPosition()), not just derived on paper:
    # KiCad's file-format "angle" field composes with local pad
    # coordinates using the OPPOSITE sign from kicad-yaml's own
    # user-facing `rotation:` convention (the one `_bake_footprint_rotation`
    # bakes in). Concretely: baking `rotation: R` on the front layer
    # produces the exact same absolute pad geometry as loading a
    # rotation-0 build into pcbnew and calling fp.Rotate() by -R (i.e. the
    # *file* ends up with `(at x y -R)`), not +R. So to recover the
    # kicad-yaml rotation that reproduces a board's current geometry, a
    # pad's local (x, y) must be rotated by the *negative* of the
    # footprint's stored angle — not the stored angle directly. Two real,
    # independently pcbnew-cross-validated boards (see
    # tests/fixtures/real_daughterboard) confirm this to sub-micron
    # precision; an earlier version of this function used +stored_angle
    # and silently rotated real, KiCad-GUI-rotated parts 180 degrees off
    # for direction-sensitive angles (e.g. recovering 270 instead of 90).
    world_board_pads = [
        (num, *_rotate_point(x, y, -stored_angle)) for num, x, y in board_pos.pads
    ]

    # The YAML value goes first, and only a clearly better fit replaces it:
    # pads that share a number can fit several rotations equally well.
    candidates = [yaml_rotation % 360.0, 0.0, 90.0, 180.0, 270.0]
    fitted = _fit_bake_angle(lib_pads, world_board_pads, is_back)
    if fitted is not None:
        # resolve_rotation_for_layer is its own inverse.
        candidates.append(resolve_rotation_for_layer(fitted, layer_enum))

    best_candidate: Optional[float] = None
    best_error: Optional[float] = None
    for candidate in candidates:
        bake_angle = resolve_rotation_for_layer(candidate, layer_enum)
        transformed: Dict[str, List[Tuple[float, float]]] = {}
        for num, pts in lib_pads.items():
            out_pts = []
            for x, y in pts:
                if is_back:
                    x, y = _mirror_x_point(x, y)
                out_pts.append(_rotate_point(x, y, bake_angle))
            transformed[num] = out_pts

        error = 0.0
        fits = True
        for num, wx, wy in world_board_pads:
            lib_candidates = transformed.get(num)
            if not lib_candidates:
                fits = False
                break
            dist = min(math.hypot(wx - lx, wy - ly) for lx, ly in lib_candidates)
            error = max(error, dist)
        if not fits:
            continue

        if best_error is None or error < best_error - _GEOM_TIE_MM:
            best_error = error
            best_candidate = candidate

    if best_candidate is not None and best_error < _GEOM_FIT_TOL_MM:
        return best_candidate % 360.0, None

    fit_desc = f"{best_error:.3f} mm" if best_error is not None else "no candidate fit"
    return yaml_rotation, (
        f"{ref}: rotation could not be recovered from pad geometry "
        f"(best candidate off by {fit_desc}); kept the YAML value"
    )


@dataclass
class PositionChange:
    """Describes a single component's position/rotation change."""
    ref: str
    old_position: tuple
    new_position: tuple
    old_rotation: float
    new_rotation: float


@dataclass
class SyncOutcome:
    """Result of a sync operation."""
    changes: List[PositionChange]
    missing_refs: List[str]           # refs in YAML but not in PCB
    warnings: List[str] = field(default_factory=list)  # e.g. rotations left unchecked
    label_changes: List[str] = field(default_factory=list)  # human-readable label placement updates


# Tolerances for detecting meaningful changes
_POS_TOL = 0.001     # mm
_ROT_TOL = 0.1       # degrees
# Label placement: KiCad rounds text positions to 0.01 mm-ish on save and a
# label sitting within this of its library default is "not moved".
_LABEL_POS_TOL = 0.01  # mm
_LABEL_ROT_TOL = 0.5   # degrees


def _angle_close(a: float, b: float, tol: float = _LABEL_ROT_TOL) -> bool:
    d = (a - b + 180.0) % 360.0 - 180.0
    return abs(d) <= tol


def _angle_close_mod180(a: float, b: float, tol: float = _LABEL_ROT_TOL) -> bool:
    """Same glyph orientation, ignoring reading direction. KiCad keeps
    footprint fields upright by default, so 90 and 270 (or 0 and 180) render
    identically; kicad-yaml's baked text angle and KiCad's own rotate tool
    also legitimately differ by 180 for the same geometry."""
    d = (a - b + 90.0) % 180.0 - 90.0
    return abs(d) <= tol


def _sync_labels(
    ref: str,
    yaml_pcb,
    board_pos: "FootprintPosition",
    library_footprint,
    rotation_ccw: float,
) -> List[str]:
    """Reconcile ``pcb.labels`` for one component against the board.

    A label that sits where ``build`` would put it by default is not
    recorded (and any stale ``labels`` entry for it is removed); a label
    that has been moved or rotated in KiCad is written as a board-frame
    offset plus absolute angle so the next ``build`` reproduces it.
    Returns human-readable descriptions of what changed.
    """
    from ruamel.yaml.comments import CommentedMap, CommentedSeq
    from kicad_yaml.pcb import placed_label_positions

    layer = Layer.BACK if board_pos.layer == "B.Cu" else Layer.FRONT
    defaults = placed_label_positions(library_footprint, rotation_ccw, layer)
    stored_angle = board_pos.angle
    existing = yaml_pcb.get("labels")
    flow = bool(getattr(getattr(yaml_pcb, "fa", None), "flow_style", lambda: False)())
    messages: List[str] = []

    for name, key in (("Reference", "reference"), ("Value", "value")):
        if name not in board_pos.labels:
            continue
        lx, ly, la = board_pos.labels[name]
        wx, wy = _rotate_point(lx, ly, -stored_angle)
        wx, wy = _format_value(wx), _format_value(wy)
        wa = _format_rotation(la % 360.0)

        default = defaults.get(name)
        is_default = (
            default is not None
            and abs(wx - default[0]) <= _LABEL_POS_TOL
            and abs(wy - default[1]) <= _LABEL_POS_TOL
            and _angle_close_mod180(wa, default[2])
        )
        current = existing.get(key) if existing else None

        if is_default:
            if current is not None:
                del existing[key]
                messages.append(f"{ref}: {key} label back at library default")
            continue

        if current is not None:
            cur_off = current.get("offset") or (None, None)
            cur_rot = float(current.get("rotation", 0.0))
            try:
                unchanged = (
                    abs(float(cur_off[0]) - wx) <= _LABEL_POS_TOL
                    and abs(float(cur_off[1]) - wy) <= _LABEL_POS_TOL
                    and _angle_close(cur_rot, wa)
                )
            except (TypeError, ValueError, IndexError):
                unchanged = False
            if unchanged:
                continue

        entry = CommentedMap()
        offset = CommentedSeq([wx, wy])
        entry["offset"] = offset
        if wa != 0.0:
            entry["rotation"] = wa
        if flow:
            offset.fa.set_flow_style()
            entry.fa.set_flow_style()
        else:
            offset.fa.set_flow_style()
        if existing is None:
            existing = CommentedMap()
            if flow:
                existing.fa.set_flow_style()
            yaml_pcb["labels"] = existing
        existing[key] = entry
        rot_txt = f", rotation {wa}" if wa != 0.0 else ""
        messages.append(f"{ref}: {key} label -> offset [{wx}, {wy}]{rot_txt}")

    if existing is not None and len(existing) == 0 and "labels" in yaml_pcb:
        del yaml_pcb["labels"]
    return messages


def _format_value(v: float) -> float:
    """Round a position value to 3 decimal places.
    Return int-like floats cleanly (e.g. 25.0 not 25.000)."""
    rounded = round(v, 3)
    if rounded == int(rounded):
        return float(int(rounded))
    return rounded


def _format_rotation(v: float) -> float:
    """Round rotation to 1 decimal place."""
    rounded = round(v, 1)
    if rounded == int(rounded):
        return float(int(rounded))
    return rounded


def _build_footprint_lib_index(yaml_path: Path) -> Dict[str, str]:
    """Map ref -> "lib:name" footprint reference for every resolved
    component in the design, by running the same loader/layout machinery
    ``build`` uses. Used so geometry recovery compares against the exact
    footprint each component actually builds from.
    """
    from kicad_yaml.layout import expand_design
    from kicad_yaml.loader import load_design

    design = load_design(yaml_path)
    resolved = expand_design(design)
    return {rc.ref: rc.footprint_lib_name for rc in resolved}, design


def sync_positions(
    yaml_path: Path,
    pcb_path: Path,
    kicad_share: Optional[Path] = None,
) -> SyncOutcome:
    """Sync explicit component positions from a .kicad_pcb into design YAML.

    Reads the PCB, compares positions against the YAML, and updates the
    YAML in-place for any explicit components that moved. Grid-derived
    components are skipped.

    Rotation is recovered from board-vs-library pad geometry (see
    ``recover_rotation``) rather than trusted as a stored-angle delta, so
    that running ``sync`` more than once against the same .kicad_pcb
    (without an intervening ``build``) is idempotent instead of silently
    drifting.

    Args:
        yaml_path: Path to the design.yaml file.
        pcb_path: Path to the .kicad_pcb file.
        kicad_share: Optional explicit KiCad share directory, used to
            resolve library footprints for geometry-based rotation
            recovery. Defaults to the same auto-detection ``build`` uses
            (``KICAD_SHARE`` env var, then OS auto-detect).

    Returns:
        SyncOutcome with changes made, any missing refs, and any
        warnings for parts it could not check.
    """
    pcb_positions = read_pcb_positions(pcb_path)

    footprint_lib_by_ref: Dict[str, str] = {}
    libraries: Optional[LibraryResolver] = None
    try:
        footprint_lib_by_ref, design = _build_footprint_lib_index(yaml_path)
        libraries = LibraryResolver(
            kicad_share=kicad_share, extra_paths=design.library_paths,
        )
    except Exception:
        # Without the design or a KiCad install, positions still sync but
        # rotations can't be checked, so each one is kept with a warning.
        footprint_lib_by_ref = {}
        libraries = None

    # Load YAML with round-trip mode to preserve formatting.
    # indent() settings match the project convention (2-space mapping,
    # 4-space sequence with 2-offset dash) so the emitter doesn't
    # reformat untouched lines.
    rt_yaml = YAML(typ="rt")
    rt_yaml.preserve_quotes = True
    rt_yaml.indent(mapping=2, sequence=4, offset=2)
    doc = rt_yaml.load(yaml_path)

    changes: List[PositionChange] = []
    missing_refs: List[str] = []
    warnings: List[str] = []
    label_changes: List[str] = []

    for sheet_name, sheet_data in doc["sheets"].items():
        components = sheet_data.get("components")
        if not components:
            continue
        for comp in components:
            ref = str(comp["ref"])
            if ref not in pcb_positions:
                missing_refs.append(ref)
                continue

            pcb = pcb_positions[ref]
            yaml_pcb = comp["pcb"]
            yaml_pos = yaml_pcb["position"]
            old_x, old_y = float(yaml_pos[0]), float(yaml_pos[1])
            old_rot = float(yaml_pcb.get("rotation", 0.0))

            on_back = pcb.layer == "B.Cu"
            if on_back != (yaml_pcb.get("layer", "front") == "back"):
                warnings.append(
                    f"{ref}: on the {'back' if on_back else 'front'} layer of "
                    f"the board but not in the YAML; skipped (change "
                    f"`pcb.layer` in the YAML, then run `sync` again)"
                )
                continue

            library_footprint = None
            lib_name = footprint_lib_by_ref.get(ref)
            if libraries is not None and lib_name is not None:
                try:
                    library_footprint = libraries.footprint(lib_name)
                except LibraryError:
                    library_footprint = None

            new_rot, warning = recover_rotation(
                ref, pcb, old_rot, library_footprint,
            )
            if warning:
                warnings.append(warning)

            new_x = _format_value(pcb.x)
            new_y = _format_value(pcb.y)
            new_rot = _format_rotation(new_rot)

            pos_changed = (
                abs(new_x - old_x) > _POS_TOL
                or abs(new_y - old_y) > _POS_TOL
            )
            rot_changed = abs(new_rot - old_rot) > _ROT_TOL

            if pos_changed:
                yaml_pos[0] = new_x
                yaml_pos[1] = new_y

            if rot_changed:
                if new_rot == 0.0:
                    yaml_pcb.pop("rotation", None)
                else:
                    yaml_pcb["rotation"] = new_rot

            if pos_changed or rot_changed:
                changes.append(PositionChange(
                    ref=ref,
                    old_position=(old_x, old_y),
                    new_position=(new_x, new_y),
                    old_rotation=old_rot,
                    new_rotation=new_rot,
                ))

            # Silkscreen label placement (reference / value) — needs the
            # library footprint to know where the default would be.
            # An unconfirmed rotation puts that default in the wrong place.
            if library_footprint is not None and warning is None:
                label_changes.extend(
                    _sync_labels(ref, yaml_pcb, pcb, library_footprint, new_rot)
                )
            elif library_footprint is None and pcb.labels and lib_name is not None:
                warnings.append(
                    f"{ref}: library footprint {lib_name} not available; "
                    f"label placement not synced"
                )

    if changes or label_changes:
        rt_yaml.dump(doc, yaml_path)

    return SyncOutcome(
        changes=changes, missing_refs=missing_refs, warnings=warnings,
        label_changes=label_changes,
    )
