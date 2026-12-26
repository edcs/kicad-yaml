# Getting started

## Install

You need [uv](https://docs.astral.sh/uv/) and a KiCad 10 install.

```bash
git clone https://github.com/edcs/kicad-yaml.git
cd kicad-yaml
uv run kicad-yaml --version
```

`uv run` creates the virtual environment the first time you use it. To put `kicad-yaml` on your `PATH` instead, run `uv tool install .` in the clone.

kicad-yaml looks for the KiCad libraries in the default install location on macOS, Linux and Windows. To use another location, set `KICAD_SHARE` to the folder that contains `symbols` and `footprints`:

```bash
export KICAD_SHARE=/path/to/kicad/SharedSupport
```

## CLI

```
kicad-yaml build <design.yaml> [--output-dir DIR] [--reload]
kicad-yaml validate <design.yaml>
kicad-yaml sync <design.yaml>
kicad-yaml --version
```

`build` writes one `.kicad_pcb` and one `.kicad_sch` per sheet. Files go alongside the YAML file, or into `--output-dir`.

`validate` runs the loader and library checks without writing files.

`sync` reads the `.kicad_pcb` beside the YAML and updates the YAML to match it.

### `sync`

Use `sync` when you have moved parts in KiCad and want the YAML to agree:

1. Run `build`, then move or rotate parts and drag their labels in KiCad.
2. Save the board in KiCad.
3. Run `sync`. It prints each change and edits the YAML in place, keeping your comments and formatting.
4. Run `build` again whenever you like. The parts stay where you put them.

`sync` works out each rotation by comparing the pads on the board with the library footprint, so running it twice gives the same answer. If it can't confirm a rotation, for example because the pads were edited or KiCad isn't installed, it leaves the YAML value alone and warns you.

It skips parts that belong to a grid. It also skips a part you flipped to the other side of the board, with a warning: change `pcb.layer` in the YAML, then run `sync` again.

### `--reload` (macOS)

Asks a running KiCad PCB Editor to reload the file via AppleScript (**File → Revert**). Requires a one-time grant of Accessibility permission to the terminal you run this from:

**System Settings → Privacy & Security → Accessibility → + → your terminal app**.

On Linux and Windows, `--reload` is a silent no-op. If KiCad isn't running or the permission isn't granted, `build` still succeeds and emits a warning explaining what to do.

## Route preservation

When `build` overwrites a `.kicad_pcb`, it first reads the old file and copies its tracks, arcs and vias into the new one, matching nets by name.

- If a part hasn't moved, its tracks still connect.
- If a part has moved, its old tracks stay behind. KiCad's DRC reports them, and you reroute them.
- If a net no longer exists in the YAML, its tracks stay on the board with no net.
- If `build` can't read the old file, it stops with `PCB-UNREADABLE` and leaves the file alone.

To start without any routing, delete the `.kicad_pcb` before you build.

Vias from `board.vias` and `vias_per_cell` are regenerated, so moving one in the YAML moves it on the board. Boards built with a version before the final one have no marker on those vias, so delete any leftovers in KiCad once.

A via, zone or plane on a net that no part uses stops the build with `UNKNOWN-NET`, which catches misspelt names.

Board-level zones (`board.zones`) are regenerated from the YAML on every build, not preserved from the previous file.

## KiCad file-format version

Each generated `.kicad_pcb` / `.kicad_sch` carries a `YYYYMMDD` format stamp in its header. kicad-yaml writes the correct stamp for the major KiCad version declared in `project.kicad_version` (default `10` → `20260206`), so you won't see KiCad's "This file was created by an older version" banner on open.

Override only if you need a specific build:

```yaml
project:
  name: wordclock
  kicad_version: 10
  format_version: "20270101"
```

## Python API

```python
from pathlib import Path
from kicad_yaml import build, validate, sync, BuildResult

# Build from a file path
result: BuildResult = build(Path("design.yaml"))

# Build from a literal YAML string (useful for MCP tool calls)
result = build(yaml_string, output_dir=Path("./out"))

# Validate without writing
result = validate(Path("design.yaml"))

# Copy changes made in KiCad back into the YAML
result = sync(Path("design.yaml"))

# Structured result
if result.success:
    for path in result.generated_files:
        print(f"wrote {path}")
else:
    for error in result.errors:
        print(f"[{error.code}] {error.message}")
```

`build()`, `validate()` and `sync()` return a `BuildResult` with structured `Message` objects. Expected failures like schema errors and missing libraries appear in `result.errors`. Only truly unexpected failures raise exceptions.

### `build()` parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `yaml_source` | `Path` or `str` | required | `Path` reads from disk. `str` is parsed as literal YAML content. |
| `output_dir` | `Path` or `None` | YAML file's directory | Where to write generated files |
| `kicad_share` | `Path` or `None` | auto-detect | Override KiCad library root |
| `reload_kicad` | `bool` | `False` | After writing, try to reload an open KiCad PCB Editor (macOS only) |

## Tests

```bash
uv run --extra dev pytest
```

One test builds the example against the stock libraries, and pytest skips it when KiCad isn't installed.
