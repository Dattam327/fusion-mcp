"""Test-only stand-in for Fusion's `adsk` package. Never shipped inside Fusion.

Only the surface the add-in's HTTP layer touches is modelled. Geometry calls are not.
"""

from . import core, fusion  # noqa: F401


def doEvents():
    pass
