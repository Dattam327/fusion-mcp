"""Real-Fusion smoke test: builds two reference parts through the add-in and checks
their geometry against hand-calculated values.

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


def check(name, expected, props):
    rows = []
    vol = props["volume_mm3"]
    ok = math.isclose(vol, expected["volume_mm3"], rel_tol=REL_TOL)
    rows.append((name, "volume_mm3", expected["volume_mm3"], vol, ok))
    size = sorted(props["bounding_box"]["size_mm"])
    for want, got in zip(sorted(expected["size_mm"]), size):
        rows.append((name, "bbox_mm", want, got, abs(want - got) <= ABS_TOL_MM))
    return rows


def run(c=call):
    rows = []
    for build in (plate, cylinder):
        body, expected = build(c)
        rows += check(body, expected, c("get_body_properties", {"body": body}))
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
        print("{:5} {:6} {:11} expected {:12.4f} got {:12.4f}".format(
            "PASS" if ok else "FAIL", body, what, want, got))
    failed = sum(not r[-1] for r in rows)
    print("{} of {} checks passed".format(len(rows) - failed, len(rows)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
