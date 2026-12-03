"""MCP server that lets Claude drive Autodesk Fusion through the FusionMCP add-in."""

import base64
import sys
from typing import Literal, Optional

try:  # mcp SDK 2.x
    from mcp.server.mcpserver import Image
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP, Image

from .bridge import FusionError, call

INSTRUCTIONS = """\
Controls a live Autodesk Fusion design through the FusionMCP add-in.

Rules of the road:
- All lengths are millimetres, all angles degrees.
- Workflow: create_sketch -> draw (sketch_rectangle/circle/polygon/line/arc) -> extrude or revolve.
  Sketch tools return the sketch's closed profiles with their area and loop count; pass profile
  indices to extrude/revolve when a sketch has more than one profile (a ring is the profile with
  2 loops; the inner disk has 1).
- Sketch x/y are in the sketch's own frame. On XY that matches world X/Y. On XZ, sketch y maps to
  world -Z. On a body face, use the returned sketch_frame_world to map coordinates.
- Holes: create_sketch on a body face, then cut_hole. Cuts auto-flip if the first direction hits nothing.
- Edge and face indices change after every feature. Call list_edges/list_faces again before
  picking indices for fillet/chamfer/create_sketch.
- After building something, call screenshot to check it visually and get_body_properties to check
  dimensions. Fix mistakes with undo_last_feature (at most 5 items per call).
- Sizes must be finite and greater than 0. Invalid values are rejected before Fusion is touched.
- export writes only inside ~/Documents/FusionMCP/exports/ and never replaces a file unless
  overwrite=true. Ask the user before overwriting.
- run_script is the escape hatch for anything the other tools do not cover (patterns, shells,
  lofts, sweeps, joints, materials). It is OFF unless the user started Fusion with
  FUSION_MCP_ALLOW_SCRIPTS=1; fusion_status reports scripts_enabled. If it is off, tell the user
  rather than working around it. The namespace has adsk, app, ui, design, root, and mm(), which
  converts mm to Fusion's internal cm. Set `result` to return data.
"""

mcp = FastMCP("fusion360", instructions=INSTRUCTIONS)

Plane = Literal["XY", "XZ", "YZ"]
Operation = Literal["new_body", "join", "cut", "intersect"]


# ---------------------------------------------------------------- document

@mcp.tool()
def fusion_status() -> dict:
    """Check the connection to Fusion. Returns Fusion version, active document, design type, units,
    and scripts_enabled (whether run_script is allowed)."""
    return call("ping")


@mcp.tool()
def new_design() -> dict:
    """Open a new, empty parametric Fusion design and make it active."""
    return call("new_design")


@mcp.tool()
def get_design_info() -> dict:
    """Summarize the active design: components with their bodies and sketches, the timeline, and user parameters."""
    return call("get_design_info")


# ---------------------------------------------------------------- sketches

@mcp.tool()
def create_sketch(
    plane: Plane = "XY",
    offset_mm: float = 0,
    body: Optional[str] = None,
    face_index: Optional[int] = None,
    name: Optional[str] = None,
) -> dict:
    """Create a sketch on a world plane (optionally offset along its normal), or on a planar face of a body
    (give body + face_index from list_faces). Returns the sketch name and its frame in world coordinates."""
    return call("create_sketch", dict(plane=plane, offset_mm=offset_mm, body=body,
                                      face_index=face_index, name=name))


@mcp.tool()
def get_sketch(sketch: str) -> dict:
    """Get a sketch's profiles (index, area, loops, centroid) and frame."""
    return call("get_sketch", dict(sketch=sketch))


@mcp.tool()
def sketch_rectangle(sketch: str, x_mm: float, y_mm: float, width_mm: float, height_mm: float,
                     centered: bool = True) -> dict:
    """Draw a rectangle. With centered=true, (x, y) is the center; otherwise it is the lower-left corner."""
    return call("sketch_rectangle", dict(sketch=sketch, x_mm=x_mm, y_mm=y_mm, width_mm=width_mm,
                                         height_mm=height_mm, centered=centered))


@mcp.tool()
def sketch_circle(sketch: str, cx_mm: float, cy_mm: float, diameter_mm: float) -> dict:
    """Draw a circle by center and diameter."""
    return call("sketch_circle", dict(sketch=sketch, cx_mm=cx_mm, cy_mm=cy_mm, diameter_mm=diameter_mm))


@mcp.tool()
def sketch_polygon(sketch: str, points_mm: list[list[float]]) -> dict:
    """Draw a closed polygon through [[x, y], ...] points (at least 3). Use it for hexagons, slots
    built from lines, L-brackets, and any straight-edged outline."""
    return call("sketch_polygon", dict(sketch=sketch, points_mm=points_mm))


@mcp.tool()
def sketch_line(sketch: str, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float,
                construction: bool = False) -> dict:
    """Draw a single line. Set construction=true for a revolve axis. Returns line_index for revolve(axis='line:<i>')."""
    return call("sketch_line", dict(sketch=sketch, x1_mm=x1_mm, y1_mm=y1_mm, x2_mm=x2_mm, y2_mm=y2_mm,
                                    construction=construction))


@mcp.tool()
def sketch_arc(sketch: str, cx_mm: float, cy_mm: float, start_x_mm: float, start_y_mm: float,
               sweep_deg: float) -> dict:
    """Draw an arc from a center, a start point, and a sweep angle (positive is counterclockwise)."""
    return call("sketch_arc", dict(sketch=sketch, cx_mm=cx_mm, cy_mm=cy_mm, start_x_mm=start_x_mm,
                                   start_y_mm=start_y_mm, sweep_deg=sweep_deg))


# ---------------------------------------------------------------- features

@mcp.tool()
def extrude(
    sketch: str,
    distance_mm: Optional[float] = None,
    operation: Operation = "new_body",
    profiles: Optional[list[int]] = None,
    symmetric: bool = False,
    through_all: bool = False,
    flip: bool = False,
    body_name: Optional[str] = None,
) -> dict:
    """Extrude sketch profiles. profiles=None uses every profile. symmetric=true makes distance_mm the
    total thickness centered on the sketch. flip=true extrudes along the negative sketch normal.
    body_name names the new body (new_body only)."""
    return call("extrude", dict(sketch=sketch, distance_mm=distance_mm, operation=operation,
                                profiles=profiles, symmetric=symmetric, through_all=through_all,
                                flip=flip, body_name=body_name))


@mcp.tool()
def revolve(
    sketch: str,
    axis: str = "X",
    angle_deg: float = 360,
    operation: Operation = "new_body",
    profiles: Optional[list[int]] = None,
    body_name: Optional[str] = None,
) -> dict:
    """Revolve profiles around a world axis ('X', 'Y', 'Z') or a line in the same sketch ('line:<index>').
    The profile must not cross the axis."""
    return call("revolve", dict(sketch=sketch, axis=axis, angle_deg=angle_deg, operation=operation,
                                profiles=profiles, body_name=body_name))


@mcp.tool()
def cut_hole(sketch: str, cx_mm: float, cy_mm: float, diameter_mm: float,
             depth_mm: Optional[float] = None, flip: bool = False) -> dict:
    """Cut a round hole: draws a circle in the sketch and cuts only that circle. depth_mm=None cuts through all."""
    return call("cut_hole", dict(sketch=sketch, cx_mm=cx_mm, cy_mm=cy_mm, diameter_mm=diameter_mm,
                                 depth_mm=depth_mm, flip=flip))


@mcp.tool()
def fillet(body: str, radius_mm: float, edges: Optional[list[int]] = None) -> dict:
    """Round edges of a body with a constant radius. edges=None fillets every edge; otherwise pass
    indices from list_edges."""
    return call("fillet", dict(body=body, radius_mm=radius_mm, edges=edges))


@mcp.tool()
def chamfer(body: str, distance_mm: float, edges: Optional[list[int]] = None) -> dict:
    """Equal-distance chamfer. edges=None chamfers every edge; otherwise pass indices from list_edges."""
    return call("chamfer", dict(body=body, distance_mm=distance_mm, edges=edges))


@mcp.tool()
def undo_last_feature(count: int = 1) -> dict:
    """Delete the last `count` items (1 to 5) from the timeline (features, sketches, planes)."""
    return call("undo_last_feature", dict(count=count))


# ---------------------------------------------------------------- inspect

@mcp.tool()
def list_edges(body: Optional[str] = None, limit: int = 200) -> dict:
    """List a body's edges with index, type, length, midpoint, endpoints and radius. limit is 1 to 500."""
    return call("list_edges", dict(body=body, limit=limit))


@mcp.tool()
def list_faces(body: Optional[str] = None, limit: int = 200) -> dict:
    """List a body's faces with index, surface type, area, centroid, normal and radius. limit is 1 to 500."""
    return call("list_faces", dict(body=body, limit=limit))


@mcp.tool()
def get_body_properties(body: Optional[str] = None) -> dict:
    """Volume, surface area, mass, material, center of mass and bounding box of a body."""
    return call("get_body_properties", dict(body=body))


@mcp.tool()
def list_parameters(user_only: bool = False) -> dict:
    """List design parameters (name, expression, unit)."""
    return call("list_parameters", dict(user_only=user_only))


@mcp.tool()
def set_parameter(name: str, expression: str, unit: str = "mm", comment: str = "") -> dict:
    """Change a parameter's expression, or create a user parameter if it does not exist
    (e.g. name='wall', expression='3 mm')."""
    return call("set_parameter", dict(name=name, expression=expression, unit=unit, comment=comment))


# ---------------------------------------------------------------- output

@mcp.tool()
def export(format: Literal["step", "stl", "f3d", "iges"] = "step", path: Optional[str] = None,
           body: Optional[str] = None, overwrite: bool = False) -> dict:
    """Export the design (or one body, for STL) into ~/Documents/FusionMCP/exports/.
    path is a file name or a subfolder path inside that folder (e.g. 'bracket' or 'jobs/bracket.step');
    '..', '~' and locations outside the folder are refused. The extension is set from format.
    An existing file is never replaced unless overwrite=true; confirm with the user first."""
    return call("export", dict(format=format, path=path, body=body, overwrite=overwrite))


@mcp.tool()
def screenshot(
    view: Literal["iso", "iso_left", "front", "back", "top", "bottom", "left", "right", "current"] = "iso",
    width: int = 1280,
    height: int = 800,
) -> Image:
    """Capture the Fusion viewport as an image so you can see the model. Fits the view unless
    view='current'. width and height are 64 to 4096 px."""
    res = call("screenshot", dict(view=view, width=width, height=height))
    return Image(data=base64.b64decode(res["png_base64"]), format="png")


@mcp.tool()
def run_script(code: str, timeout_s: int = 120) -> dict:
    """Run Python inside Fusion for anything the other tools miss. OFF unless the user started Fusion
    with FUSION_MCP_ALLOW_SCRIPTS=1 (see fusion_status.scripts_enabled); if off, tell the user instead
    of working around it. Globals: adsk, app, ui, design, root, mm(x) (mm to cm). print() output and
    the `result` variable are returned. Fusion lengths are cm. timeout_s is clamped to 1 to 300."""
    return call("run_script", dict(code=code), timeout=timeout_s)


def _check():
    try:
        print(call("ping"))
        return 0
    except FusionError as e:
        print("Not connected: {}".format(e), file=sys.stderr)
        return 1


def main():
    if "--check" in sys.argv[1:]:
        sys.exit(_check())
    mcp.run()


if __name__ == "__main__":
    main()
