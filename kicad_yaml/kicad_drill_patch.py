"""Runtime patch for kiutils 1.4.8 to handle pad drills without a diameter.

An SMD pad can shift its copper with ``(drill (offset X Y))``, which has no
diameter.  kiutils takes the offset list for the diameter and writes it back
as Python syntax, giving a board KiCad refuses to open.

Importing this module is enough to apply the patch.
"""

from __future__ import annotations

from kiutils.footprint import DrillDefinition

_original_from_sexpr = DrillDefinition.from_sexpr.__func__
_original_to_sexpr = DrillDefinition.to_sexpr


def _patched_from_sexpr(cls, exp):
    if isinstance(exp, list) and len(exp) > 1 and isinstance(exp[1], list):
        drill = _original_from_sexpr(cls, [exp[0], 0.0, *exp[1:]])
        drill.diameter = None
        drill.width = None
        return drill
    return _original_from_sexpr(cls, exp)


def _patched_to_sexpr(self, indent=0, newline=False):
    if self.diameter is not None:
        return _original_to_sexpr(self, indent, newline)
    offset = f" (offset {self.offset.X} {self.offset.Y})" if self.offset else ""
    return f"{' ' * indent}(drill{offset})" + ("\n" if newline else "")


DrillDefinition.from_sexpr = classmethod(_patched_from_sexpr)
DrillDefinition.to_sexpr = _patched_to_sexpr
