"""KiCad library resolution: detect the install, load/cache symbols and
footprints, produce friendly errors with fuzzy suggestions on failure."""

from __future__ import annotations

import difflib
import os
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence, List

from kiutils.footprint import Footprint
from kiutils.symbol import Symbol, SymbolLib


class LibraryError(ValueError):
    """Raised when a symbol or footprint can't be resolved."""


class LibraryResolver:
    """Resolves ``lib:name`` references to kiutils Symbol / Footprint objects.

    Resolution order:
      1. ``kicad_share`` constructor arg (explicit override)
      2. ``KICAD_SHARE`` environment variable
      3. OS default auto-detect
    """

    def __init__(self, kicad_share: Optional[Path] = None,
                 extra_paths: Sequence[Path] = ()) -> None:
        self.extra_paths: List[Path] = [Path(p) for p in extra_paths]
        if kicad_share is None:
            env = os.environ.get("KICAD_SHARE")
            if env:
                kicad_share = Path(env)
            else:
                kicad_share = _auto_detect_kicad_share()
        if kicad_share is None or not kicad_share.exists():
            raise LibraryError(
                f"could not find a KiCad install. "
                f"tried: {kicad_share}. "
                f"set KICAD_SHARE env var to override."
            )
        self.kicad_share = kicad_share
        self._symbol_lib_cache: Dict[str, SymbolLib] = {}
        self._footprint_cache: Dict[str, Footprint] = {}

    def symbol(self, lib_name: str) -> Symbol:
        lib, name = _split_lib_name(lib_name)
        sym_lib = self._load_symbol_lib(lib)
        for sym in sym_lib.symbols:
            if sym.entryName == name:
                return sym
        candidates = [s.entryName for s in sym_lib.symbols]
        suggestions = difflib.get_close_matches(name, candidates, n=3, cutoff=0.6)
        suffix = (
            f" did you mean: {', '.join(suggestions)}?"
            if suggestions
            else f" available symbols in '{lib}': {', '.join(candidates[:10])}"
            + ("..." if len(candidates) > 10 else "")
        )
        raise LibraryError(
            f"symbol '{lib_name}' not found in {lib}.kicad_sym.{suffix}"
        )

    def footprint(self, lib_name: str) -> Footprint:
        if lib_name in self._footprint_cache:
            return self._footprint_cache[lib_name]
        lib, name = _split_lib_name(lib_name)
        lib_dir = self._footprint_dir(lib)
        if lib_dir is None:
            raise LibraryError(
                f"footprint library '{lib}' not found; searched "
                f"{', '.join(str(p) for p in self._footprint_search_dirs(lib))}"
            )
        fp_path = lib_dir / f"{name}.kicad_mod"
        if not fp_path.exists():
            candidates = [p.stem for p in lib_dir.glob("*.kicad_mod")]
            suggestions = difflib.get_close_matches(name, candidates, n=3, cutoff=0.6)
            suffix = (
                f" did you mean: {', '.join(suggestions)}?"
                if suggestions
                else f" available footprints in '{lib}': {', '.join(candidates[:10])}"
                + ("..." if len(candidates) > 10 else "")
            )
            raise LibraryError(
                f"footprint '{lib_name}' not found.{suffix}"
            )
        try:
            fp = Footprint.from_file(str(fp_path))
        except Exception as e:
            raise LibraryError(
                f"footprint '{lib_name}' could not be read: {e}"
            ) from e
        if _has_arc_in_polygon(fp):
            raise LibraryError(
                f"footprint '{lib_name}' has a polygon with arc edges, "
                f"which kiutils does not support"
            )
        self._footprint_cache[lib_name] = fp
        return fp

    def _load_symbol_lib(self, lib: str) -> SymbolLib:
        if lib in self._symbol_lib_cache:
            return self._symbol_lib_cache[lib]
        path = self._symbol_lib_path(lib)
        if path is None:
            raise LibraryError(
                f"symbol library file not found: {lib}.kicad_sym; searched "
                f"{', '.join(str(p) for p in self._symbol_search_paths(lib))}"
            )
        sym_lib = SymbolLib.from_file(str(path))
        self._symbol_lib_cache[lib] = sym_lib
        return sym_lib

    # -- search-path helpers -------------------------------------------

    def _footprint_search_dirs(self, lib: str) -> List[Path]:
        dirs = [base / f"{lib}.pretty" for base in self.extra_paths]
        dirs.append(self.kicad_share / "footprints" / f"{lib}.pretty")
        return dirs

    def _footprint_dir(self, lib: str) -> Optional[Path]:
        for d in self._footprint_search_dirs(lib):
            if d.is_dir():
                return d
        return None

    def _symbol_search_paths(self, lib: str) -> List[Path]:
        paths = [base / f"{lib}.kicad_sym" for base in self.extra_paths]
        paths.append(self.kicad_share / "symbols" / f"{lib}.kicad_sym")
        return paths

    def _symbol_lib_path(self, lib: str) -> Optional[Path]:
        for p in self._symbol_search_paths(lib):
            if p.is_file():
                return p
        return None


def _has_arc_in_polygon(fp: Footprint) -> bool:
    """kiutils reads an ``(arc ...)`` polygon edge as a point whose
    coordinates are lists, which breaks any later geometry."""
    items = list(fp.graphicItems or [])
    for pad in fp.pads or []:
        items.extend(pad.customPadPrimitives or [])
    for zone in fp.zones or []:
        items.extend(zone.polygons or [])
    return any(
        isinstance(pt.X, list)
        for item in items
        for pt in getattr(item, "coordinates", None) or []
    )


def _split_lib_name(lib_name: str) -> tuple[str, str]:
    if ":" not in lib_name:
        raise LibraryError(
            f"library reference '{lib_name}' must be in 'lib:name' form"
        )
    lib, name = lib_name.split(":", 1)
    return lib, name


def _auto_detect_kicad_share() -> Optional[Path]:
    """Return the first stock KiCad 10 install directory we find, or None."""
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.append(Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport"))
        candidates.append(Path("/Applications/KiCad-nightly/KiCad.app/Contents/SharedSupport"))
    elif sys.platform.startswith("linux"):
        candidates.append(Path("/usr/share/kicad"))
        candidates.append(Path("/usr/local/share/kicad"))
    elif sys.platform == "win32":
        base = Path("C:/Program Files/KiCad")
        if base.exists():
            for sub in sorted(base.iterdir(), reverse=True):
                if sub.name.startswith("10."):
                    candidates.append(sub / "share" / "kicad")
    for c in candidates:
        if c.exists():
            return c
    return None
