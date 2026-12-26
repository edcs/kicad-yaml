"""PCB file writer.  Given a Design + expanded ResolvedComponent list,
writes a valid KiCad 10 .kicad_pcb file."""

from __future__ import annotations

import copy
import math
import uuid
from pathlib import Path
from typing import Iterable, List, Optional

# Apply the KiCad 10 net-format patch on import so any Board.from_file
# we might do internally succeeds.
from kicad_yaml import kicad_net_patch  # noqa: F401
# Preserve footprint property position/layer/effects across the kiutils
# parse → write cycle; otherwise references drift off-board.
from kicad_yaml import kicad_property_patch  # noqa: F401

from kiutils.board import Board as KiBoard
from kiutils.footprint import Footprint
from kiutils.items.common import Effects, Font, Justify, Net, Position
from kiutils.items.fpitems import FpPoly
from kiutils.items.gritems import GrLine, GrText

from kicad_yaml.layout import (
    ResolvedComponent,
    ResolvedTrack,
    ResolvedVia,
    resolve_rotation_for_layer,
)
from kicad_yaml.libraries import LibraryResolver
from kicad_yaml.schema import BoardZone, Design, Layer, format_version_for
from kicad_yaml.topology import SheetTopology


EDGE_WIDTH_MM = 0.15


# Starts the id of every via this tool generates ("kyml" in ASCII), so the
# next build can drop them and keep the hand-placed ones.
_GENERATED_VIA_PREFIX = "6b796d6c"


def _generated_via_id() -> str:
    return _GENERATED_VIA_PREFIX + str(uuid.uuid4())[8:]


class ExistingBoardError(ValueError):
    """The board about to be overwritten can't be read, so its routing
    can't be carried over."""


def qualify_net_name(
    net_name: str,
    *,
    sheet_id: str,
    design: Design,
    topology: Optional[SheetTopology],
) -> str:
    """Return KiCad's hierarchical net name for ``net_name`` as it appears
    on ``sheet_id``.

    Rules:
      - Globals (``design.global_nets``) pass through unchanged.
      - For non-root sheets, if the net is exposed via the sheet's parent
        pin_map, the electrical net is the parent-side name; we recurse
        until we reach a sheet where the name is local.  The qualified
        form is ``/name`` when that terminal sheet is the root, and
        ``/path/to/sheet/name`` when it's a non-root sheet.
      - Unexposed locals get ``/sheet_path/name`` with the sheet's path.
    """
    if net_name in design.global_nets:
        return net_name
    if topology is None:
        # Flat case: treat everything as a root-local net with a leading slash.
        return f"/{net_name}"

    current_sheet = sheet_id
    current_net = net_name
    # Walk up the tree: while the net is exposed by this sheet's parent,
    # rename it to the parent-side name and move to the parent.
    while True:
        pin_map = topology.parent_pin_map(current_sheet)
        inverted = {child: parent for parent, child in pin_map.items()}
        if current_net in inverted:
            current_net = inverted[current_net]
            parent = topology.parent_of(current_sheet)
            if parent is None:
                break
            current_sheet = parent
            continue
        break

    if current_sheet == topology.root:
        return f"/{current_net}"
    # Non-root terminal sheet: prefix with the sheet path (skip root).
    path = "/".join(topology.sheet_path(current_sheet)[1:])
    return f"/{path}/{current_net}"


def _set_property_hidden(fp: Footprint, name: str, hidden: bool) -> None:
    """Toggle ``(hide yes)`` inside a footprint property's raw s-expression.

    kicad-yaml preserves each footprint property's full s-expr on
    ``fp._rawProperties`` (see ``kicad_property_patch``); the writer
    re-emits whatever is in there. This helper mutates that list so
    ``hide`` appears (or disappears) inside the emitted property block.
    """
    raw_map = getattr(fp, "_rawProperties", None)
    if not raw_map or name not in raw_map:
        return
    raw = raw_map[name]
    # Drop any existing ``hide`` token first so toggling is idempotent.
    raw_map[name] = [
        item for item in raw
        if not (
            (isinstance(item, list) and len(item) >= 1 and item[0] == "hide")
            or item == "hide"
        )
    ]
    if hidden:
        raw_map[name].append(["hide", "yes"])


def _set_property_layer(fp: Footprint, name: str, layer: str) -> None:
    """Change the layer of a footprint property's raw s-expression."""
    raw_map = getattr(fp, "_rawProperties", None)
    if not raw_map or name not in raw_map:
        return
    raw = raw_map[name]
    for i, item in enumerate(raw):
        if isinstance(item, list) and len(item) >= 2 and item[0] == "layer":
            raw[i] = ["layer", layer]
            return


def _set_property_at(fp: Footprint, name: str, x: float, y: float, angle: float) -> None:
    """Set the ``(at X Y ANGLE)`` of a footprint property's raw s-expression.

    Coordinates are in the footprint's local frame; because kicad-yaml bakes
    rotation into the footprint (stored angle 0), local == board offset.
    ``angle`` is the absolute text angle, as KiCad stores it.
    """
    raw_map = getattr(fp, "_rawProperties", None)
    if not raw_map or name not in raw_map:
        return
    raw = raw_map[name]
    new_at = ["at", round(float(x), 6), round(float(y), 6), round(float(angle) % 360.0, 6)]
    for i, item in enumerate(raw):
        if isinstance(item, list) and len(item) >= 1 and item[0] == "at":
            raw[i] = new_at
            return
    raw.insert(3, new_at)


def _set_property_font_size(fp: Footprint, name: str, size: tuple) -> None:
    """Set the font size inside a footprint property's raw s-expression.

    Finds the ``(effects (font (size W H) ...))`` subtree and replaces
    the width/height values.
    """
    raw_map = getattr(fp, "_rawProperties", None)
    if not raw_map or name not in raw_map:
        return
    raw = raw_map[name]
    for item in raw:
        if isinstance(item, list) and len(item) >= 2 and item[0] == "effects":
            for sub in item[1:]:
                if isinstance(sub, list) and len(sub) >= 2 and sub[0] == "font":
                    for part in sub[1:]:
                        if isinstance(part, list) and len(part) >= 3 and part[0] == "size":
                            part[1] = size[0]
                            part[2] = size[1]
                            return


def _expand_plane_assignments(design: "Design") -> list:
    """Synthesize a full-board BoardZone for each entry in ``board.plane_assignments``.

    A plane assignment declares that a specific copper layer should carry a
    single named net — typically VCC or GND on an inner layer of a 4-layer
    stackup. This expands to a rectangular zone covering the entire board.
    """
    from kicad_yaml.schema import BoardZone

    if not design.board.plane_assignments:
        return []
    width, height = design.board.size
    rect = [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)]
    return [
        BoardZone(
            net=net_name,
            layer=layer_name,
            polygon=rect,
            name=f"auto-plane-{layer_name}",
        )
        for layer_name, net_name in design.board.plane_assignments.items()
    ]


def _add_inner_copper_layers(board: KiBoard) -> None:
    """Insert ``In1.Cu`` and ``In2.Cu`` into a freshly-created 2-layer board
    to make it a 4-layer stackup.

    KiCad 10's canonical layer ordinals are: F.Cu=0, In1.Cu=1, In2.Cu=2,
    B.Cu=31. ``kiutils.board.Board.create_new`` only populates F.Cu (0) and
    B.Cu (31), so we insert the two inner copper layers between them.
    """
    from kiutils.items.brditems import LayerToken

    # Find B.Cu (ordinal 31) and insert In1/In2 just before it.
    b_cu_index = next(
        (i for i, layer in enumerate(board.layers) if layer.name == "B.Cu"),
        None,
    )
    if b_cu_index is None:
        raise RuntimeError("expected B.Cu in default board layers; kiutils defaults changed?")
    board.layers.insert(b_cu_index, LayerToken(ordinal=1, name="In1.Cu", type="signal"))
    board.layers.insert(b_cu_index + 1, LayerToken(ordinal=2, name="In2.Cu", type="signal"))


def write_pcb(
    design: Design,
    resolved: List[ResolvedComponent],
    net_order: List[str],
    output: Path,
    *,
    libraries: Optional[LibraryResolver] = None,
    topology: Optional[SheetTopology] = None,
    vias: Optional[List[ResolvedVia]] = None,
    tracks: Optional[List[ResolvedTrack]] = None,
) -> List[ResolvedVia]:
    """Write a full .kicad_pcb file from a design and its expanded parts.

    ``net_order`` is the canonical list of user nets; we assign consecutive
    net numbers starting at 1 (0 is reserved for "no net").

    Returns the list of vias that were *skipped* because their position
    would collide with a back-side pad.  Callers can surface these as
    build warnings so the user can patch the design by hand.
    """
    existing_tracks = _read_existing_tracks(output)

    board = KiBoard.create_new()
    board.version = format_version_for(design.project)
    if design.board.layers == 4:
        _add_inner_copper_layers(board)
    _set_outline(board, design)
    _add_board_texts(board, design)
    _set_net_table(board, net_order)

    net_index = {name: i + 1 for i, name in enumerate(net_order)}
    for zone_def in _expand_plane_assignments(design):
        board.zones.append(
            _board_zone_to_ki_zone(zone_def, net_index, design, topology)
        )
    for zone_def in design.board.zones:
        board.zones.append(
            _board_zone_to_ki_zone(zone_def, net_index, design, topology)
        )

    if (resolved or vias) and libraries is None:
        libraries = LibraryResolver()
    copper_layers = [l.name for l in board.layers if l.name.endswith(".Cu")]
    for rc in resolved:
        fp = _place_footprint(rc, libraries, net_order, design, topology)
        # kiutils serialises footprint zones with (net 0) which KiCad
        # misinterprets as board-level zones at raw local coords.  Extract
        # them, convert to absolute coordinates, and add as board zones.
        # If the component opts into ``suppress_keepouts``, drop any zones
        # that are rule areas (the ESP32 antenna keepout is the canonical
        # example) but keep ordinary copper zones.
        if fp.zones:
            for zone in fp.zones:
                if _is_keepout_zone(zone):
                    if rc.suppress_keepouts is True:
                        continue
                    if rc.suppress_keepouts == "fill_only":
                        _keepout_fill_only(zone)
                _zone_to_board_coords(
                    zone, fp.position, rc.pcb_layer, copper_layers)
                zone.tstamp = str(uuid.uuid4())
                board.zones.append(zone)
            fp.zones = []
        # kiutils writes library groups without an id, which KiCad rejects.
        fp.groups = []
        board.footprints.append(fp)

    # Compute every position the current vias_per_cell config could OCCUPY
    # (ignoring stride and back-side-pad conflicts) — so the sanitiser can
    # drop stale copies of auto-vias when the stride is changed.  If we
    # only matched the positions we're actually emitting this build, an
    # old, tighter stride's vias would persist as "preserved user vias".
    auto_via_positions: set = set()
    for _sheet_name, _sheet in design.sheets.items():
        for _grid in _sheet.grids:
            if not _grid.vias_per_cell:
                continue
            _cols, _rows = _grid.shape
            _px, _py = _grid.pitch
            _ox, _oy = _grid.origin
            for _r in range(1, _rows + 1):
                for _c in range(1, _cols + 1):
                    _cx = _ox + (_c - 1) * _px
                    _cy = _oy + (_r - 1) * _py
                    for _v in _grid.vias_per_cell:
                        _dx, _dy = _v.offset
                        if _grid.layer is Layer.BACK:
                            _dx = -_dx
                        auto_via_positions.add(
                            (round(_cx + _dx, 3), round(_cy + _dy, 3))
                        )

    # Explicit board.vias are regenerated every build too, so any preserved
    # copy at the same spot (e.g. a hand-placed via the YAML now owns, or an
    # older drill size) is dropped in favour of the YAML definition.
    for _bv in design.board.vias:
        auto_via_positions.add((round(_bv.position[0], 3), round(_bv.position[1], 3)))

    by_ref = {rc.ref: rc for rc in resolved}
    fresh_segments_by_track: list = []
    auto_track_net_nums = set()
    if tracks:
        for t in tracks:
            segs = _resolved_track_to_segments(
                t, by_ref, libraries, net_index, design, topology
            )
            fresh_segments_by_track.append(segs)
            # Record the net number this track lives on so we can drop any
            # stale preserved segments with the same net (old style, etc.)
            qualified = qualify_net_name(
                t.net, sheet_id=t.sheet_id,
                design=design, topology=topology,
            )
            n = net_index.get(qualified)
            if n is not None:
                auto_track_net_nums.add(n)

    if existing_tracks:
        board.traceItems = _sanitise_preserved_traceitems(
            existing_tracks, net_index, auto_via_positions, auto_track_net_nums
        )

    skipped_vias: List[ResolvedVia] = []
    if vias:
        keepouts = _back_side_pad_keepouts(resolved, libraries)
        for v in vias:
            via_clearance = v.size / 2.0 + 0.15
            if _point_in_any_keepout(v.position, via_clearance, keepouts):
                skipped_vias.append(v)
                continue
            ki_via = _resolved_via_to_ki_via(v, net_index, design, topology)
            if ki_via is not None:
                board.traceItems.append(ki_via)

    for segs in fresh_segments_by_track:
        for s in segs:
            board.traceItems.append(s)

    for ki_via in _board_vias_to_ki(design, net_index, topology):
        board.traceItems.append(ki_via)

    board.to_file(str(output))
    return skipped_vias


def _add_board_texts(board: KiBoard, design: Design) -> None:
    """Emit ``board.texts`` as free-standing ``gr_text`` items."""
    for t in design.board.texts:
        size = t.size or design.board.reference_font_size or (1.0, 1.0)
        mirror = t.mirror if t.mirror is not None else t.layer.startswith("B.")
        effects = Effects(
            font=Font(width=size[0], height=size[1], thickness=t.thickness),
            justify=Justify(horizontally=t.justify, mirror=mirror),
        )
        board.graphicItems.append(
            GrText(
                text=t.text,
                position=Position(
                    X=t.position[0], Y=t.position[1],
                    angle=(t.rotation % 360.0) if t.rotation else None,
                ),
                layer=t.layer,
                effects=effects,
                tstamp=str(uuid.uuid4()),
            )
        )


def _board_vias_to_ki(design: Design, net_index: dict, topology: Optional[SheetTopology]) -> list:
    """Construct kiutils Vias for every ``board.vias`` entry. Nets resolve
    relative to the root sheet, like ``board.zones``."""
    if not design.board.vias:
        return []
    try:
        from kiutils.items.brditems import Via as KiVia
    except Exception:
        return []
    out = []
    for bv in design.board.vias:
        qualified = qualify_net_name(
            bv.net, sheet_id="main", design=design, topology=topology,
        )
        out.append(KiVia(
            position=Position(X=bv.position[0], Y=bv.position[1]),
            size=bv.size,
            drill=bv.drill,
            layers=["F.Cu", "B.Cu"],
            net=net_index.get(qualified, 0),
            tstamp=_generated_via_id(),
        ))
    return out


def placed_label_positions(template_fp: Footprint, rotation_ccw: float, layer: Layer) -> dict:
    """Where a footprint's Reference/Value labels land when ``build`` places
    the library footprint ``template_fp`` with the given user rotation and
    layer, before any ``pcb.labels`` override: ``{name: (x, y, angle)}`` in
    the footprint's (baked, so board-aligned) local frame with absolute text
    angle. ``sync`` compares the board against this to decide whether a
    label has been moved by hand.
    """
    fp = copy.deepcopy(template_fp)
    angle = resolve_rotation_for_layer(rotation_ccw, layer)
    if layer is Layer.BACK:
        flip_footprint_to_back(fp)
    if angle:
        _bake_footprint_rotation(fp, angle)
    out: dict = {}
    raw = getattr(fp, "_rawProperties", None) or {}
    for name, item in raw.items():
        for sub in item[3:] if len(item) > 3 else []:
            if isinstance(sub, list) and len(sub) >= 3 and sub[0] == "at":
                try:
                    out[name] = (
                        float(sub[1]),
                        float(sub[2]),
                        (float(sub[3]) % 360.0) if len(sub) > 3 else 0.0,
                    )
                except (TypeError, ValueError):
                    pass
                break
    return out


def _read_existing_tracks(output: Path) -> list:
    """Return all trace items (segments, arcs, vias) from an existing PCB file.

    Called before the file is overwritten so that manually routed traces
    survive a rebuild.  Net numbers only mean something next to the old
    file's own net table, so each item's net is returned by name.  Returns
    an empty list if the file does not exist, and raises
    ``ExistingBoardError`` if it can't be read.
    """
    if not output.exists():
        return []
    try:
        old_board = KiBoard.from_file(str(output))
    except Exception as e:
        raise ExistingBoardError(
            f"could not read the existing {output} ({type(e).__name__}: {e}); "
            f"building would lose its routing. Repair the file, or move it "
            f"away to start from an unrouted board."
        ) from e
    names = {net.number: net.name for net in old_board.nets}
    items = list(old_board.traceItems or [])
    for item in items:
        if isinstance(getattr(item, "net", None), int):
            item.net = names.get(item.net, "")
    return items


def _set_outline(board: KiBoard, design: Design) -> None:
    w, h = design.board.size
    corners = [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h), (0.0, 0.0)]
    for (x1, y1), (x2, y2) in zip(corners, corners[1:]):
        board.graphicItems.append(
            GrLine(
                start=Position(X=x1, Y=y1),
                end=Position(X=x2, Y=y2),
                layer="Edge.Cuts",
                width=EDGE_WIDTH_MM,
                tstamp=str(uuid.uuid4()),
            )
        )


def _set_net_table(board: KiBoard, net_order: Iterable[str]) -> None:
    board.nets = [Net(number=0, name="")]
    for i, name in enumerate(net_order, start=1):
        board.nets.append(Net(number=i, name=name))


def _place_footprint(
    rc: ResolvedComponent,
    libraries: LibraryResolver,
    net_order: List[str],
    design: Design,
    topology: Optional[SheetTopology],
) -> Footprint:
    template = libraries.footprint(rc.footprint_lib_name)
    fp = copy.deepcopy(template)
    angle = resolve_rotation_for_layer(rc.pcb_rotation, rc.pcb_layer)
    fp.position = Position(X=rc.pcb_position[0], Y=rc.pcb_position[1], angle=angle)
    if rc.pcb_layer is Layer.BACK:
        flip_footprint_to_back(fp)
    # KiCad 10 has an inconsistency where certain SMD pad types
    # (notably roundrect) don't pick up the footprint's stored rotation
    # when placed on the back layer.  Side-step the issue by pre-applying
    # the rotation ourselves — rotate pad/graphic coordinates around the
    # footprint origin, set pad angles explicitly, and zero the
    # footprint's stored angle so nothing double-rotates.
    if angle:
        _bake_footprint_rotation(fp, angle)
        fp.position.angle = 0.0
    # Explicit label placement (from design.yaml / written back by sync)
    # overrides the rotated library default. Offsets are board-frame.
    for prop_name, key in (("Reference", "reference"), ("Value", "value")):
        placement = rc.pcb_labels.get(key)
        if placement is not None:
            _set_property_at(fp, prop_name, placement.offset[0], placement.offset[1], placement.rotation)
    if fp.properties is None:
        fp.properties = {}
    fp.properties["Reference"] = rc.ref
    fp.properties["Value"] = rc.value

    # Honor board-level silkscreen visibility flags. KiCad 10 stores
    # reference/value as footprint ``(property ...)`` blocks; the hide marker
    # is a nested ``(hide yes)`` token. We edit the raw s-expr preserved by
    # kicad_property_patch so the writer emits it.
    _set_property_hidden(fp, "Reference", design.board.hide_references)
    if rc.show_value is not None:
        _set_property_hidden(fp, "Value", not rc.show_value)
        if rc.show_value:
            # Move value to silkscreen so it's visible on the board
            silk = "B.SilkS" if rc.pcb_layer is Layer.BACK else "F.SilkS"
            _set_property_layer(fp, "Value", silk)
    else:
        _set_property_hidden(fp, "Value", design.board.hide_values)
    if design.board.reference_font_size is not None:
        _set_property_font_size(fp, "Reference", design.board.reference_font_size)
        if rc.show_value:
            _set_property_font_size(fp, "Value", design.board.reference_font_size)
    if design.board.hide_user_text:
        for item in fp.graphicItems or []:
            if getattr(item, "type", None) == "user" and hasattr(item, "hide"):
                item.hide = True

    net_index = {name: i + 1 for i, name in enumerate(net_order)}
    for pad in fp.pads:
        if pad.number in rc.pin_nets:
            raw_name = rc.pin_nets[pad.number]
            qualified = qualify_net_name(
                raw_name,
                sheet_id=rc.sheet_id,
                design=design,
                topology=topology,
            )
            if qualified not in net_index:
                continue   # defensive — net_order should already contain it
            pad.net = Net(number=net_index[qualified], name=qualified)
    if hasattr(fp, "tstamp"):
        fp.tstamp = str(uuid.uuid4())
    return fp


def _zone_to_board_coords(
    zone, fp_pos: Position, layer: Layer, copper_layers: List[str],
) -> None:
    """Convert a placed footprint's zone to board-level coordinates.

    ``flip_footprint_to_back`` and ``_bake_footprint_rotation`` have already
    mirrored and rotated the outline, so only the offset and the layer names
    are left to apply. A board zone must name its layers, so the wildcards a
    footprint may use are expanded to ``copper_layers``.
    """
    names: List[str] = []
    for name in zone.layers:
        if name == "*.Cu":
            names.extend(copper_layers)
        elif name == "F&B.Cu":
            names.extend(["F.Cu", "B.Cu"])
        else:
            names.append(_flip_layer(name) if layer is Layer.BACK else name)
    zone.layers = names
    for poly in zone.polygons or []:
        for pt in poly.coordinates or []:
            pt.X += fp_pos.X
            pt.Y += fp_pos.Y


def _flip_layer(layer: str) -> str:
    if layer and layer.startswith("F."):
        return "B." + layer[2:]
    if layer and layer.startswith("B."):
        return "F." + layer[2:]
    return layer


def _board_zone_to_ki_zone(
    zone_def: BoardZone,
    net_index: dict,
    design: Design,
    topology: Optional[SheetTopology],
):
    """Convert a schema BoardZone to a kiutils Zone for the board."""
    from kiutils.items.zones import Zone as KiZone
    from kiutils.items.zones import ZonePolygon as KiZonePolygon
    from kiutils.items.zones import FillSettings, Hatch

    qualified = qualify_net_name(
        zone_def.net,
        sheet_id="main",
        design=design,
        topology=topology,
    )
    net_num = net_index.get(qualified, 0)
    net_name = qualified if net_num else zone_def.net

    coords = [Position(X=x, Y=y) for x, y in zone_def.polygon]
    ki_poly = KiZonePolygon(coordinates=coords)

    return KiZone(
        net=net_num,
        netName=net_name,
        layers=[zone_def.layer],
        tstamp=str(uuid.uuid4()),
        name=zone_def.name,
        priority=zone_def.priority or None,
        clearance=zone_def.clearance,
        minThickness=zone_def.min_thickness,
        hatch=Hatch(style="edge", pitch=0.508),
        fillSettings=FillSettings(
            yes=False,
            thermalGap=zone_def.clearance,
            thermalBridgeWidth=0.5,
        ),
        polygons=[ki_poly],
        filledPolygons=[],
    )


def _sanitise_preserved_traceitems(
    items: list,
    net_index: dict,
    auto_via_positions: set,
    auto_track_net_nums: set,
) -> list:
    """Clean up trace items read from an existing .kicad_pcb for re-write.

    - Skip any via whose id marks it as generated by an earlier build.
    - Skip any via whose position matches an auto-generated stitching via's
      target position (within 0.001 mm).  Those are stale copies that the
      current build is about to regenerate.
    - Drop any segment on a net that ``tracks_per_cell`` owns.  Those
      nets are regenerated on every build, so preserved segments would
      accumulate stale copies (and switching ``style`` would leave the
      old shape alongside the new one).
    - Coerce each item's ``net`` field to the integer index of the current
      net table.  KiCad 10 sometimes writes ``(net "NAME")`` short-form;
      kiutils parses it as a string, and writing that back as an unquoted
      symbol corrupts the file if the name contains ``/`` or other
      characters.  Look the name up in the freshly built net table and
      store the int.
    - Fill in any empty ``tstamp`` with a fresh UUID.  kiutils' writer
      happily emits ``(tstamp )`` with no value when the field is blank,
      which KiCad 10 rejects.
    - Strip the bare ``(free)`` token from vias — KiCad 10 expects either
      ``(free yes)`` or the token omitted; the default kiutils output is
      a bare ``(free)`` which parses as unterminated.
    """
    out = []
    for item in items:
        type_name = type(item).__name__

        # Drop auto-regenerated vias
        if type_name == "Via" and getattr(item, "position", None) is not None:
            key = (round(item.position.X, 3), round(item.position.Y, 3))
            generated = str(item.tstamp or "").startswith(_GENERATED_VIA_PREFIX)
            if generated or key in auto_via_positions:
                continue

        # Drop auto-regenerated segments, matched by net ownership
        if type_name == "Segment":
            net_val = getattr(item, "net", None)
            # normalise string-net first so the membership test works
            if isinstance(net_val, str):
                net_val = net_index.get(net_val)
                if net_val is not None:
                    item.net = net_val
            if net_val in auto_track_net_nums:
                continue

        # Normalise .net from string → int where possible
        net_attr = getattr(item, "net", None)
        if isinstance(net_attr, str):
            item.net = net_index.get(net_attr, 0)

        # Fresh tstamp if blank
        ts = getattr(item, "tstamp", None)
        if ts is None or (isinstance(ts, str) and not ts.strip()):
            try:
                item.tstamp = str(uuid.uuid4())
            except AttributeError:
                pass

        # Strip malformed ``free`` token on vias
        if type_name == "Via" and hasattr(item, "free"):
            try:
                item.free = None
            except AttributeError:
                pass

        out.append(item)
    return out


def _keepout_fill_only(zone) -> None:
    """Relax a keepout zone to only block copper pour, allowing tracks and vias."""
    ks = getattr(zone, "keepoutSettings", None)
    if ks is None:
        return
    ks.tracks = "allowed"
    ks.vias = "allowed"
    ks.copperpour = "not_allowed"


def _is_keepout_zone(zone) -> bool:
    """True if the zone is a KiCad rule area (keepout), not a copper fill.

    kiutils models this via the ``keepoutSettings`` attribute: present on
    keepout zones, ``None`` on regular filled zones.
    """
    return getattr(zone, "keepoutSettings", None) is not None


def _back_side_pad_keepouts(
    resolved: List[ResolvedComponent],
    libraries: Optional[LibraryResolver],
) -> List[tuple]:
    """Return axis-aligned keepout rectangles (xmin, ymin, xmax, ymax) in
    board coordinates around every pad on every back-side component.

    Used to reject stitching vias that would punch through a back-side
    component's pad.  A conservative bounding box per pad + a small
    clearance envelope is enough — via diameters and pad sizes are both
    small relative to the cell pitch.
    """
    if not libraries:
        return []
    rects: List[tuple] = []
    for rc in resolved:
        if rc.pcb_layer is not Layer.BACK:
            continue
        try:
            template = libraries.footprint(rc.footprint_lib_name)
        except Exception:
            continue
        fx, fy = rc.pcb_position
        # Same transform kiutils applies when placing the footprint: for
        # back-layer parts the footprint is X-mirrored and rotated by the
        # KiCad-internal angle (resolve_rotation_for_layer converts the
        # user-facing CCW-from-outside angle).
        stored_angle = resolve_rotation_for_layer(rc.pcb_rotation, rc.pcb_layer)
        theta = math.radians(stored_angle)
        cos_a, sin_a = math.cos(theta), math.sin(theta)
        for pad in (template.pads or []):
            if pad.position is None:
                continue
            lx, ly = pad.position.X, pad.position.Y
            if rc.pcb_layer is Layer.BACK:
                lx = -lx
            rx = lx * cos_a - ly * sin_a
            ry = lx * sin_a + ly * cos_a
            ax, ay = fx + rx, fy + ry
            size = getattr(pad, "size", None)
            if size is None:
                half = 0.4   # sensible fallback for fluff pads
            else:
                sx = getattr(size, "X", None)
                sy = getattr(size, "Y", None)
                if sx is None or sy is None:
                    try:
                        sx, sy = size[0], size[1]
                    except Exception:
                        sx = sy = 0.8
                # Rotation of the pad itself — use the diagonal as a
                # conservative enclosing radius rather than solving the
                # rotated AABB exactly.
                half = math.hypot(float(sx), float(sy)) / 2.0
            rects.append((ax - half, ay - half, ax + half, ay + half))
    return rects


def _point_in_any_keepout(
    pt: tuple,
    radius: float,
    rects: List[tuple],
) -> bool:
    x, y = pt
    for xmin, ymin, xmax, ymax in rects:
        if (xmin - radius) <= x <= (xmax + radius) and \
           (ymin - radius) <= y <= (ymax + radius):
            return True
    return False


def _pad_absolute_position(rc: ResolvedComponent, pad_number: str,
                           libraries: LibraryResolver):
    """Resolve the board-coordinate centre of a specific pad on a placed
    component.  Returns ``None`` if the footprint or pad can't be found."""
    if libraries is None:
        return None
    try:
        template = libraries.footprint(rc.footprint_lib_name)
    except Exception:
        return None
    for pad in (template.pads or []):
        if str(getattr(pad, "number", "")) != str(pad_number):
            continue
        if pad.position is None:
            return None
        lx, ly = pad.position.X, pad.position.Y
        if rc.pcb_layer is Layer.BACK:
            lx = -lx
        stored_angle = resolve_rotation_for_layer(rc.pcb_rotation, rc.pcb_layer)
        theta = math.radians(stored_angle)
        rx = lx * math.cos(theta) - ly * math.sin(theta)
        ry = lx * math.sin(theta) + ly * math.cos(theta)
        return (rc.pcb_position[0] + rx, rc.pcb_position[1] + ry)
    return None


def _track_path_points(
    start: tuple, end: tuple, style: str,
    corridor_offset: tuple = (0.0, 0.0),
) -> List[tuple]:
    """Return the ordered list of corner points for a track between two
    pads.  For a path of N points, the caller emits N-1 segments chained
    through them.

    45-style tracks form a Z with 45° chamfers: diagonal off the start
    pad → straight middle run → diagonal into the end pad.  The straight
    middle sits at the midpoint of the dominant axis by default; a
    ``corridor_offset`` pushes it off that midpoint so the middle run
    can clear a row (or column) of pads instead of cutting through them.
    The two diagonals can have different lengths, each sized so the
    middle + both diagonals still add up to the total span.
    """
    sx, sy = start
    ex, ey = end
    dx, dy = ex - sx, ey - sy
    adx, ady = abs(dx), abs(dy)

    if adx < 1e-6 or ady < 1e-6 or style == "direct":
        return [start, end]

    if style != "45":
        return [start, end]

    sign_x = 1 if dx >= 0 else -1
    sign_y = 1 if dy >= 0 else -1
    off_x, off_y = corridor_offset

    if adx >= ady:
        # Horizontal-dominant: horizontal middle, corridor_y shifts it
        # perpendicular to the dominant axis.
        corridor_y = (sy + ey) / 2.0 + off_y
        d1 = abs(corridor_y - sy)     # chamfer leaving start pad
        d2 = abs(corridor_y - ey)     # chamfer entering end pad
        if d1 + d2 > adx + 1e-6:
            # Offset too large — chamfers would overlap.  Fall back to
            # the no-offset Z so we still emit a valid shape.
            corridor_y = (sy + ey) / 2.0
            d1 = ady / 2.0
            d2 = ady / 2.0
        p1 = (sx + sign_x * d1, corridor_y)
        p2 = (ex - sign_x * d2, corridor_y)
    else:
        # Vertical-dominant: vertical middle, corridor_x shifts it.
        corridor_x = (sx + ex) / 2.0 + off_x
        d1 = abs(corridor_x - sx)
        d2 = abs(corridor_x - ex)
        if d1 + d2 > ady + 1e-6:
            corridor_x = (sx + ex) / 2.0
            d1 = adx / 2.0
            d2 = adx / 2.0
        p1 = (corridor_x, sy + sign_y * d1)
        p2 = (corridor_x, ey - sign_y * d2)

    if abs(p1[0] - p2[0]) < 1e-6 and abs(p1[1] - p2[1]) < 1e-6:
        return [start, p1, end]
    return [start, p1, p2, end]


def _resolved_track_to_segments(
    t: ResolvedTrack,
    by_ref: dict,
    libraries: Optional[LibraryResolver],
    net_index: dict,
    design: Design,
    topology: Optional[SheetTopology],
) -> list:
    """Build one or more kiutils Segments from a ResolvedTrack.  Returns
    an empty list if either endpoint can't be resolved (missing ref or
    pad)."""
    try:
        from kiutils.items.brditems import Segment as KiSegment
    except Exception:
        return []

    src = by_ref.get(t.from_ref)
    dst = by_ref.get(t.to_ref)
    if src is None or dst is None:
        return []

    start = _pad_absolute_position(src, t.from_pad, libraries)
    end = _pad_absolute_position(dst, t.to_pad, libraries)
    if start is None or end is None:
        return []

    qualified = qualify_net_name(
        t.net, sheet_id=t.sheet_id, design=design, topology=topology
    )
    net_num = net_index.get(qualified, 0)

    points = _track_path_points(start, end, t.style, t.corridor_offset)
    segments = []
    for a, b in zip(points, points[1:]):
        segments.append(KiSegment(
            start=Position(X=a[0], Y=a[1]),
            end=Position(X=b[0], Y=b[1]),
            width=t.width,
            layer=t.layer,
            net=net_num,
            tstamp=str(uuid.uuid4()),
        ))
    return segments


def _resolved_via_to_ki_via(
    v: ResolvedVia,
    net_index: dict,
    design: Design,
    topology: Optional[SheetTopology],
):
    """Construct a kiutils Via for a single ResolvedVia."""
    try:
        from kiutils.items.brditems import Via as KiVia
    except Exception:
        return None
    qualified = qualify_net_name(
        v.net,
        sheet_id=v.sheet_id,
        design=design,
        topology=topology,
    )
    net_num = net_index.get(qualified, 0)
    ki_via = KiVia(
        position=Position(X=v.position[0], Y=v.position[1]),
        size=v.size,
        drill=v.drill,
        layers=["F.Cu", "B.Cu"],
        net=net_num,
        tstamp=_generated_via_id(),
    )
    return ki_via


def _bake_footprint_rotation(fp: Footprint, angle_deg: float) -> None:
    """Pre-apply a rotation to every sub-item in a footprint so the
    ``footprint.at`` angle can be reset to 0.

    Works around KiCad's inconsistent rendering of rotated SMD roundrect
    pads on the back layer: pad *positions* follow the footprint's stored
    rotation, but pad *shape orientations* sometimes don't — resulting in
    rotated coordinates with un-rotated pad rectangles that overlap each
    other.  Baking the rotation removes the ambiguity.

    ``rotate_point`` turns points clockwise on screen, because KiCad's Y axis
    points down, while KiCad's own angles count counter-clockwise.  Item
    angles therefore go down by ``angle_deg``, not up.
    """
    theta = math.radians(angle_deg)
    cos_t, sin_t = math.cos(theta), math.sin(theta)

    def rotate_point(p):
        if p is None:
            return
        x, y = p.X, p.Y
        # 6 decimals = 1 nm precision, kills float-formatting noise
        p.X = round(x * cos_t - y * sin_t, 6)
        p.Y = round(x * sin_t + y * cos_t, 6)

    def bump_angle(p):
        if p is None:
            return
        current = p.angle if p.angle is not None else 0.0
        p.angle = (current - angle_deg) % 360.0

    for pad in fp.pads or []:
        rotate_point(getattr(pad, "position", None))
        bump_angle(getattr(pad, "position", None))

    if angle_deg % 90.0:
        # An fp_rect is stored as two corners and is always axis-aligned.
        fp.graphicItems = [
            _rect_to_poly(g) if type(g).__name__ == "FpRect" else g
            for g in fp.graphicItems or []
        ]

    for g in fp.graphicItems or []:
        for attr in ("position", "start", "end", "mid", "center"):
            rotate_point(getattr(g, attr, None))
        pts = getattr(g, "coordinates", None)
        if pts is not None:
            for pt in pts:
                rotate_point(pt)
        # Rotate text orientation alongside its anchor
        if type(g).__name__ in ("FpText", "FpTextBox"):
            bump_angle(getattr(g, "position", None))

    for zone in fp.zones or []:
        for poly in (zone.polygons or []):
            for pt in (poly.coordinates or []):
                rotate_point(pt)

    # Properties are preserved by kicad_property_patch as raw s-expr lists;
    # rotate their (at X Y angle) entries so silkscreen text stays with the
    # footprint.
    raw = getattr(fp, "_rawProperties", None)
    if raw:
        for name, item in raw.items():
            if len(item) <= 3:
                continue
            for i, sub in enumerate(item[3:], start=3):
                if not isinstance(sub, list) or len(sub) < 3 or sub[0] != "at":
                    continue
                try:
                    x, y = float(sub[1]), float(sub[2])
                except (TypeError, ValueError):
                    continue
                sub[1] = round(x * cos_t - y * sin_t, 6)
                sub[2] = round(x * sin_t + y * cos_t, 6)
                # Bump angle too if present
                if len(sub) >= 4:
                    try:
                        cur = float(sub[3])
                        sub[3] = (cur - angle_deg) % 360.0
                    except (TypeError, ValueError):
                        pass


def _rect_to_poly(rect) -> FpPoly:
    x1, y1, x2, y2 = rect.start.X, rect.start.Y, rect.end.X, rect.end.Y
    return FpPoly(
        layer=rect.layer,
        coordinates=[Position(x1, y1), Position(x2, y1),
                     Position(x2, y2), Position(x1, y2)],
        width=rect.width, stroke=rect.stroke, fill=rect.fill,
        locked=rect.locked, tstamp=rect.tstamp,
    )


_MIRRORED_CORNER = {
    "top_left": "top_right", "top_right": "top_left",
    "bottom_left": "bottom_right", "bottom_right": "bottom_left",
}


def _mirror_item_points(item) -> None:
    """X-mirror every point of a graphic item or custom-pad primitive."""
    for attr in ("position", "start", "end", "mid", "center"):
        _mirror_x(getattr(item, attr, None))
    for pt in getattr(item, "coordinates", None) or []:
        _mirror_x(pt)


def flip_footprint_to_back(fp: Footprint) -> None:
    """Mirror across the Y-axis (X-flip) and remap F.* → B.* on every
    sub-item.  Matches KiCad's native "flip to back" (F key) behaviour.

    Without the X-mirror, a back-layer chip's pads end up at the wrong
    physical location: the schematic-defined nets reach the chip's
    mirror-image pin instead of the intended pin.  Symptom is silent and
    catastrophic — every IC on the back layer ends up miswired.
    """
    fp.layer = _flip_layer(fp.layer)
    for pad in fp.pads:
        pad.layers = [_flip_layer(l) for l in pad.layers]
        _mirror_x(getattr(pad, "position", None))
        pad.chamfer = [_MIRRORED_CORNER.get(c, c) for c in pad.chamfer or []]
        if pad.drill is not None:
            _mirror_x(pad.drill.offset)
        for primitive in pad.customPadPrimitives or []:
            _mirror_item_points(primitive)
    for g in fp.graphicItems or []:
        if hasattr(g, "layer") and g.layer:
            g.layer = _flip_layer(g.layer)
        _mirror_item_points(g)
        if type(g).__name__ == "FpText" and getattr(g, "effects", None):
            justify = g.effects.justify
            if justify is not None:
                justify.mirror = True
    for zone in fp.zones or []:
        for poly in (zone.polygons or []):
            for pt in (poly.coordinates or []):
                _mirror_x(pt)
    # Property raw s-exprs are preserved by kicad_property_patch; flip any
    # layer entries inside so silkscreen/fab references move to the back,
    # add (justify mirror) to their effects so the text reads right when
    # viewed from the back of the board (DRC otherwise raises
    # "nonmirrored_text_on_back_layer"), and X-mirror any (at X Y ...)
    # so the silkscreen label tracks the flipped footprint.
    raw = getattr(fp, "_rawProperties", None)
    if raw:
        for name, item in raw.items():
            for sub in item[3:] if len(item) > 3 else []:
                if not isinstance(sub, list) or len(sub) < 1:
                    continue
                if sub[0] == "layer" and len(sub) >= 2:
                    sub[1] = _flip_layer(sub[1])
                elif sub[0] == "effects":
                    _ensure_text_mirrored(sub)
                elif sub[0] == "at" and len(sub) >= 3:
                    try:
                        sub[1] = round(-float(sub[1]), 6)
                    except (TypeError, ValueError):
                        pass


def _mirror_x(p) -> None:
    """In-place X-mirror of a Position or point object (negates `X`)."""
    if p is None:
        return
    p.X = -p.X
    # Angles describe rotation of the sub-item's geometry. After a Y-axis
    # mirror the sense of rotation reverses, so a θ-CCW pad becomes θ-CW
    # which we store as (-θ mod 360). Symmetric pad shapes (most rects)
    # don't care, but baked-in rotations and asymmetric chamfered roundrects
    # do — keep them consistent so a later _bake_footprint_rotation applies
    # the user's intended angle in the mirrored frame.
    angle = getattr(p, "angle", None)
    if angle is not None:
        p.angle = (-float(angle)) % 360.0


def _ensure_text_mirrored(effects_expr: list) -> None:
    """Make sure the given ``(effects ...)`` s-expr includes
    ``(justify mirror)`` — appending to an existing ``(justify ...)`` if
    there is one, or adding a new ``(justify mirror)`` entry if not."""
    for i, sub in enumerate(effects_expr[1:], start=1):
        if isinstance(sub, list) and len(sub) >= 1 and sub[0] == "justify":
            if "mirror" not in sub[1:]:
                sub.append("mirror")
            return
    effects_expr.append(["justify", "mirror"])
