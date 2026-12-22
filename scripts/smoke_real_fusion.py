"""Real-Fusion smoke test: builds reference parts through the add-in and checks
their geometry against hand-calculated values.

Covers extrude, cut_hole, revolve, fillet, chamfer, a cut and an intersect
extrude, a parameter edit that must rebuild the part, STEP and STL export, and
one fillet that Fusion must refuse without changing the body.

The unit and end-to-end tests use a stub `adsk` module, so they prove the request
path and validation but not that Fusion builds the right geometry. This script
closes that gap. It needs Fusion open with the FusionMCP add-in running.

    uv --directory mcp_server run python ../scripts/smoke_real_fusion.py

Each part is built in a new design. Exit code is 0 only if every check passes.
"""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp_server" / "src"))

from fusion_mcp.bridge import FusionError, call  # noqa: E402

REL_TOL = 1e-3  # 0.1 %; Fusion's medium-accuracy physical properties are well inside this
ABS_TOL_MM = 0.01


def plate(c):
    """60 x 40 x 8 mm plate with four 5.5 mm through holes, 6 mm in from each corner."""
    c("new_design")
    sk = c("create_sketch", {"plane": "XY", "name": "plate_outline"})["sketch"]
    c("sketch_rectangle", {"sketch": sk, "x_mm": 0, "y_mm": 0, "width_mm": 60, "height_mm": 40})
    c("extrude", {"sketch": sk, "distance_mm": 8, "body_name": "plate"})
    holes = c("create_sketch", {"plane": "XY", "name": "plate_holes"})["sketch"]
    for x in (-24, 24):
        for y in (-14, 14):
            c("cut_hole", {"sketch": holes, "cx_mm": x, "cy_mm": y, "diameter_mm": 5.5})
    volume = 60 * 40 * 8 - 4 * math.pi * (5.5 / 2) ** 2 * 8
    return "plate", {"volume_mm3": volume, "size_mm": [60, 40, 8]}


def cylinder(c):
    """20 mm diameter x 30 mm cylinder."""
    c("new_design")
    sk = c("create_sketch", {"plane": "XY", "name": "rod"})["sketch"]
    c("sketch_circle", {"sketch": sk, "cx_mm": 0, "cy_mm": 0, "diameter_mm": 20})
    c("extrude", {"sketch": sk, "distance_mm": 30, "body_name": "rod"})
    return "rod", {"volume_mm3": math.pi * 10 ** 2 * 30, "size_mm": [20, 20, 30]}


def shaft(c):
    """Stepped shaft revolved about X: 20 mm dia x 20 mm, then 12 mm dia x 20 mm."""
    c("new_design")
    sk = c("create_sketch", {"plane": "XY", "name": "shaft_profile"})["sketch"]
    c("sketch_polygon", {"sketch": sk, "points_mm": [[0, 0], [40, 0], [40, 6], [20, 6], [20, 10], [0, 10]]})
    c("revolve", {"sketch": sk, "axis": "X", "angle_deg": 360, "body_name": "shaft"})
    volume = math.pi * 10 ** 2 * 20 + math.pi * 6 ** 2 * 20
    return "shaft", {"volume_mm3": volume, "size_mm": [40, 20, 20]}


BLOCK = (30, 20, 10)
BLOCK_VOLUME = BLOCK[0] * BLOCK[1] * BLOCK[2]


def _block(c, name):
    """New design with a 30 x 20 x 10 mm block centred on the origin, z from 0 to 10."""
    c("new_design")
    sk = c("create_sketch", {"plane": "XY", "name": name + "_sketch"})["sketch"]
    c("sketch_rectangle", {"sketch": sk, "x_mm": 0, "y_mm": 0, "width_mm": BLOCK[0], "height_mm": BLOCK[1]})
    c("extrude", {"sketch": sk, "distance_mm": BLOCK[2], "body_name": name})


def _vertical_edges(c, body):
    edges = c("list_edges", {"body": body})["edges"]
    out = [e["index"] for e in edges
           if "start_mm" in e
           and abs(e["start_mm"][0] - e["end_mm"][0]) < 1e-6
           and abs(e["start_mm"][1] - e["end_mm"][1]) < 1e-6]
    if len(out) != 4:
        raise FusionError("expected 4 vertical edges on {}, found {}".format(body, len(out)))
    return out


def filleted(c):
    """Block with its four vertical edges filleted at 3 mm."""
    _block(c, "filleted")
    c("fillet", {"body": "filleted", "radius_mm": 3, "edges": _vertical_edges(c, "filleted")})
    volume = BLOCK_VOLUME - 4 * (3 ** 2 - math.pi * 3 ** 2 / 4) * BLOCK[2]
    return "filleted", {"volume_mm3": volume, "size_mm": list(BLOCK)}


def chamfered(c):
    """Block with its four vertical edges chamfered at 2 mm."""
    _block(c, "chamfered")
    c("chamfer", {"body": "chamfered", "distance_mm": 2, "edges": _vertical_edges(c, "chamfered")})
    volume = BLOCK_VOLUME - 4 * (2 * 2 / 2) * BLOCK[2]
    return "chamfered", {"volume_mm3": volume, "size_mm": list(BLOCK)}


def pocketed(c):
    """Block with a 10 x 10 x 4 mm pocket cut down from the top face."""
    _block(c, "pocketed")
    sk = c("create_sketch", {"plane": "XY", "offset_mm": BLOCK[2], "name": "pocket"})["sketch"]
    c("sketch_rectangle", {"sketch": sk, "x_mm": 0, "y_mm": 0, "width_mm": 10, "height_mm": 10})
    c("extrude", {"sketch": sk, "distance_mm": 4, "operation": "cut", "flip": True})
    return "pocketed", {"volume_mm3": BLOCK_VOLUME - 10 * 10 * 4, "size_mm": list(BLOCK)}


def intersected(c):
    """Block intersected with a 16 mm cylinder, leaving a 16 mm dia x 10 mm disc."""
    _block(c, "disc")
    sk = c("create_sketch", {"plane": "XY", "name": "disc_circle"})["sketch"]
    c("sketch_circle", {"sketch": sk, "cx_mm": 0, "cy_mm": 0, "diameter_mm": 16})
    c("extrude", {"sketch": sk, "distance_mm": BLOCK[2], "operation": "intersect"})
    return "disc", {"volume_mm3": math.pi * 8 ** 2 * BLOCK[2], "size_mm": [16, 16, BLOCK[2]]}


def reparameterised(c):
    """Block whose extrude distance is changed from 10 to 15 mm through its model parameter."""
    _block(c, "param_block")
    # An extrude makes two model parameters: its distance (mm) and its taper angle (deg).
    model = [p for p in c("list_parameters")["parameters"] if not p["user"] and p["unit"] == "mm"]
    if len(model) != 1:
        raise FusionError("expected 1 model length parameter, found {}".format(len(model)))
    c("set_parameter", {"name": model[0]["name"], "expression": "15 mm"})
    return "param_block", {"volume_mm3": BLOCK[0] * BLOCK[1] * 15, "size_mm": [BLOCK[0], BLOCK[1], 15]}


PARTS = (plate, cylinder, shaft, filleted, chamfered, pocketed, intersected, reparameterised)


def check(name, expected, props):
    rows = []
    vol = props["volume_mm3"]
    ok = math.isclose(vol, expected["volume_mm3"], rel_tol=REL_TOL)
    rows.append((name, "volume_mm3", expected["volume_mm3"], vol, ok))
    size = sorted(props["bounding_box"]["size_mm"])
    for want, got in zip(sorted(expected["size_mm"]), size):
        rows.append((name, "bbox_mm", want, got, abs(want - got) <= ABS_TOL_MM))
    return rows


def check_export(c, body):
    """Export the current design as STEP and STL. STEP must be non-empty; a binary
    STL is an 84 byte header plus 50 bytes per triangle."""
    step = c("export", {"format": "step", "path": "smoke_test.step", "overwrite": True})["bytes"] or 0
    stl = c("export", {"format": "stl", "path": "smoke_test.stl", "body": body, "overwrite": True})["bytes"] or 0
    triangles = (stl - 84) / 50.0
    return [
        (body, "step_bytes", 1, step, step > 0),
        (body, "stl_triangles", 1, triangles, stl > 84 and triangles == int(triangles)),
    ]


def check_refused_fillet(c):
    """A 50 mm fillet on a 30 x 20 mm block is impossible. Fusion must refuse it
    and leave the body as it was. Uses a fresh block, and finds the edges before
    the attempt, so an edge lookup error can't pass for a refusal."""
    body = "refuse"
    _block(c, body)
    edges = _vertical_edges(c, body)
    before = c("get_body_properties", {"body": body})["volume_mm3"]
    try:
        c("fillet", {"body": body, "radius_mm": 50, "edges": edges})
        refused = False
    except FusionError:
        refused = True
    after = c("get_body_properties", {"body": body})["volume_mm3"]
    return [(body, "bad_fillet_kept_volume", before, after,
             refused and math.isclose(before, after, rel_tol=REL_TOL))]


def run(c=call):
    rows = []
    for build in PARTS:
        try:
            body, expected = build(c)
            rows += check(body, expected, c("get_body_properties", {"body": body}))
            if body == "plate":
                rows += check_export(c, body)
        except FusionError as e:
            # One broken part should not hide the results of the others.
            print("ERROR {}: {}".format(build.__name__, e), file=sys.stderr)
            rows.append((build.__name__, "built_without_error", 1, 0, False))
    try:
        rows += check_refused_fillet(c)
    except FusionError as e:
        print("ERROR check_refused_fillet: {}".format(e), file=sys.stderr)
        rows.append(("refuse", "built_without_error", 1, 0, False))
    return rows


def main():
    try:
        version = call("ping").get("fusion_version", "?")
    except FusionError as e:
        print("Cannot reach the add-in:", e)
        return 2
    print("Fusion", version)
    rows = run()
    for body, what, want, got, ok in rows:
        print("{:5} {:11} {:22} expected {:12.4f} got {:12.4f}".format(
            "PASS" if ok else "FAIL", body, what, want, got))
    failed = sum(not r[-1] for r in rows)
    print("{} of {} checks passed".format(len(rows) - failed, len(rows)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
