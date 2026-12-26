"""Runtime patch for kiutils 1.4.8 to keep via ids from KiCad 10 boards.

KiCad writes ``(uuid "...")`` where kiutils only reads the older ``(tstamp
...)``, so a via loses its id once KiCad has saved the board.  The board
writer needs that id to tell its own vias from hand-placed ones.

Importing this module is enough to apply the patch.
"""

from __future__ import annotations

from kiutils.items.brditems import Via

_original_from_sexpr = Via.from_sexpr.__func__


def _patched_from_sexpr(cls, exp):
    via = _original_from_sexpr(cls, exp)
    for item in exp:
        if isinstance(item, list) and len(item) == 2 and item[0] == "uuid":
            via.tstamp = item[1]
    return via


Via.from_sexpr = classmethod(_patched_from_sexpr)
