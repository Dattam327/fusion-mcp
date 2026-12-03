"""Slice 2 tests: input validation in addin/FusionMCP/ops.py.

The fake Fusion (tests/stubs/adsk) never has an open design. That gives a clean
signal for "validation ran first":
  * a bad value must fail with its own validation message, and
  * a good value must get past validation and stop at "No active Fusion design"
    (or another Fusion-side message), proving nothing was rejected wrongly.

Run with:  python -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
for p in (str(REPO / "tests" / "stubs"), str(REPO / "addin")):
    if p not in sys.path:
        sys.path.insert(0, p)

import adsk.core  # noqa: E402  (the stub)
from FusionMCP import ops  # noqa: E402

NO_DESIGN = "No active Fusion design"
BAD_NUMBERS = [float("nan"), float("inf"), float("-inf"), "5", True, None, [1]]


class _Base(unittest.TestCase):
    def rejected(self, fn, kwargs, expect):
        """fn(**kwargs) must raise OpError whose message contains `expect`."""
        with self.assertRaises(ops.OpError) as ctx:
            fn(**kwargs)
        msg = str(ctx.exception)
        self.assertIn(expect, msg)
        self.assertNotIn(NO_DESIGN, msg)

    def passes(self, fn, kwargs, stop_at=NO_DESIGN):
        """fn(**kwargs) must get through validation and stop at the Fusion side."""
        with self.assertRaises(ops.OpError) as ctx:
            fn(**kwargs)
        self.assertIn(stop_at, str(ctx.exception))


class HelperTests(_Base):
    def test_finite_rejects_non_numbers(self):
        for bad in BAD_NUMBERS:
            with self.subTest(value=bad), self.assertRaises(ops.OpError):
                ops._finite("x", bad)

    def test_finite_accepts_zero_negative_int_float(self):
        for good in [0, -12, 3.5, 1e-9]:
            self.assertEqual(ops._finite("x", good), float(good))

    def test_positive_rejects_zero_and_negative(self):
        for bad in [0, -0.0, -1, -1e-9]:
            with self.subTest(value=bad), self.assertRaises(ops.OpError):
                ops._positive("x", bad)

    def test_int_in_bounds_and_types(self):
        self.assertEqual(ops._int_in("n", 5, 1, 5), 5)
        for bad in [0, 6, 2.0, True, "3", None]:
            with self.subTest(value=bad), self.assertRaises(ops.OpError):
                ops._int_in("n", bad, 1, 5)

    def test_index_list(self):
        self.assertIsNone(ops._index_list("edges", None))
        self.assertEqual(ops._index_list("edges", [0, 3]), [0, 3])
        for bad in [[], [-1], [1.0], [True], "0,1", 3]:
            with self.subTest(value=bad), self.assertRaises(ops.OpError):
                ops._index_list("edges", bad)

    def test_name(self):
        for bad in ["", "   ", 7, "x" * 101]:
            with self.subTest(value=bad), self.assertRaises(ops.OpError):
                ops._name("sketch", bad)
        self.assertIsNone(ops._name("body", None, required=False))


class SketchValidationTests(_Base):
    def test_rectangle_dimensions_must_be_positive(self):
        base = dict(sketch="S", x_mm=0, y_mm=0, width_mm=10, height_mm=5)
        self.passes(ops.sketch_rectangle, base)
        for field in ("width_mm", "height_mm"):
            for bad in [0, -3]:
                with self.subTest(field=field, value=bad):
                    self.rejected(ops.sketch_rectangle, {**base, field: bad}, "greater than 0")
        self.rejected(ops.sketch_rectangle, {**base, "x_mm": float("nan")}, "finite")
        self.rejected(ops.sketch_rectangle, {**base, "centered": "yes"}, "true or false")

    def test_rectangle_negative_position_is_fine(self):
        self.passes(ops.sketch_rectangle, dict(sketch="S", x_mm=-50, y_mm=-20, width_mm=1, height_mm=1))

    def test_circle(self):
        self.passes(ops.sketch_circle, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=5))
        for bad in [0, -5, float("inf")]:
            with self.subTest(value=bad):
                self.rejected(ops.sketch_circle, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=bad), "diameter_mm")
        self.rejected(ops.sketch_circle, dict(sketch="", cx_mm=0, cy_mm=0, diameter_mm=5), "sketch")

    def test_polygon(self):
        tri = [[0, 0], [10, 0], [5, 8]]
        self.passes(ops.sketch_polygon, dict(sketch="S", points_mm=tri))
        cases = {
            "too few": ([[0, 0], [1, 1]], "3 to"),
            "too many": ([[i, i * 2] for i in range(ops.MAX_POLYGON_POINTS + 1)], "3 to"),
            "not pairs": ([[0, 0], [1], [2, 2]], "[x, y] pair"),
            "nan": ([[0, 0], [float("nan"), 1], [2, 2]], "finite"),
            "repeat": ([[0, 0], [0, 0], [2, 2]], "zero-length"),
            "closes on itself": ([[0, 0], [5, 0], [0, 0]], "zero-length"),
            "not a list": ("0,0 1,1 2,2", "3 to"),
        }
        for label, (pts, expect) in cases.items():
            with self.subTest(case=label):
                self.rejected(ops.sketch_polygon, dict(sketch="S", points_mm=pts), expect)

    def test_line(self):
        self.passes(ops.sketch_line, dict(sketch="S", x1_mm=0, y1_mm=0, x2_mm=10, y2_mm=0))
        self.rejected(ops.sketch_line, dict(sketch="S", x1_mm=1, y1_mm=1, x2_mm=1, y2_mm=1), "same point")
        self.rejected(ops.sketch_line, dict(sketch="S", x1_mm=0, y1_mm=0, x2_mm=10, y2_mm=0,
                                            construction=1), "true or false")

    def test_arc(self):
        base = dict(sketch="S", cx_mm=0, cy_mm=0, start_x_mm=5, start_y_mm=0)
        self.passes(ops.sketch_arc, {**base, "sweep_deg": 90})
        self.passes(ops.sketch_arc, {**base, "sweep_deg": -360})
        for bad in [0, 361, -400]:
            with self.subTest(sweep=bad):
                self.rejected(ops.sketch_arc, {**base, "sweep_deg": bad}, "sweep_deg")
        self.rejected(ops.sketch_arc, {**base, "start_x_mm": 0, "sweep_deg": 90}, "radius would be 0")

    def test_create_sketch(self):
        self.passes(ops.create_sketch, dict(plane="xz", offset_mm=-12.5))
        self.rejected(ops.create_sketch, dict(plane="AB"), "plane")
        self.rejected(ops.create_sketch, dict(plane=["XY"]), "plane")
        self.rejected(ops.create_sketch, dict(offset_mm=float("nan")), "finite")
        self.rejected(ops.create_sketch, dict(body="Body1", face_index=-1), "face_index")
        self.rejected(ops.create_sketch, dict(name="x" * 200), "name")


class FeatureValidationTests(_Base):
    def test_extrude_distance_positive(self):
        self.passes(ops.extrude, dict(sketch="S", distance_mm=5))
        self.passes(ops.extrude, dict(sketch="S", through_all=True))
        for bad in [0, -5, float("nan")]:
            with self.subTest(value=bad):
                self.rejected(ops.extrude, dict(sketch="S", distance_mm=bad), "distance_mm")
        self.rejected(ops.extrude, dict(sketch="S"), "distance_mm or set through_all")

    def test_extrude_operation_and_flags(self):
        self.rejected(ops.extrude, dict(sketch="S", distance_mm=5, operation="explode"), "operation")
        self.rejected(ops.extrude, dict(sketch="S", distance_mm=5, operation=["cut"]), "operation")
        self.rejected(ops.extrude, dict(sketch="S", distance_mm=5, flip="true"), "flip")
        self.rejected(ops.extrude, dict(sketch="S", distance_mm=5, profiles=[-1]), "profiles")
        self.rejected(ops.extrude, dict(sketch="S", distance_mm=5, profiles=[]), "profiles")

    def test_revolve(self):
        self.passes(ops.revolve, dict(sketch="S", axis="y", angle_deg=180))
        self.passes(ops.revolve, dict(sketch="S", axis="line:2"))
        for bad in [0, -90, 361, float("nan")]:
            with self.subTest(angle=bad):
                self.rejected(ops.revolve, dict(sketch="S", angle_deg=bad), "angle_deg")
        for bad in ["W", "line:", "line:-1", "line:abc", "X; import os", 5]:
            with self.subTest(axis=bad):
                self.rejected(ops.revolve, dict(sketch="S", axis=bad), "axis")

    def test_cut_hole(self):
        self.passes(ops.cut_hole, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=5.5))
        self.passes(ops.cut_hole, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=5.5, depth_mm=3))
        self.rejected(ops.cut_hole, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=0), "diameter_mm")
        self.rejected(ops.cut_hole, dict(sketch="S", cx_mm=0, cy_mm=0, diameter_mm=5, depth_mm=-1), "depth_mm")

    def test_fillet_and_chamfer(self):
        self.passes(ops.fillet, dict(body="B", radius_mm=2))
        self.passes(ops.chamfer, dict(body="B", distance_mm=1, edges=[0, 4]))
        self.rejected(ops.fillet, dict(body="B", radius_mm=0), "radius_mm")
        self.rejected(ops.fillet, dict(body="B", radius_mm=2, edges=[1, "2"]), "edges")
        self.rejected(ops.chamfer, dict(body="B", distance_mm=-0.5), "distance_mm")
        self.rejected(ops.fillet, dict(body=None, radius_mm=2), "body")

    def test_undo_capped_at_five(self):
        """Decision 3A."""
        for good in [1, 5]:
            with self.subTest(count=good):
                self.passes(ops.undo_last_feature, dict(count=good))
        for bad in [0, 6, 999, -1, 2.0, True, "3"]:
            with self.subTest(count=bad):
                self.rejected(ops.undo_last_feature, dict(count=bad), "count")


class InspectValidationTests(_Base):
    def test_list_limit_range(self):
        for fn in (ops.list_edges, ops.list_faces):
            for good in [1, 500]:
                with self.subTest(fn=fn.__name__, limit=good):
                    self.passes(fn, dict(limit=good))
            for bad in [0, 501, -5, 10 ** 9, 2.5, "10"]:
                with self.subTest(fn=fn.__name__, limit=bad):
                    self.rejected(fn, dict(limit=bad), "limit")

    def test_list_parameters_flag(self):
        self.rejected(ops.list_parameters, dict(user_only="no"), "user_only")


class ScreenshotValidationTests(_Base):
    def setUp(self):
        # Give the fake app a viewport attribute for this test only (no stub change).
        self.app = adsk.core.Application.get()
        self.app.activeViewport = None

    def tearDown(self):
        del self.app.activeViewport

    def test_size_range(self):
        for good in [(64, 64), (4096, 4096), (1280, 800)]:
            with self.subTest(size=good):
                self.passes(ops.screenshot, dict(width=good[0], height=good[1]), stop_at="No active viewport")
        for w, h in [(63, 800), (1280, 4097), (0, 0), (10 ** 6, 800), (1280.0, 800), (True, 800)]:
            with self.subTest(size=(w, h)):
                self.rejected(ops.screenshot, dict(width=w, height=h), "between 64 and 4096"
                              if not isinstance(w, (bool, float)) else "whole number")

    def test_view_name(self):
        self.rejected(ops.screenshot, dict(view="sideways"), "view")
        self.rejected(ops.screenshot, dict(view=None), "view")
        self.passes(ops.screenshot, dict(view="current"), stop_at="No active viewport")


class RunScriptGateTests(_Base):
    """Decision 1A: off unless FUSION_MCP_ALLOW_SCRIPTS is exactly '1'."""

    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ops.ALLOW_SCRIPTS_ENV, None)
            self.rejected(ops.run_script, dict(code="result = 1"), "turned off")

    def test_only_exact_one_enables(self):
        for val in ["0", "true", "yes", "1 ", "", "01"]:
            with self.subTest(value=val), mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: val}):
                self.rejected(ops.run_script, dict(code="result = 1"), "turned off")

    def test_enabled_runs_and_returns_result(self):
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "1"}):
            out = ops.run_script(code="print('hi')\nresult = {'n': 2 + 2}")
        self.assertEqual(out["result"], {"n": 4})
        self.assertIn("hi", out["stdout"])

    def test_enabled_but_bad_code_arg(self):
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "1"}):
            for bad in ["", "   ", 5, None]:
                with self.subTest(code=bad):
                    self.rejected(ops.run_script, dict(code=bad), "code")

    def test_ping_reports_switch(self):
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "1"}):
            self.assertTrue(ops.ping()["scripts_enabled"])
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "0"}):
            self.assertFalse(ops.ping()["scripts_enabled"])


class ExportPathTests(_Base):
    """Decision 2A: exports stay inside EXPORT_DIR and never overwrite silently."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion-mcp-export-test-"))
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self._patch = mock.patch.object(ops, "EXPORT_DIR", self.export_dir)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def target(self, path, fmt="step", overwrite=False):
        out, _ = ops._export_target(fmt, path, overwrite, "My Part")
        return out

    def test_default_name_inside_export_dir(self):
        out = self.target(None)
        self.assertEqual(out, (self.export_dir / "My_Part.step").resolve())

    def test_plain_and_nested_names_allowed(self):
        self.assertEqual(self.target("bracket").name, "bracket.step")
        self.assertEqual(self.target("jobs/v2/bracket.stp").parent.name, "v2")
        self.assertEqual(self.target("part.txt", fmt="stl").name, "part.stl")

    def test_absolute_path_inside_allowed(self):
        inside = str(self.export_dir / "abs.step")
        self.assertEqual(self.target(inside), Path(inside).resolve())

    def test_traversal_rejected(self):
        for bad in ["../evil", "sub/../../evil", "..\\..\\evil", "a/..", "~/evil", "~"]:
            with self.subTest(path=bad):
                self.rejected(ops._export_target, dict(fmt="step", path=bad, overwrite=False,
                                                       default_base="x"), "may not contain")

    def test_absolute_path_outside_rejected(self):
        self.rejected(ops._export_target, dict(fmt="step", path=str(self.outside / "evil.step"),
                                               overwrite=False, default_base="x"), "must stay inside")

    def test_export_dir_itself_rejected(self):
        self.rejected(ops._export_target, dict(fmt="step", path=str(self.export_dir), overwrite=False,
                                               default_base="x"), "must stay inside")

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "symlinks need POSIX here")
    def test_symlink_escape_rejected(self):
        (self.export_dir / "link").symlink_to(self.outside, target_is_directory=True)
        self.rejected(ops._export_target, dict(fmt="step", path="link/evil.step", overwrite=False,
                                               default_base="x"), "must stay inside")

    def test_bad_path_values_rejected(self):
        for bad, expect in [("", "non-empty"), ("   ", "non-empty"), (5, "non-empty"),
                            ("a\x00b", "valid file name"), ("x" * 300, "valid file name")]:
            with self.subTest(path=bad):
                self.rejected(ops._export_target, dict(fmt="step", path=bad, overwrite=False,
                                                       default_base="x"), expect)

    def test_bad_format_rejected(self):
        for bad in ["obj", "", None, 3]:
            with self.subTest(fmt=bad):
                self.rejected(ops._export_target, dict(fmt=bad, path=None, overwrite=False,
                                                       default_base="x"), "format")

    def test_existing_file_needs_overwrite(self):
        existing = self.export_dir / "keep.step"
        existing.write_text("original")
        self.rejected(ops._export_target, dict(fmt="step", path="keep", overwrite=False,
                                               default_base="x"), "already exists")
        self.assertEqual(self.target("keep", overwrite=True), existing.resolve())
        self.assertEqual(existing.read_text(), "original", "validation must never modify files")

    def test_overwrite_must_be_bool(self):
        self.rejected(ops._export_target, dict(fmt="step", path="a", overwrite="yes",
                                               default_base="x"), "overwrite")

    def test_folder_target_rejected(self):
        (self.export_dir / "folder.step").mkdir()
        self.rejected(ops._export_target, dict(fmt="step", path="folder.step", overwrite=True,
                                               default_base="x"), "is a folder")

    def test_export_validates_before_touching_fusion(self):
        self.rejected(ops.export, dict(path="../evil"), "may not contain")
        self.passes(ops.export, dict(path="ok_part"))
        self.assertFalse((self.export_dir / "ok_part.step").exists(), "nothing written without a design")


if __name__ == "__main__":
    unittest.main(verbosity=2)
