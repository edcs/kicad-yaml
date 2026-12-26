# kicad-yaml

> [!IMPORTANT]
> **This project is archived and no longer maintained.** KiCad now covers the gap it was built to fill.
>
> kicad-yaml gave AI tools and scripts a way to generate KiCad designs without writing KiCad's file format by hand. KiCad 11, whose first release candidate came out in December 2026, extends KiCad's official [IPC API](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/) to the schematic editor and runs it headless with `kicad-cli api-server`. Tools can now work on a real KiCad design directly.
>
> My work on agent-driven PCB design continues in **[Leadframe](https://github.com/edcs/leadframe)**, an open-source, KiCad-compatible PCB editor for the browser where you and an AI agent edit the same board.

Describe a PCB in YAML and get KiCad 10 schematic and board files out.

<p align="center">
  <img src="docs/images/neopixel-grid.png" alt="KiCad 3D render of the example board: an 8 by 8 grid of WS2812B LEDs, each with a decoupling capacitor below it" width="700">
</p>

The board above comes from [one short YAML file](examples/neopixel_grid/design.yaml). This is the part that places 64 LEDs and chains their data lines:

```yaml
grids:
  - id: leds
    shape: [8, 8]
    pitch: [10, 10]
    origin: [15, 15]
    parts_per_cell:
      - template: ws2812b
        ref: "LED{index}"
        pin_nets:
          "1": VCC
          "2": "D{index+1}"
          "3": GND
          "4": "D{index}"
```

## Why I built it

SolidWorks has design tables: you keep a model's dimensions and variants in a spreadsheet, and the CAD engine generates the geometry. KiCad had no equivalent. Generating a board meant writing a Python script that mixed design intent with file-format plumbing.

kicad-yaml separates the two. The YAML holds the design, with a documented schema that a person or a language model can write, and the compiler turns it into `.kicad_sch` and `.kicad_pcb` files.

## Features

- **Parametric grids** with `{index}`, `{row}` and `{col}` expressions, serpentine ordering, and vias and tracks generated per cell.
- **Hierarchical sheets**, with nets mapped between parent and child.
- **Both sides of the board.** Parts on the back are mirrored and rotated as KiCad does it.
- **Two or four copper layers**, copper pours and inner-layer planes.
- **Rebuilds that keep your routing.** Tracks and vias you draw in KiCad carry over to the next build.
- **`sync`**, which copies positions, rotations and label placements you change in KiCad back into the YAML.
- **Project-local libraries** for your own symbols and footprints.
- **Structured errors** with stable codes, for tools that call it from Python.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and a KiCad 10 install, which supplies the symbol and footprint libraries.

```bash
git clone https://github.com/edcs/kicad-yaml.git
cd kicad-yaml
uv run kicad-yaml build examples/neopixel_grid/design.yaml
```

Open `examples/neopixel_grid/neopixel_grid.kicad_pcb` in KiCad to see the result. If kicad-yaml can't find your KiCad libraries, set `KICAD_SHARE` to the folder that contains `symbols` and `footprints`.

## Documentation

- [Getting started](docs/getting-started.md): commands, the `sync` workflow and the Python API
- [Schema reference](docs/schema.md): every YAML key
- [Examples](docs/examples.md): grids, hierarchical sheets and back-side parts

## Known limitations

These won't be fixed, as the project is archived.

- **KiCad 10 is the only supported version.** The tests and geometry checks ran against KiCad 10.0.
- **The board outline is a rectangle.**
- **A rebuild keeps tracks and vias only.** Zones, text and drawings you add in KiCad are lost, so define zones and text in the YAML.
- **Moving a part doesn't move its tracks.** They stay where they were, and KiCad's DRC reports them.
- **`sync` skips grid parts**, because the grid sets their positions.
- **Six of KiCad 10's 15,472 stock footprints don't load**, including two for the Raspberry Pi Pico. The [kiutils](https://github.com/mvnmgrx/kiutils) parser doesn't support arcs inside polygons, or dimensions in a footprint. `build` stops with an error that names the footprint.

If you carry on with this code, you're welcome to fork it.

## Licence

[MIT](LICENSE). The footprints in `tests/fixtures/real_daughterboard/kicad_share` come from the KiCad libraries and keep [their own licence](tests/fixtures/real_daughterboard/kicad_share/README.md).
