"""Operations that run on Fusion's main thread.

Every length crossing this boundary is in millimetres. Fusion's API works in
centimetres internally, so values are converted here and nowhere else.

Every public op validates its own inputs first, before it touches Fusion, so a
bad value never reaches the API and never leaves a half-built sketch behind.
"""

import adsk.core
import adsk.fusion

import base64
import contextlib
import io
import json
import math
import os
import re
import tempfile
import traceback
import uuid
from pathlib import Path

CM_PER_MM = 0.1
EXPORT_DIR = Path.home() / "Documents" / "FusionMCP" / "exports"


class OpError(Exception):
    """A user-facing error with a clear message (no traceback needed)."""


# ---------------------------------------------------------------- helpers

def _app():
    return adsk.core.Application.get()


def _design():
    app = _app()
    design = adsk.fusion.Design.cast(app.activeProduct)
    if not design and app.activeDocument:
        design = adsk.fusion.Design.cast(
            app.activeDocument.products.itemByProductType("DesignProductType")
        )
    if not design:
        raise OpError("No active Fusion design. Open a design (DESIGN workspace) or call new_design.")
    return design


def _cm(mm):
    return float(mm) * CM_PER_MM


def _mm(cm):
    return round(float(cm) * 10.0, 4)


def _pt(p):
    return [_mm(p.x), _mm(p.y), _mm(p.z)]


def _vec(v):
    return [round(v.x, 5), round(v.y, 5), round(v.z, 5)]


def _val(mm):
    return adsk.core.ValueInput.createByReal(_cm(mm))


def _p3(x_mm, y_mm):
    return adsk.core.Point3D.create(_cm(x_mm), _cm(y_mm), 0)


def _otype(obj):
    return obj.objectType.split("::")[-1]


# ------------------------------------------------------------- validation

SCREENSHOT_MIN_PX = 64
SCREENSHOT_MAX_PX = 4096
LIST_LIMIT_MIN = 1
LIST_LIMIT_MAX = 500
UNDO_MAX = 5
MAX_POLYGON_POINTS = 1000
MAX_NAME_LEN = 100
ALLOW_SCRIPTS_ENV = "FUSION_MCP_ALLOW_SCRIPTS"


def _finite(name, value):
    """Any real number that is not NaN or infinite. Booleans are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpError("{} must be a number".format(name))
    v = float(value)
    if not math.isfinite(v):
        raise OpError("{} must be a finite number".format(name))
    return v


def _positive(name, value):
    v = _finite(name, value)
    if v <= 0:
        raise OpError("{} must be greater than 0".format(name))
    return v


def _int_in(name, value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int):
        raise OpError("{} must be a whole number".format(name))
    if not lo <= value <= hi:
        raise OpError("{} must be between {} and {}".format(name, lo, hi))
    return value


def _bool(name, value):
    if not isinstance(value, bool):
        raise OpError("{} must be true or false".format(name))
    return value


def _name(name, value, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_NAME_LEN:
        raise OpError("{} must be a non-empty string of at most {} characters".format(name, MAX_NAME_LEN))
    return value


def _index_list(name, value):
    """None means 'all'. Otherwise a non-empty list of whole numbers >= 0."""
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise OpError("{} must be a non-empty list of indices, or omitted for all".format(name))
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise OpError("{} must contain only whole numbers >= 0".format(name))
    return value


def _scripts_enabled():
    # Read at call time from Fusion's own process environment (decision 1A).
    return os.environ.get(ALLOW_SCRIPTS_ENV) == "1"


def _all_components():
    return list(_design().allComponents)


def _find_sketch(name):
    names = []
    for comp in _all_components():
        sk = comp.sketches.itemByName(name)
        if sk:
            return sk
        names += [comp.sketches.item(i).name for i in range(comp.sketches.count)]
    raise OpError("No sketch named '{}'. Sketches: {}".format(name, names or "none"))


def _all_bodies():
    out = []
    for comp in _all_components():
        for i in range(comp.bRepBodies.count):
            out.append(comp.bRepBodies.item(i))
    return out


def _find_body(name=None):
    bodies = _all_bodies()
    if name is None:
        if len(bodies) == 1:
            return bodies[0]
        raise OpError("Specify a body. Bodies: {}".format([b.name for b in bodies] or "none"))
    for b in bodies:
        if b.name == name:
            return b
    raise OpError("No body named '{}'. Bodies: {}".format(name, [b.name for b in bodies] or "none"))


_OPERATIONS = {
    "new_body": adsk.fusion.FeatureOperations.NewBodyFeatureOperation,
    "join": adsk.fusion.FeatureOperations.JoinFeatureOperation,
    "cut": adsk.fusion.FeatureOperations.CutFeatureOperation,
    "intersect": adsk.fusion.FeatureOperations.IntersectFeatureOperation,
}


def _operation(name):
    if not isinstance(name, str) or name not in _OPERATIONS:
        raise OpError("operation must be one of {}".format(list(_OPERATIONS)))
    return _OPERATIONS[name]


def _sketch_info(sk):
    origin, xax, yax, zax = sk.transform.getAsCoordinateSystem()
    profiles = []
    for i in range(sk.profiles.count):
        p = sk.profiles.item(i)
        entry = {"index": i, "loops": p.profileLoops.count}
        try:
            ap = p.areaProperties(adsk.fusion.CalculationAccuracy.MediumCalculationAccuracy)
            entry["area_mm2"] = round(ap.area * 100.0, 4)
            entry["centroid_mm"] = _pt(ap.centroid)
        except Exception:  # noqa: BLE001
            pass
        profiles.append(entry)
    return {
        "sketch": sk.name,
        "component": sk.parentComponent.name,
        "curves": sk.sketchCurves.count,
        "lines": sk.sketchCurves.sketchLines.count,
        "profiles": profiles,
        "sketch_frame_world": {
            "origin_mm": _pt(origin),
            "x_axis": _vec(xax),
            "y_axis": _vec(yax),
            "normal": _vec(zax),
        },
    }


def _profiles(sk, indices):
    count = sk.profiles.count
    if count == 0:
        raise OpError("Sketch '{}' has no closed profiles.".format(sk.name))
    if indices is None:
        indices = list(range(count))
    bad = [i for i in indices if not 0 <= int(i) < count]
    if bad:
        raise OpError("Profile index out of range: {} (sketch has {} profiles)".format(bad, count))
    if len(indices) == 1:
        return sk.profiles.item(int(indices[0]))
    coll = adsk.core.ObjectCollection.create()
    for i in indices:
        coll.add(sk.profiles.item(int(i)))
    return coll


def _edges(body, indices):
    coll = adsk.core.ObjectCollection.create()
    if indices is None:
        for i in range(body.edges.count):
            coll.add(body.edges.item(i))
    else:
        for i in indices:
            i = int(i)
            if not 0 <= i < body.edges.count:
                raise OpError("Edge index {} out of range (body has {} edges)".format(i, body.edges.count))
            coll.add(body.edges.item(i))
    return coll


def _bbox(bb):
    mn, mx = _pt(bb.minPoint), _pt(bb.maxPoint)
    return {"min_mm": mn, "max_mm": mx, "size_mm": [round(b - a, 4) for a, b in zip(mn, mx)]}


# -------------------------------------------------------------- document

def ping():
    app = _app()
    out = {"fusion_version": app.version, "document": None, "scripts_enabled": _scripts_enabled()}
    if app.activeDocument:
        out["document"] = app.activeDocument.name
        try:
            d = _design()
            out["design_type"] = (
                "parametric" if d.designType == adsk.fusion.DesignTypes.ParametricDesignType else "direct"
            )
            out["default_length_units"] = d.unitsManager.defaultLengthUnits
        except OpError:
            pass
    return out


def new_design():
    app = _app()
    app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    d = _design()
    d.designType = adsk.fusion.DesignTypes.ParametricDesignType
    return ping()


def get_design_info():
    d = _design()
    comps = []
    for comp in _all_components():
        comps.append({
            "name": comp.name,
            "bodies": [
                {"name": comp.bRepBodies.item(i).name, "visible": comp.bRepBodies.item(i).isVisible}
                for i in range(comp.bRepBodies.count)
            ],
            "sketches": [comp.sketches.item(i).name for i in range(comp.sketches.count)],
        })
    timeline = []
    if d.designType == adsk.fusion.DesignTypes.ParametricDesignType:
        tl = d.timeline
        for i in range(tl.count):
            item = tl.item(i)
            ent = item.entity
            timeline.append({
                "index": i,
                "name": item.name,
                "type": _otype(ent) if ent else None,
                "suppressed": item.isSuppressed,
            })
    return {
        **ping(),
        "components": comps,
        "timeline": timeline,
        "user_parameters": _params(user_only=True),
    }


# --------------------------------------------------------------- sketches

def create_sketch(plane="XY", offset_mm=0, body=None, face_index=None, name=None):
    offset_mm = _finite("offset_mm", offset_mm)
    _name("body", body, required=False)
    _name("name", name, required=False)
    if face_index is not None:
        _int_in("face_index", face_index, 0, 10 ** 6)
    if body is None and (not isinstance(plane, str) or plane.upper() not in ("XY", "XZ", "YZ")):
        raise OpError("plane must be XY, XZ or YZ")
    d = _design()
    root = d.rootComponent
    if body is not None:
        b = _find_body(body)
        if face_index is None:
            raise OpError("face_index is required when sketching on a body face (see list_faces).")
        fi = int(face_index)
        if not 0 <= fi < b.faces.count:
            raise OpError("face_index {} out of range (body has {} faces)".format(fi, b.faces.count))
        face = b.faces.item(fi)
        if _otype(face.geometry) != "Plane":
            raise OpError("Face {} is {}, not planar.".format(fi, _otype(face.geometry)))
        comp, target = b.parentComponent, face
    else:
        planes = {
            "XY": root.xYConstructionPlane,
            "XZ": root.xZConstructionPlane,
            "YZ": root.yZConstructionPlane,
        }
        key = str(plane).upper()
        if key not in planes:
            raise OpError("plane must be XY, XZ or YZ")
        comp, target = root, planes[key]
        if offset_mm:
            pin = root.constructionPlanes.createInput()
            pin.setByOffset(planes[key], _val(offset_mm))
            target = root.constructionPlanes.add(pin)
    sk = comp.sketches.add(target)
    if name:
        sk.name = name
    return _sketch_info(sk)


def get_sketch(sketch):
    _name("sketch", sketch)
    return _sketch_info(_find_sketch(sketch))


def sketch_rectangle(sketch, x_mm, y_mm, width_mm, height_mm, centered=True):
    _name("sketch", sketch)
    x_mm, y_mm = _finite("x_mm", x_mm), _finite("y_mm", y_mm)
    width_mm, height_mm = _positive("width_mm", width_mm), _positive("height_mm", height_mm)
    _bool("centered", centered)
    sk = _find_sketch(sketch)
    lines = sk.sketchCurves.sketchLines
    if centered:
        lines.addCenterPointRectangle(
            _p3(x_mm, y_mm), _p3(x_mm + width_mm / 2.0, y_mm + height_mm / 2.0)
        )
    else:
        lines.addTwoPointRectangle(_p3(x_mm, y_mm), _p3(x_mm + width_mm, y_mm + height_mm))
    return _sketch_info(sk)


def sketch_circle(sketch, cx_mm, cy_mm, diameter_mm):
    _name("sketch", sketch)
    cx_mm, cy_mm = _finite("cx_mm", cx_mm), _finite("cy_mm", cy_mm)
    diameter_mm = _positive("diameter_mm", diameter_mm)
    sk = _find_sketch(sketch)
    sk.sketchCurves.sketchCircles.addByCenterRadius(_p3(cx_mm, cy_mm), _cm(diameter_mm / 2.0))
    return _sketch_info(sk)


def _validate_points(points_mm):
    if not isinstance(points_mm, list) or not 3 <= len(points_mm) <= MAX_POLYGON_POINTS:
        raise OpError("points_mm must be a list of 3 to {} [x, y] points".format(MAX_POLYGON_POINTS))
    pts = []
    for i, p in enumerate(points_mm):
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise OpError("points_mm[{}] must be an [x, y] pair".format(i))
        pts.append((_finite("points_mm[{}][0]".format(i), p[0]), _finite("points_mm[{}][1]".format(i), p[1])))
    for i in range(len(pts)):
        if pts[i] == pts[(i + 1) % len(pts)]:
            raise OpError("points_mm[{}] repeats the next point; that would make a zero-length edge".format(i))
    return pts


def sketch_polygon(sketch, points_mm):
    _name("sketch", sketch)
    points_mm = _validate_points(points_mm)
    sk = _find_sketch(sketch)
    lines = sk.sketchCurves.sketchLines
    pts = [_p3(p[0], p[1]) for p in points_mm]
    first = lines.addByTwoPoints(pts[0], pts[1])
    prev = first
    for p in pts[2:]:
        prev = lines.addByTwoPoints(prev.endSketchPoint, p)
    lines.addByTwoPoints(prev.endSketchPoint, first.startSketchPoint)
    return _sketch_info(sk)


def sketch_line(sketch, x1_mm, y1_mm, x2_mm, y2_mm, construction=False):
    _name("sketch", sketch)
    x1_mm, y1_mm = _finite("x1_mm", x1_mm), _finite("y1_mm", y1_mm)
    x2_mm, y2_mm = _finite("x2_mm", x2_mm), _finite("y2_mm", y2_mm)
    _bool("construction", construction)
    if (x1_mm, y1_mm) == (x2_mm, y2_mm):
        raise OpError("Line start and end are the same point")
    sk = _find_sketch(sketch)
    line = sk.sketchCurves.sketchLines.addByTwoPoints(_p3(x1_mm, y1_mm), _p3(x2_mm, y2_mm))
    line.isConstruction = bool(construction)
    info = _sketch_info(sk)
    info["line_index"] = sk.sketchCurves.sketchLines.count - 1
    return info


def sketch_arc(sketch, cx_mm, cy_mm, start_x_mm, start_y_mm, sweep_deg):
    _name("sketch", sketch)
    cx_mm, cy_mm = _finite("cx_mm", cx_mm), _finite("cy_mm", cy_mm)
    start_x_mm, start_y_mm = _finite("start_x_mm", start_x_mm), _finite("start_y_mm", start_y_mm)
    sweep_deg = _finite("sweep_deg", sweep_deg)
    if sweep_deg == 0 or abs(sweep_deg) > 360:
        raise OpError("sweep_deg must be non-zero and between -360 and 360")
    if (cx_mm, cy_mm) == (start_x_mm, start_y_mm):
        raise OpError("Arc start point cannot be the center (radius would be 0)")
    sk = _find_sketch(sketch)
    sk.sketchCurves.sketchArcs.addByCenterStartSweep(
        _p3(cx_mm, cy_mm), _p3(start_x_mm, start_y_mm), math.radians(float(sweep_deg))
    )
    return _sketch_info(sk)


# --------------------------------------------------------------- features

def _name_new_bodies(feat, body_name):
    names = []
    for i in range(feat.bodies.count):
        b = feat.bodies.item(i)
        if body_name:
            b.name = body_name if feat.bodies.count == 1 else "{}_{}".format(body_name, i + 1)
        names.append(b.name)
    return names


def extrude(sketch, distance_mm=None, operation="new_body", profiles=None,
            symmetric=False, through_all=False, flip=False, body_name=None):
    _name("sketch", sketch)
    op = _operation(operation)
    profiles = _index_list("profiles", profiles)
    for flag, value in (("symmetric", symmetric), ("through_all", through_all), ("flip", flip)):
        _bool(flag, value)
    _name("body_name", body_name, required=False)
    if distance_mm is not None:
        distance_mm = _positive("distance_mm", distance_mm)
    elif not through_all:
        raise OpError("Give distance_mm or set through_all=true.")
    sk = _find_sketch(sketch)
    comp = sk.parentComponent
    exts = comp.features.extrudeFeatures

    def build(flipped):
        inp = exts.createInput(_profiles(sk, profiles), op)
        direction = (adsk.fusion.ExtentDirections.NegativeExtentDirection if flipped
                     else adsk.fusion.ExtentDirections.PositiveExtentDirection)
        if through_all:
            if symmetric:
                inp.setTwoSidesExtent(adsk.fusion.ThroughAllExtentDefinition.create(),
                                      adsk.fusion.ThroughAllExtentDefinition.create())
            else:
                inp.setOneSideExtent(adsk.fusion.ThroughAllExtentDefinition.create(), direction)
        elif symmetric:
            inp.setSymmetricExtent(_val(distance_mm), True)
        else:
            inp.setOneSideExtent(
                adsk.fusion.DistanceExtentDefinition.create(_val(distance_mm)), direction)
        return inp

    flipped_auto = False
    try:
        feat = exts.add(build(bool(flip)))
    except RuntimeError:
        # A cut from a sketch on a body's face points away from the body by
        # default and hits nothing. Try the other way before giving up.
        if operation != "cut" or symmetric:
            raise
        feat = exts.add(build(not flip))
        flipped_auto = True
    out = {"feature": feat.name, "bodies": _name_new_bodies(feat, body_name if operation == "new_body" else None)}
    if flipped_auto:
        out["note"] = "Cut direction was flipped automatically because the requested direction hit no body."
    return out


def revolve(sketch, axis="X", angle_deg=360, operation="new_body", profiles=None, body_name=None):
    _name("sketch", sketch)
    op = _operation(operation)
    profiles = _index_list("profiles", profiles)
    _name("body_name", body_name, required=False)
    angle_deg = _finite("angle_deg", angle_deg)
    if not 0 < angle_deg <= 360:
        raise OpError("angle_deg must be greater than 0 and at most 360")
    axis_match = re.fullmatch(r"(?i)\s*(x|y|z|line:(\d{1,6}))\s*", axis) if isinstance(axis, str) else None
    if not axis_match:
        raise OpError("axis must be X, Y, Z (world) or 'line:<index>' (a line in this sketch)")
    sk = _find_sketch(sketch)
    comp = sk.parentComponent
    if axis_match.group(2) is None:
        root = _design().rootComponent
        axis_ent = {"X": root.xConstructionAxis, "Y": root.yConstructionAxis,
                    "Z": root.zConstructionAxis}[axis_match.group(1).upper()]
    else:
        idx = int(axis_match.group(2))
        if idx >= sk.sketchCurves.sketchLines.count:
            raise OpError("No sketch line {} in '{}'".format(idx, sk.name))
        axis_ent = sk.sketchCurves.sketchLines.item(idx)
    revs = comp.features.revolveFeatures
    inp = revs.createInput(_profiles(sk, profiles), axis_ent, op)
    inp.setAngleExtent(False, adsk.core.ValueInput.createByString("{} deg".format(float(angle_deg))))
    feat = revs.add(inp)
    return {"feature": feat.name, "bodies": _name_new_bodies(feat, body_name if operation == "new_body" else None)}


def cut_hole(sketch, cx_mm, cy_mm, diameter_mm, depth_mm=None, flip=False):
    """Circle + cut extrude of only that circle's profile."""
    _name("sketch", sketch)
    cx_mm, cy_mm = _finite("cx_mm", cx_mm), _finite("cy_mm", cy_mm)
    diameter_mm = _positive("diameter_mm", diameter_mm)
    if depth_mm is not None:
        depth_mm = _positive("depth_mm", depth_mm)
    _bool("flip", flip)
    sk = _find_sketch(sketch)
    circle = sk.sketchCurves.sketchCircles.addByCenterRadius(_p3(cx_mm, cy_mm), _cm(diameter_mm / 2.0))
    idx = None
    for i in range(sk.profiles.count):
        p = sk.profiles.item(i)
        if p.profileLoops.count != 1:
            continue
        loop = p.profileLoops.item(0)
        for j in range(loop.profileCurves.count):
            if loop.profileCurves.item(j).sketchEntity == circle:
                idx = i
                break
        if idx is not None:
            break
    if idx is None:
        raise OpError("Could not isolate the hole profile. The circle may overlap other sketch curves.")
    res = extrude(sketch, distance_mm=depth_mm, operation="cut", profiles=[idx],
                  through_all=depth_mm is None, flip=flip)
    res["hole_profile_index"] = idx
    return res


def fillet(body, radius_mm, edges=None):
    _name("body", body)
    radius_mm = _positive("radius_mm", radius_mm)
    edges = _index_list("edges", edges)
    b = _find_body(body)
    fs = b.parentComponent.features.filletFeatures
    inp = fs.createInput()
    coll = _edges(b, edges)
    try:
        inp.edgeSetInputs.addConstantRadiusEdgeSet(coll, _val(radius_mm), True)
    except AttributeError:
        inp.addConstantRadiusEdgeSet(coll, _val(radius_mm), True)
    feat = fs.add(inp)
    return {"feature": feat.name, "edges_filleted": coll.count}


def chamfer(body, distance_mm, edges=None):
    _name("body", body)
    distance_mm = _positive("distance_mm", distance_mm)
    edges = _index_list("edges", edges)
    b = _find_body(body)
    cs = b.parentComponent.features.chamferFeatures
    coll = _edges(b, edges)
    try:
        inp = cs.createInput2()
        inp.chamferEdgeSets.addEqualDistanceChamferEdgeSet(coll, _val(distance_mm), True)
    except AttributeError:
        inp = cs.createInput(coll, True)
        inp.setToEqualDistance(_val(distance_mm))
    feat = cs.add(inp)
    return {"feature": feat.name, "edges_chamfered": coll.count}


def undo_last_feature(count=1):
    # Decision 3A: at most UNDO_MAX timeline items per call, so one bad call
    # can never wipe a whole design.
    count = _int_in("count", count, 1, UNDO_MAX)
    d = _design()
    if d.designType != adsk.fusion.DesignTypes.ParametricDesignType:
        raise OpError("undo_last_feature needs a parametric design (timeline).")
    tl = d.timeline
    removed = []
    for _ in range(int(count)):
        if tl.count == 0:
            break
        item = tl.item(tl.count - 1)
        name = item.name
        ent = item.entity
        ok = ent.deleteMe() if ent else item.deleteMe()
        if not ok:
            raise OpError("Fusion refused to delete '{}'".format(name))
        removed.append(name)
    return {"removed": removed, "timeline_count": tl.count}


# ---------------------------------------------------------------- inspect

def list_edges(body=None, limit=200):
    _name("body", body, required=False)
    limit = _int_in("limit", limit, LIST_LIMIT_MIN, LIST_LIMIT_MAX)
    b = _find_body(body)
    out = []
    for i in range(min(b.edges.count, int(limit))):
        e = b.edges.item(i)
        geom = e.geometry
        info = {"index": i, "type": _otype(geom), "length_mm": _mm(e.length)}
        ev = e.evaluator
        ok, s, t = ev.getParameterExtents()
        if ok:
            ok2, mid = ev.getPointAtParameter((s + t) / 2.0)
            if ok2:
                info["mid_mm"] = _pt(mid)
        if e.startVertex and e.endVertex and e.startVertex != e.endVertex:
            info["start_mm"] = _pt(e.startVertex.geometry)
            info["end_mm"] = _pt(e.endVertex.geometry)
        if hasattr(geom, "radius"):
            info["radius_mm"] = _mm(geom.radius)
        out.append(info)
    return {"body": b.name, "edge_count": b.edges.count, "edges": out}


def list_faces(body=None, limit=200):
    _name("body", body, required=False)
    limit = _int_in("limit", limit, LIST_LIMIT_MIN, LIST_LIMIT_MAX)
    b = _find_body(body)
    out = []
    for i in range(min(b.faces.count, int(limit))):
        f = b.faces.item(i)
        geom = f.geometry
        info = {"index": i, "type": _otype(geom), "area_mm2": round(f.area * 100.0, 4),
                "centroid_mm": _pt(f.centroid)}
        ok, n = f.evaluator.getNormalAtPoint(f.pointOnFace)
        if ok:
            info["normal"] = _vec(n)
        if hasattr(geom, "radius"):
            info["radius_mm"] = _mm(geom.radius)
        out.append(info)
    return {"body": b.name, "face_count": b.faces.count, "faces": out}


def get_body_properties(body=None):
    _name("body", body, required=False)
    b = _find_body(body)
    pp = b.getPhysicalProperties(adsk.fusion.CalculationAccuracy.HighCalculationAccuracy)
    return {
        "body": b.name,
        "component": b.parentComponent.name,
        "material": b.material.name if b.material else None,
        "volume_mm3": round(pp.volume * 1000.0, 4),
        "surface_area_mm2": round(pp.area * 100.0, 4),
        "mass_g": round(pp.mass * 1000.0, 4),
        "density_g_per_cm3": round(pp.density * 1000.0, 4),
        "center_of_mass_mm": _pt(pp.centerOfMass),
        "bounding_box": _bbox(b.boundingBox),
        "faces": b.faces.count,
        "edges": b.edges.count,
        "is_solid": b.isSolid,
    }


def _params(user_only=False):
    d = _design()
    coll = d.userParameters if user_only else d.allParameters
    out = []
    for i in range(coll.count):
        p = coll.item(i)
        out.append({
            "name": p.name,
            "expression": p.expression,
            "unit": p.unit,
            "comment": p.comment,
            "user": _otype(p) == "UserParameter",
        })
    return out


def list_parameters(user_only=False):
    return {"parameters": _params(_bool("user_only", user_only))}


def set_parameter(name, expression, unit="mm", comment=""):
    d = _design()
    p = d.allParameters.itemByName(name)
    if p:
        p.expression = str(expression)
        created = False
    else:
        p = d.userParameters.add(name, adsk.core.ValueInput.createByString(str(expression)), unit, comment)
        if not p:
            raise OpError("Fusion rejected parameter '{}'".format(name))
        created = True
    return {"name": p.name, "expression": p.expression, "unit": p.unit, "created": created}


# ------------------------------------------------------------------ output

def _safe_name(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_") or "design"


_EXPORT_EXT = {"step": ".step", "stp": ".step", "stl": ".stl", "f3d": ".f3d", "iges": ".igs", "igs": ".igs"}


def _export_target(fmt, path, overwrite, default_base):
    """Decision 2A. Returns the file to write, always inside EXPORT_DIR.

    `path` may be a file name, a relative path under EXPORT_DIR, or an absolute
    path that already points inside EXPORT_DIR. Anything that would land outside
    it (.. segments, absolute paths elsewhere, symlinks out) is refused, and an
    existing file is never replaced unless overwrite is true."""
    if not isinstance(fmt, str) or fmt.lower() not in _EXPORT_EXT:
        raise OpError("format must be step, stl, f3d or iges")
    ext = _EXPORT_EXT[fmt.lower()]
    _bool("overwrite", overwrite)
    root = EXPORT_DIR.resolve()

    if path is None:
        candidate = root / (_safe_name(default_base) + ext)
    else:
        if not isinstance(path, str) or not path.strip():
            raise OpError("path must be a non-empty string, or omitted")
        if "\x00" in path or len(path) > 260:
            raise OpError("path is not a valid file name")
        # Split on both separators so Windows-style '..\\' is caught on every OS.
        if any(part == ".." for part in re.split(r"[\\/]+", path)) or path.strip().startswith("~"):
            raise OpError("path may not contain '..' or '~'; exports stay in {}".format(EXPORT_DIR))
        p = Path(path)
        candidate = p if p.is_absolute() else root / p
        if candidate.suffix.lower() != ext and not (ext == ".step" and candidate.suffix.lower() == ".stp"):
            candidate = candidate.with_suffix(ext)

    target = candidate.resolve()  # follows any symlinks, so links that point out are caught
    if target == root or not target.is_relative_to(root):
        raise OpError("Exports must stay inside {}".format(EXPORT_DIR))
    if target.is_dir():
        raise OpError("{} is a folder, not a file".format(target.name))
    if target.exists() and not overwrite:
        raise OpError("{} already exists. Pass overwrite=true to replace it.".format(target.relative_to(root)))
    return target, ext


def export(format="step", path=None, body=None, overwrite=False):
    _name("body", body, required=False)
    app = _app()
    default_base = body or (app.activeDocument.name if app.activeDocument else "design")
    out, ext = _export_target(format, path, overwrite, default_base)
    d = _design()
    out.parent.mkdir(parents=True, exist_ok=True)
    em = d.exportManager
    root = d.rootComponent
    if ext == ".step":
        opts = em.createSTEPExportOptions(str(out), root)
    elif ext == ".igs":
        opts = em.createIGESExportOptions(str(out), root)
    elif ext == ".f3d":
        opts = em.createFusionArchiveExportOptions(str(out), root)
    else:
        target = _find_body(body) if body else root
        opts = em.createSTLExportOptions(target, str(out))
        opts.isBinaryFormat = True
        opts.meshRefinement = adsk.fusion.MeshRefinementSettings.MeshRefinementMedium
    if not em.execute(opts):
        raise OpError("Fusion export failed")
    return {"path": str(out), "bytes": out.stat().st_size if out.exists() else None}


_VIEWS = {
    "iso": "IsoTopRightViewOrientation",
    "iso_left": "IsoTopLeftViewOrientation",
    "front": "FrontViewOrientation",
    "back": "BackViewOrientation",
    "top": "TopViewOrientation",
    "bottom": "BottomViewOrientation",
    "left": "LeftViewOrientation",
    "right": "RightViewOrientation",
}


def screenshot(view="iso", width=1280, height=800):
    if not isinstance(view, str) or (view != "current" and view not in _VIEWS):
        raise OpError("view must be one of {} or 'current'".format(list(_VIEWS)))
    width = _int_in("width", width, SCREENSHOT_MIN_PX, SCREENSHOT_MAX_PX)
    height = _int_in("height", height, SCREENSHOT_MIN_PX, SCREENSHOT_MAX_PX)
    app = _app()
    vp = app.activeViewport
    if not vp:
        raise OpError("No active viewport")
    if view != "current":
        cam = vp.camera
        cam.viewOrientation = getattr(adsk.core.ViewOrientations, _VIEWS[view])
        cam.isSmoothTransition = False
        cam.isFitView = True
        vp.camera = cam
    vp.refresh()
    adsk.doEvents()
    tmp = Path(tempfile.gettempdir()) / "fusion_mcp_{}.png".format(uuid.uuid4().hex)
    try:
        if not vp.saveAsImageFile(str(tmp), int(width), int(height)):
            raise OpError("Fusion could not capture the viewport")
        data = tmp.read_bytes()
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"png_base64": base64.b64encode(data).decode("ascii"), "view": view}


def run_script(code):
    # Decision 1A: off unless Fusion was started with FUSION_MCP_ALLOW_SCRIPTS=1.
    if not _scripts_enabled():
        raise OpError(
            "run_script is turned off. To allow it, set the environment variable "
            "{}=1 and restart Fusion.".format(ALLOW_SCRIPTS_ENV))
    if not isinstance(code, str) or not code.strip():
        raise OpError("code must be a non-empty string")
    app = _app()
    try:
        design = _design()
        root = design.rootComponent
    except OpError:
        design = root = None
    ns = {
        "adsk": adsk, "app": app, "ui": app.userInterface,
        "design": design, "root": root, "mm": _cm, "result": None,
    }
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            exec(compile(code, "<claude_script>", "exec"), ns)  # noqa: S102
    except Exception:  # noqa: BLE001
        raise OpError("Script raised an error.\nstdout:\n{}\n{}".format(
            buf.getvalue()[-5000:], traceback.format_exc(limit=8)))
    result = ns.get("result")
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {"stdout": buf.getvalue()[-20000:], "result": result}


DISPATCH = {
    f.__name__: f for f in [
        ping, new_design, get_design_info,
        create_sketch, get_sketch, sketch_rectangle, sketch_circle, sketch_polygon,
        sketch_line, sketch_arc,
        extrude, revolve, cut_hole, fillet, chamfer, undo_last_feature,
        list_edges, list_faces, get_body_properties, list_parameters, set_parameter,
        export, screenshot, run_script,
    ]
}


def dispatch(op, params):
    import inspect
    fn = DISPATCH[op]
    try:
        inspect.signature(fn).bind(**params)
    except TypeError as e:
        raise OpError("Bad parameters for {}: {}".format(op, e))
    return fn(**params)
