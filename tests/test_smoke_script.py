"""Checks the expected values and pass/fail logic of scripts/smoke_real_fusion.py.

The script itself only means something against real Fusion; this makes sure a
correct part passes and a wrong one fails before anyone runs it there.
"""

import importlib.util
import math
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_real_fusion.py"


def _load():
    try:
        spec = importlib.util.spec_from_file_location("smoke_real_fusion", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except ImportError as e:  # bridge needs nothing outside the stdlib, but stay safe
        raise unittest.SkipTest(str(e))


class FakeFusion:
    def __init__(self, scale=1.0):
        self.scale = scale
        self.calls = []

    def __call__(self, op, params=None):
        self.calls.append((op, params or {}))
        if op == "create_sketch":
            return {"sketch": params["name"]}
        if op == "get_body_properties":
            if params["body"] == "plate":
                vol, size = 60 * 40 * 8 - 4 * math.pi * 2.75 ** 2 * 8, [60, 40, 8]
            else:
                vol, size = math.pi * 100 * 30, [20, 20, 30]
            return {"volume_mm3": vol * self.scale, "bounding_box": {"size_mm": size}}
        return {}


class SmokeScriptLogic(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_correct_geometry_passes(self):
        rows = self.mod.run(FakeFusion())
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r[-1] for r in rows))

    def test_wrong_volume_fails(self):
        rows = self.mod.run(FakeFusion(scale=1.01))
        self.assertFalse(all(r[-1] for r in rows))

    def test_plate_cuts_four_holes(self):
        fake = FakeFusion()
        self.mod.run(fake)
        self.assertEqual(sum(op == "cut_hole" for op, _ in fake.calls), 4)


if __name__ == "__main__":
    unittest.main()
