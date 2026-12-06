#!/usr/bin/env python3
"""Check a solver's output/ folder against the round-2 output format (format only, not accuracy).

  python check_output.py path/to/output [--video path/to/input.mp4] [--variant blender|openusd|any] [--json]

Checks: required files; manifest fields, unique ids, parent/relation targets; camera.json has one valid
entry per video frame; render.mp4 matches the video's frame count, size and rate; particle arrays;
that every manifest scene_path resolves in the scene file (USD via pxr, .blend via `blender`, .glb via trimesh)
with a bbox close to the declared bbox_m, and that no render-visible geometry is left out of the manifest.
Meters are required in every variant (Blender scale_length 1, USD metersPerUnit 1, manifest units "m").
Timeline and camera rules that only the Blender or OpenUSD prompt states (Blender frames 1..N and an object
`Camera` matching camera.json; USD time codes 0..N-1 and a stage upAxis matching the manifest) are errors
for that --variant and warnings otherwise (default: any). Exit code 1 if any error.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REQUIRED = ("id", "name", "description", "parent", "scene_path", "type", "material", "mass_kg",
            "density_kg_m3", "bbox_m")

BLENDER_SCRIPT = r"""
import bpy, json, sys
from mathutils import Vector
out = sys.argv[sys.argv.index("--") + 1]
f0 = int(sys.argv[sys.argv.index("--") + 2])
bpy.context.scene.frame_set(f0)
dg = bpy.context.evaluated_depsgraph_get()
res = {}
def tree(o):
    yield o
    for c in o.children_recursive:
        yield c
for o in bpy.data.objects:
    if True:
        pts = []
        for x in tree(o):
            if x.type in {"MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD"}:
                e = x.evaluated_get(dg)
                try:
                    m = e.to_mesh()
                except Exception:
                    m = None
                if m is not None:
                    mw = e.matrix_world
                    pts += [mw @ v.co for v in m.vertices]
                    e.to_mesh_clear()
        if pts:
            res[o.name] = [[min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]]
        else:
            res[o.name] = None
sc = bpy.context.scene
res["__frames__"] = [sc.frame_start, sc.frame_end, sc.render.fps / sc.render.fps_base]
res["__units__"] = [sc.unit_settings.system, sc.unit_settings.scale_length]
res["__parents__"] = {o.name: (o.parent.name if o.parent else None) for o in bpy.data.objects}
def n_faces(o):
    e = o.evaluated_get(dg)
    try:
        m = e.to_mesh()
    except Exception:
        return 0
    n = len(m.polygons) if m is not None else 0
    e.to_mesh_clear()
    return n
# render-visible objects in the scene whose own evaluated geometry has faces (a bevel profile curve has none)
res["__geometry__"] = [o.name for o in sc.objects if not o.hide_render and o.display_type not in {"BOUNDS", "WIRE"}
                       and o.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"} and n_faces(o) > 0]
cam = bpy.data.objects.get("Camera")
cams = {}
if cam is not None and cam.type == "CAMERA":
    for f in json.loads(sys.argv[sys.argv.index("--") + 3]):
        sc.frame_set(f)
        d = cam.data
        cams[f] = {"M": [list(r) for r in cam.matrix_world], "lens": d.lens, "sensor_width": d.sensor_width,
                   "sensor_height": d.sensor_height, "sensor_fit": d.sensor_fit, "type": d.type,
                   "aspect": sc.render.pixel_aspect_x / sc.render.pixel_aspect_y}
res["__camera__"] = cams
json.dump(res, open(out, "w"))
"""


class Report:
    def __init__(self):
        self.errors, self.warnings, self.info = [], [], {}
        self.variant = "any"

    def err(self, m):
        self.errors.append(m)

    def rule(self, required, m):
        """An error when the variant's prompt states the rule, otherwise a warning."""
        (self.errors if required else self.warnings).append(m)

    def warn(self, m):
        self.warnings.append(m)


def ffprobe(path):
    exe = os.environ.get("FFPROBE", "ffprobe")
    if not shutil.which(exe):
        return None
    out = subprocess.check_output([exe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height,r_frame_rate,nb_read_frames", "-of", "json", str(path)])
    s = json.loads(out)["streams"][0]
    num, den = s["r_frame_rate"].split("/")
    return {"w": s["width"], "h": s["height"], "fps": float(num) / float(den), "n": int(s["nb_read_frames"])}


def bbox_close(a, b, tol):
    return all(abs(x - y) <= tol for x, y in zip(a[0] + a[1], b[0] + b[1]))


def check_blend_camera(cams, f0, out, rep):
    """The Blender object `Camera` must match camera.json (pose and fx) at the sampled frames."""
    import numpy as np
    if not cams:
        rep.rule(rep.variant == "blender", "the .blend has no camera object named `Camera`")
        return
    try:
        cj = json.loads((out / "camera.json").read_text())
        frames, W, H = cj["frames"], float(cj["width"]), float(cj["height"])
    except Exception:
        return  # camera.json problems are reported elsewhere
    bad = []
    for f, c in sorted(cams.items(), key=lambda kv: int(kv[0])):
        i = int(f) - f0
        if not 0 <= i < len(frames):
            continue
        if c["type"] != "PERSP":
            bad.append(f"frame {i}: camera type {c['type']}")
            continue
        T = np.array(c["M"]) @ np.diag([1.0, -1.0, -1.0, 1.0])  # Blender looks along -Z with +Y up -> OpenCV
        J = np.array(frames[i]["cam_to_world"], float)
        dt = np.linalg.norm(T[:3, 3] - J[:3, 3])
        R = T[:3, :3] / np.linalg.norm(T[:3, :3], axis=0)
        dang = np.degrees(np.arccos(np.clip((np.trace(R.T @ J[:3, :3]) - 1) / 2, -1, 1)))
        fit = c["sensor_fit"]
        if fit == "VERTICAL":
            fx = c["lens"] / c["sensor_height"] * H
        elif fit == "HORIZONTAL":
            fx = c["lens"] / c["sensor_width"] * W
        else:  # AUTO: sensor_width spans the larger image side
            fx = c["lens"] / c["sensor_width"] * max(W, H)
        fxj = float(frames[i]["K"][0][0])
        if dt > 0.01 or dang > 0.5 or abs(fx - fxj) > 0.01 * fxj:
            bad.append(f"frame {i}: position off {dt * 100:.1f} cm, rotation off {dang:.2f} deg, fx {fx:.1f} vs {fxj:.1f}")
    if bad:
        rep.rule(rep.variant == "blender", "the .blend `Camera` does not match camera.json: " + "; ".join(bad[:3]))


def resolve_scene(out, man, rep):
    scene = out / str(man.get("scene_file", ""))
    if not scene.is_file():
        rep.err(f"scene_file {man.get('scene_file')!r} not found")
        return
    ents = man.get("entities", [])
    ext = scene.suffix.lower()
    got = {}
    if ext in (".usd", ".usda", ".usdc", ".usdz"):
        try:
            from pxr import Usd, UsdGeom
        except ImportError:
            rep.warn("pxr not installed; USD prims not checked")
            return
        stage = Usd.Stage.Open(str(scene))
        t = float(man.get("video_frame_0_scene_frame", 0))
        cache = UsdGeom.BBoxCache(Usd.TimeCode(t), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
        rep.info["usd_upAxis"] = UsdGeom.GetStageUpAxis(stage)
        rep.info["usd_metersPerUnit"] = UsdGeom.GetStageMetersPerUnit(stage)
        mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
        if abs(mpu - 1.0) > 1e-6:
            rep.err(f"USD metersPerUnit is {mpu}, not 1")
        ax = str(man.get("up_axis", "")).strip().lstrip("+").upper()
        if ax and ax != UsdGeom.GetStageUpAxis(stage):
            rep.rule(rep.variant == "openusd", f"manifest up_axis {man.get('up_axis')!r} but the stage's upAxis is {UsdGeom.GetStageUpAxis(stage)!r}")
        n = man.get("n_frames")
        if n and (stage.GetStartTimeCode(), stage.GetEndTimeCode()) != (0, n - 1) and stage.HasAuthoredTimeCodeRange():
            rep.rule(rep.variant == "openusd", f"USD time codes {stage.GetStartTimeCode()}..{stage.GetEndTimeCode()} are not 0..{n - 1}")
        if float(man.get("video_frame_0_scene_frame", 0)) != 0:
            rep.rule(rep.variant == "openusd", f"video_frame_0_scene_frame is {man.get('video_frame_0_scene_frame')}; USD time code 0 must be video frame 0")
        roots = [str(e.get("scene_path")).rstrip("/") for e in ents]
        stray = [str(p.GetPath()) for p in stage.Traverse() if p.IsA(UsdGeom.Gprim)
                 and UsdGeom.Imageable(p).ComputePurpose() in (UsdGeom.Tokens.default_, UsdGeom.Tokens.render)
                 and UsdGeom.Imageable(p).ComputeVisibility() != UsdGeom.Tokens.invisible
                 and not any(str(p.GetPath()) == r or str(p.GetPath()).startswith(r + "/") for r in roots)]
        if stray:
            rep.err(f"{len(stray)} geometry prim(s) belong to no manifest entity: {stray[:8]}")
        for e in ents:
            p = stage.GetPrimAtPath(str(e.get("scene_path")))
            if not p or not p.IsValid():
                got[e.get("id")] = "missing"
                continue
            r = cache.ComputeWorldBound(p).ComputeAlignedRange()
            got[e.get("id")] = None if r.IsEmpty() else [[v * mpu for v in r.GetMin()], [v * mpu for v in r.GetMax()]]
    elif ext == ".blend":
        exe = os.environ.get("BLENDER", "blender")
        if not shutil.which(exe):
            rep.warn("blender not on PATH; .blend objects not checked")
            return
        with tempfile.TemporaryDirectory() as td:
            sp, op = Path(td) / "c.py", Path(td) / "o.json"
            sp.write_text(BLENDER_SCRIPT)
            f0 = int(man.get("video_frame_0_scene_frame", 1))
            n = int(man.get("n_frames") or 1)
            cam_frames = sorted({f0, f0 + n // 2, f0 + n - 1})
            subprocess.run([exe, "--background", "--factory-startup", "--disable-autoexec", str(scene), "--python", str(sp), "--",
                            str(op), str(f0), json.dumps(cam_frames)], capture_output=True, timeout=900)
            if not op.exists():
                rep.err(".blend could not be opened by blender")
                return
            objs = json.loads(op.read_text())
        bf = objs.pop("__frames__", None)
        units = objs.pop("__units__", None)
        parents = objs.pop("__parents__", {})
        geometry = objs.pop("__geometry__", [])
        cams = objs.pop("__camera__", {})
        rep.info["blend_frames"], rep.info["blend_units"] = bf, units
        n = man.get("n_frames")
        if bf and n and (bf[1] - bf[0] + 1 != n or abs(bf[2] - float(man.get("fps", bf[2]))) > 0.01):
            rep.rule(rep.variant == "blender", f"Blender frame range {bf[0]}..{bf[1]} at {bf[2]} fps does not cover {n} frames at {man.get('fps')} fps")
        if bf and "video_frame_0_scene_frame" in man and int(man["video_frame_0_scene_frame"]) != bf[0]:
            rep.rule(rep.variant == "blender", f"video_frame_0_scene_frame is {man['video_frame_0_scene_frame']} but the Blender range starts at {bf[0]}")
        if units and abs(float(units[1]) - 1.0) > 1e-6:
            rep.err(f"Blender unit scale_length is {units[1]}, not 1 (1 Blender unit must be 1 m)")
        for e in ents:
            sp = e.get("scene_path")
            got[e.get("id")] = objs[sp] if sp in objs else "missing"
        roots = {e.get("scene_path") for e in ents}

        def covered(name):
            while name is not None:
                if name in roots:
                    return True
                name = parents.get(name)
            return False
        stray = [g for g in geometry if not covered(g)]
        if stray:
            rep.err(f"{len(stray)} geometry object(s) belong to no manifest entity: {stray[:8]}")
        check_blend_camera(cams, int(man.get("video_frame_0_scene_frame", 1)), out, rep)
    elif ext in (".glb", ".gltf"):
        try:
            import trimesh
        except ImportError:
            rep.warn("trimesh not installed; glTF nodes not checked")
            return
        import numpy as np
        sc = trimesh.load(str(scene), force="scene")
        children = getattr(sc.graph.transforms, "children", {}) or {}
        geom_nodes = set(sc.graph.nodes_geometry)
        if float(man.get("video_frame_0_scene_frame", 0)) != 0:
            rep.err(f"video_frame_0_scene_frame is {man.get('video_frame_0_scene_frame')}; in glTF video frame i is at time i / fps")
        reach = set()
        for e in ents:
            todo = [e.get("scene_path")] if e.get("scene_path") in sc.graph.nodes else []
            while todo:
                n_ = todo.pop()
                reach.add(n_)
                todo += list(children.get(n_, []))
        stray = sorted(geom_nodes - reach)
        if stray:
            rep.err(f"{len(stray)} geometry node(s) belong to no manifest entity: {stray[:8]}")
        for e in ents:
            sp = e.get("scene_path")
            if sp not in sc.graph.nodes:
                got[e.get("id")] = "missing"
                continue
            todo, sub = [sp], []
            while todo:
                n = todo.pop()
                sub.append(n)
                todo += list(children.get(n, []))
            pts = []
            for n in sub:
                if n in geom_nodes:
                    T, g = sc.graph[n]
                    pts.append(trimesh.transformations.transform_points(sc.geometry[g].vertices, T))
            if pts:
                v = np.concatenate(pts)
                got[e.get("id")] = [v.min(0).tolist(), v.max(0).tolist()]
            else:
                got[e.get("id")] = None
    else:
        rep.err(f"scene_file extension {ext} is not OpenUSD, .blend or .glb")
        return
    miss = [k for k, v in got.items() if v == "missing"]
    empty = [k for k, v in got.items() if v is None]
    if miss:
        rep.err(f"{len(miss)} scene_path(s) do not resolve: {miss[:8]}")
    if empty:
        rep.err(f"{len(empty)} entities have no geometry: {empty[:8]}")
    bad = []
    for e in ents:
        g = got.get(e.get("id"))
        b = e.get("bbox_m") or {}
        if isinstance(g, list) and "min" in b and "max" in b:
            size = max(max(b["max"][i] - b["min"][i] for i in range(3)), 1e-3)
            if not bbox_close(g, [b["min"], b["max"]], max(0.002, 0.02 * size)):
                bad.append(e.get("id"))
    if bad:
        rep.warn(f"{len(bad)} entities' bbox_m differs from their geometry by > 2%: {bad[:8]}")
    rep.info["entities_resolved"] = sum(isinstance(v, list) for v in got.values())


def check(out, video=None, variant="any"):
    rep = Report()
    rep.variant = variant
    out = Path(out)
    for f in ("manifest.json", "camera.json", "render.mp4", "src/build.sh", "NOTES.md"):
        if not (out / f).exists():
            rep.err(f"missing {f}")
    man = {}
    try:
        man = json.loads((out / "manifest.json").read_text())
    except Exception as e:
        rep.err(f"manifest.json unreadable: {e}")
    ents = man.get("entities", []) if isinstance(man, dict) else []
    rep.info["entities"] = len(ents)
    rep.info["parts"] = sum(1 for e in ents if e.get("parent"))
    rep.info["types"] = sorted({str(e.get("type")) for e in ents})
    if man:
        for k in ("scene_file", "units", "origin", "n_frames", "fps"):
            if k not in man:
                rep.err(f"manifest lacks {k}")
        if "up_axis" not in man and "up" not in man:
            rep.err("manifest gives neither up_axis nor up")
        if "video_frame_0_scene_frame" not in man:
            rep.err("manifest lacks video_frame_0_scene_frame")
        if "units" in man and str(man["units"]).strip().lower() not in ("m", "meter", "meters", "metre", "metres"):
            rep.err(f"manifest units is {man['units']!r}; the format requires meters")
    ids = [e.get("id") for e in ents]
    if len(set(ids)) != len(ids):
        rep.err("entity ids are not unique")
    idset = set(ids)
    for e in ents:
        lack = [k for k in REQUIRED if k not in e]
        if lack:
            rep.err(f"entity {e.get('id')!r} lacks {lack}")
        if e.get("parent") and e["parent"] not in idset:
            rep.err(f"entity {e.get('id')!r} has unknown parent {e['parent']!r}")
        for r in e.get("relations") or []:
            if isinstance(r, dict) and r.get("target") not in idset:
                rep.warn(f"entity {e.get('id')!r} relation to unknown {r.get('target')!r}")
        if e.get("particles") and not (out / e["particles"]).exists():
            rep.err(f"entity {e.get('id')!r} particles file missing")
    vid = ffprobe(video) if video else None
    n = vid["n"] if vid else man.get("n_frames")
    rep.info["video"] = vid
    try:
        cam = json.loads((out / "camera.json").read_text())
        frames = cam.get("frames", [])
        rep.info["camera_frames"] = len(frames)
        if n and len(frames) != n:
            rep.err(f"camera.json has {len(frames)} frames, video has {n}")
        import numpy as np
        badK = badR = 0
        for f in frames:
            K = np.array(f.get("K"), float)
            T = np.array(f.get("cam_to_world"), float)
            if K.shape != (3, 3) or K[0, 0] <= 0:
                badK += 1
            if T.shape != (4, 4) or abs(np.linalg.det(T[:3, :3]) - 1) > 1e-3 or np.abs(T[:3, :3] @ T[:3, :3].T - np.eye(3)).max() > 1e-3:
                badR += 1
        if badK:
            rep.err(f"{badK} camera frames have a bad K")
        if badR:
            rep.err(f"{badR} camera frames have a non-rigid cam_to_world")
        if vid and (cam.get("width"), cam.get("height")) != (vid["w"], vid["h"]):
            rep.err(f"camera.json size {cam.get('width')}x{cam.get('height')} != video {vid['w']}x{vid['h']}")
        if frames:
            rep.info["fx_frame0"] = frames[0]["K"][0][0]
    except Exception as e:
        rep.err(f"camera.json unreadable: {e}")
    if (out / "render.mp4").exists() and vid:
        r = ffprobe(out / "render.mp4")
        rep.info["render"] = r
        if (r["n"], r["w"], r["h"]) != (vid["n"], vid["w"], vid["h"]) or abs(r["fps"] - vid["fps"]) > 0.01:
            rep.err(f"render.mp4 {r} does not match video {vid}")
    for p in sorted((out / "particles").glob("*.npz")) if (out / "particles").is_dir() else []:
        try:
            import numpy as np
            z = np.load(p)
            pos, vol = z["pos"], z["volume_m3"]
            if pos.ndim != 3 or pos.shape[2] != 3 or (n and pos.shape[0] != n) or vol.shape != (pos.shape[1],):
                rep.err(f"{p.name}: pos {pos.shape}, volume_m3 {vol.shape}")
            rep.info.setdefault("particles", {})[p.name] = list(pos.shape)
        except Exception as e:
            rep.err(f"{p.name} unreadable: {e}")
    if man:
        resolve_scene(out, man, rep)
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("output")
    ap.add_argument("--video")
    ap.add_argument("--variant", choices=("blender", "openusd", "any"), default="any",
                    help="the solver prompt the output answers; its timeline and camera rules become errors")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rep = check(a.output, a.video, a.variant)
    if a.json:
        print(json.dumps({"errors": rep.errors, "warnings": rep.warnings, "info": rep.info}, default=str))
    else:
        for m in rep.errors:
            print("ERROR  ", m)
        for m in rep.warnings:
            print("WARN   ", m)
        print("INFO   ", json.dumps(rep.info, default=str))
        print("OK" if not rep.errors else f"{len(rep.errors)} error(s)")
    sys.exit(1 if rep.errors else 0)


if __name__ == "__main__":
    main()
