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
    except ImportError as e:
        raise unittest.SkipTest(str(e))


# Geometry a correct Fusion would report, worked out independently of the script.
GOOD = {
    "plate": (60 * 40 * 8 - 4 * math.pi * 2.75 ** 2 * 8, [60, 40, 8]),
    "rod": (math.pi * 100 * 30, [20, 20, 30]),
    "shaft": (math.pi * (100 * 20 + 36 * 20), [40, 20, 20]),
    "filleted": (6000 - 4 * (9 - math.pi * 9 / 4) * 10, [30, 20, 10]),
    "chamfered": (6000 - 4 * 2 * 10, [30, 20, 10]),
    "pocketed": (6000 - 400, [30, 20, 10]),
    "disc": (math.pi * 64 * 10, [16, 16, 10]),
    "param_block": (30 * 20 * 15, [30, 20, 15]),
    "refuse": (6000, [30, 20, 10]),
}


class FakeFusion:
    def __init__(self, mod, scale=1.0, accept_bad_fillet=False, fail_op=None):
        self.mod = mod
        self.scale = scale
        self.accept_bad_fillet = accept_bad_fillet
        self.fail_op = fail_op
        self.calls = []

    def __call__(self, op, params=None):
        params = params or {}
        self.calls.append((op, params))
        if op == self.fail_op:
            raise self.mod.FusionError("simulated failure")
        if op == "create_sketch":
            return {"sketch": params["name"]}
        if op == "list_edges":
            vertical = [{"index": i, "start_mm": [x, y, 0], "end_mm": [x, y, 10]}
                        for i, (x, y) in enumerate([(-15, -10), (15, -10), (15, 10), (-15, 10)])]
            top = [{"index": 4, "start_mm": [-15, -10, 10], "end_mm": [15, -10, 10]}]
            return {"edges": vertical + top}
        if op == "list_parameters":
            return {"parameters": [{"name": "d1", "unit": "mm", "user": False},
                                   {"name": "d2", "unit": "deg", "user": False},
                                   {"name": "thk", "unit": "mm", "user": True}]}
        if op == "fillet" and params["radius_mm"] > 20 and not self.accept_bad_fillet:
            raise self.mod.FusionError("Fusion could not make the fillet")
        if op == "export":
            return {"bytes": 5000 if params["format"] == "step" else 84 + 50 * 12}
        if op == "get_body_properties":
            vol, size = GOOD[params["body"]]
            return {"volume_mm3": vol * self.scale, "bounding_box": {"size_mm": size}}
        return {}


class SmokeScriptLogic(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_correct_geometry_passes(self):
        rows = self.mod.run(FakeFusion(self.mod))
        self.assertEqual(len(rows), 8 * 4 + 2 + 1)
        self.assertEqual([r for r in rows if not r[-1]], [])

    def test_wrong_volume_fails(self):
        rows = self.mod.run(FakeFusion(self.mod, scale=1.01))
        self.assertTrue(any(not r[-1] for r in rows if r[1] == "volume_mm3"))

    def test_accepted_impossible_fillet_fails(self):
        rows = self.mod.run(FakeFusion(self.mod, accept_bad_fillet=True))
        bad = [r for r in rows if r[1] == "bad_fillet_kept_volume"]
        self.assertEqual(len(bad), 1)
        self.assertFalse(bad[0][-1])

    def test_one_failing_operation_does_not_stop_the_run(self):
        rows = self.mod.run(FakeFusion(self.mod, fail_op="revolve"))
        failed = [r for r in rows if not r[-1]]
        self.assertEqual(failed, [("shaft", "built_without_error", 1, 0, False)])

    def test_plate_cuts_four_holes(self):
        fake = FakeFusion(self.mod)
        self.mod.run(fake)
        self.assertEqual(sum(op == "cut_hole" for op, _ in fake.calls), 4)

    def test_edge_lookup_error_is_not_a_refusal(self):
        fake = FakeFusion(self.mod)
        real = fake.__call__

        def no_edges(op, params=None):
            if op == "list_edges" and (params or {}).get("body") == "refuse":
                return {"edges": []}
            return real(op, params)

        rows = self.mod.run(no_edges)
        self.assertNotIn("bad_fillet_kept_volume", [r[1] for r in rows])
        self.assertIn(("refuse", "built_without_error", 1, 0, False), rows)

    def test_fillet_and_chamfer_pick_only_vertical_edges(self):
        fake = FakeFusion(self.mod)
        self.mod.run(fake)
        for op, params in fake.calls:
            if op in ("fillet", "chamfer"):
                self.assertEqual(params["edges"], [0, 1, 2, 3])

    def test_parameter_edit_targets_model_parameter(self):
        fake = FakeFusion(self.mod)
        self.mod.run(fake)
        self.assertIn(("set_parameter", {"name": "d1", "expression": "15 mm"}), fake.calls)


if __name__ == "__main__":
    unittest.main()
