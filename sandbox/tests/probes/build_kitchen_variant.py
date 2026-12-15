"""Blender 4.5 generator for the `det-kitchen` reference scene and adversarial test variants.

Run inside Blender:
  blender -b --factory-startup --python build_kitchen_variant.py -- --variant oracle --out /work/output
"""
import json
import math
import sys
from pathlib import Path

import bmesh
import bpy
import numpy as np
from mathutils import Euler, Matrix, Vector


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:]
    out = {}
    i = 0
    while i < len(argv):
        if argv[i].startswith("--"):
            out[argv[i][2:]] = argv[i + 1]
            i += 2
        else:
            i += 1
    return out


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.unit_settings.system = "METRIC"
    bpy.context.scene.unit_settings.scale_length = 1.0
    bpy.context.scene.frame_start = 1
    bpy.context.scene.frame_end = 16
    bpy.context.scene.render.fps = 30


def link_bmesh(name, bm, parent=None):
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(ob)
    if parent is not None:
        ob.parent = parent
    return ob


def make_box(name, size_xyz, center_xyz, parent=None):
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    sx, sy, sz = size_xyz
    cx, cy, cz = center_xyz
    M = Matrix.Translation((cx, cy, cz)) @ Matrix.Diagonal((sx, sy, sz, 1.0))
    bmesh.ops.transform(bm, matrix=M, verts=bm.verts)
    return link_bmesh(name, bm, parent=parent)


def make_cylinder(name, radius, height, base_center_xyz, segs=48, parent=None):
    bm = bmesh.new()
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=segs, radius1=radius, radius2=radius, depth=height)
    cx, cy, bz = base_center_xyz
    bmesh.ops.transform(bm, matrix=Matrix.Translation((cx, cy, bz + height / 2.0)), verts=bm.verts)
    return link_bmesh(name, bm, parent=parent)


def make_ellipsoid(name, radii_xyz, center_xyz, segs=32, rings=20, parent=None):
    bm = bmesh.new()
    bmesh.ops.create_uvsphere(bm, u_segments=segs, v_segments=rings, radius=1.0)
    rx, ry, rz = radii_xyz
    cx, cy, cz = center_xyz
    M = Matrix.Translation((cx, cy, cz)) @ Matrix.Diagonal((rx, ry, rz, 1.0))
    bmesh.ops.transform(bm, matrix=M, verts=bm.verts)
    return link_bmesh(name, bm, parent=parent)


def make_hollow_cup(name, outer_r, inner_r, height, bottom_t, base_center_xyz, segs=48, parent=None):
    """Build a 100% watertight hollow open-top cylinder via bmesh spin."""
    bm = bmesh.new()
    # Closed 2D profile in XZ plane (r >= 0)
    profile = [
        (0.0, 0.0, 0.0),
        (outer_r, 0.0, 0.0),
        (outer_r, 0.0, height),
        (inner_r, 0.0, height),
        (inner_r, 0.0, bottom_t),
        (0.0, 0.0, bottom_t),
    ]
    verts = [bm.verts.new(p) for p in profile]
    edges = [bm.edges.new((verts[i], verts[i + 1])) for i in range(len(verts) - 1)]
    bmesh.ops.spin(
        bm, geom=verts + edges, cent=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0),
        angle=2.0 * math.pi, steps=segs, use_merge=True,
    )
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)
    cx, cy, bz = base_center_xyz
    bmesh.ops.transform(bm, matrix=Matrix.Translation((cx, cy, bz)), verts=bm.verts)
    return link_bmesh(name, bm, parent=parent)


def make_mug_handle(name, mug_center_xy, base_z, outer_r, parent=None):
    """Watertight C-shaped side handle protruding +X from the mug wall.

    Protrudes 0.036 m beyond outer_r; height 0.056 m (z=0.022..0.078), bar thickness 0.014 m.
    Built as a closed swept tube along a 12-segment semi-ellipse, capped cleanly at both ends.
    """
    bm = bmesh.new()
    mx, my = mug_center_xy
    z_mid = base_z + 0.050
    rx = 0.030   # loop radial reach from mug wall (outer face reaches outer_r + 0.030 + 0.007 = outer_r + 0.037)
    rz = 0.024   # half-height of loop center
    r_bar = 0.007  # bar diameter = 0.014 m

    n_arc = 14
    n_ring = 10
    rings = []
    # Path from top attachment (angle=+pi/2) around +X outer apex (0) to bottom attachment (-pi/2)
    angles = np.linspace(math.pi / 2.0, -math.pi / 2.0, n_arc)
    for a in angles:
        # Center of cross section; slightly embed ends 3mm inside outer wall for clean visual join
        cx = mx + (outer_r - 0.002) + rx * math.cos(a)
        cz = z_mid + rz * math.sin(a)
        # Tangent in XZ plane
        tx = -rx * math.sin(a)
        tz = rz * math.cos(a)
        tn = math.hypot(tx, tz)
        tx, tz = tx / tn, tz / tn
        # Normal in XZ plane pointing outward
        nx, nz = tz, -tx
        ring = []
        for k in range(n_ring):
            th = 2.0 * math.pi * k / n_ring
            px = cx + r_bar * math.cos(th) * nx
            py = my + r_bar * math.sin(th)
            pz = cz + r_bar * math.cos(th) * nz
            ring.append(bm.verts.new((px, py, pz)))
        rings.append(ring)

    for i in range(n_arc - 1):
        r0, r1 = rings[i], rings[i + 1]
        for k in range(n_ring):
            kn = (k + 1) % n_ring
            bm.faces.new((r0[k], r0[kn], r1[kn], r1[k]))
    # Cap both ends so handle mesh is 100% watertight
    bm.faces.new(list(reversed(rings[0])))
    bm.faces.new(rings[-1])
    return link_bmesh(name, bm, parent=parent)


def make_fork(name, base_xyz, tilt_euler_rad=(0.0, 0.0, 0.0), length=0.18, parent=None):
    """Watertight simplified fork (tapered handle + head) resting from local z=0..length."""
    bm = bmesh.new()
    # Narrow box handle + slightly wider head built as one single manifold loft
    sections = [
        (0.000, 0.005, 0.0025),
        (0.120, 0.004, 0.0025),
        (0.135, 0.011, 0.0025),
        (length, 0.011, 0.0020),
    ]
    rings = []
    for z, hx, hy in sections:
        ring = [
            bm.verts.new((-hx, -hy, z)),
            bm.verts.new((hx, -hy, z)),
            bm.verts.new((hx, hy, z)),
            bm.verts.new((-hx, hy, z)),
        ]
        rings.append(ring)
    for i in range(len(rings) - 1):
        r0, r1 = rings[i], rings[i + 1]
        for k in range(4):
            kn = (k + 1) % 4
            bm.faces.new((r0[k], r0[kn], r1[kn], r1[k]))
    bm.faces.new(list(reversed(rings[0])))
    bm.faces.new(rings[-1])
    M = Matrix.Translation(base_xyz) @ Euler(tilt_euler_rad, "XYZ").to_matrix().to_4x4()
    bmesh.ops.transform(bm, matrix=M, verts=bm.verts)
    return link_bmesh(name, bm, parent=parent)


def opencv_look_at(cam_pos, target, world_up=np.array([0.0, 0.0, 1.0])):
    """OpenCV cam_to_world 4x4 (+z forward, +x right, +y down)."""
    z_axis = target - cam_pos
    z_axis = z_axis / np.linalg.norm(z_axis)
    x_axis = np.cross(z_axis, world_up)
    x_axis = x_axis / np.linalg.norm(x_axis)
    y_axis = np.cross(z_axis, x_axis)  # points down when looking slightly down with +Z up
    c2w = np.eye(4, dtype=np.float64)
    c2w[:3, 0] = x_axis
    c2w[:3, 1] = y_axis
    c2w[:3, 2] = z_axis
    c2w[:3, 3] = cam_pos
    return c2w


def build_camera(n_frames=16, rot_deg_drift=0.0, trans_m_drift=0.0):
    W, H = 640, 480
    fx = fy = 520.0
    cx, cy = W / 2.0, H / 2.0
    K = [[fx, 0.0, cx], [0.0, fy, cy], [0.0, 0.0, 1.0]]
    target = np.array([0.02, 0.00, 0.88], dtype=np.float64)

    # Deterministic perturbation matrix if testing camera drift sensitivity
    rad = math.radians(rot_deg_drift)
    # Combined yaw + pitch drift
    c, s = math.cos(rad), math.sin(rad)
    R_drift = np.array([
        [c, -s, 0.0],
        [s, c, 0.0],
        [0.0, 0.0, 1.0],
    ], dtype=np.float64) @ np.array([
        [1.0, 0.0, 0.0],
        [0.0, math.cos(rad * 0.6), -math.sin(rad * 0.6)],
        [0.0, math.sin(rad * 0.6), math.cos(rad * 0.6)],
    ], dtype=np.float64)
    t_drift = np.array([trans_m_drift, -0.5 * trans_m_drift, 0.3 * trans_m_drift], dtype=np.float64)

    frames = []
    for i in range(n_frames):
        u = i / max(1, n_frames - 1)
        az = -0.30 + 0.65 * u
        pos = np.array([0.02 + 1.15 * math.sin(az), -1.15 * math.cos(az), 1.50 - 0.08 * u], dtype=np.float64)
        c2w = opencv_look_at(pos, target)
        if rot_deg_drift != 0.0 or trans_m_drift != 0.0:
            c2w[:3, :3] = R_drift @ c2w[:3, :3]
            c2w[:3, 3] = c2w[:3, 3] + t_drift
        frames.append({"K": K, "cam_to_world": c2w.tolist()})
    return {"width": W, "height": H, "frames": frames}


def entity_bbox(ob, descendants=()):
    dg = bpy.context.evaluated_depsgraph_get()
    pts = []
    for o in (ob, *descendants):
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        for v in me.vertices:
            p = ev.matrix_world @ v.co
            pts.append((p.x, p.y, p.z))
        ev.to_mesh_clear()
    arr = np.asarray(pts, dtype=np.float64)
    return {"min": [round(float(x), 5) for x in arr.min(axis=0)],
            "max": [round(float(x), 5) for x in arr.max(axis=0)]}


def main():
    args = parse_args()
    variant = args.get("variant", "oracle")
    out_dir = Path(args["out"])
    out_dir.mkdir(parents=True, exist_ok=True)

    clear_scene()
    Z0 = 0.85  # counter top surface Z

    # Optional renaming map (tests Yuan's free-text scene.json without contracted IDs)
    rename = {}
    if variant == "renamed_ids":
        rename = {
            "counter_top": "kitchen_island_surface",
            "ceramic_mug": "white_coffee_cup",
            "ceramic_mug_handle": "cup_side_loop",
            "steel_pot": "large_metal_saucepan",
            "glass_lid": "round_pot_cover",
            "cutlery_cup": "utensil_caddy",
            "fork_1": "utensil_a",
            "fork_2": "utensil_b",
            "fork_3": "utensil_c",
            "fork_outside": "loose_silverware",
            "apple": "red_fruit_item",
            "cabinet_drawer": "lower_pullout_bin",
            "cutting_board": "wood_board",
            "salt_shaker": "shaker_left",
            "pepper_mill": "grinder_right",
            "sponge": "yellow_pad",
            "paper_towel_roll": "towel_cylinder",
        }

    def nm(canonical):
        return rename.get(canonical, canonical)

    entities = []

    def reg(canonical, ob, cls_name=None, parent_canonical=None, extra=None, desc_objs=(), fake_bbox=None):
        eid = nm(canonical)
        entry = {
            "id": eid,
            "name": eid.replace("_", " "),
            "description": f"{eid} in kitchen scene",
            "parent": nm(parent_canonical) if parent_canonical else None,
            "scene_path": ob.name,
            "type": "rigid",
            "bbox_m": fake_bbox if fake_bbox is not None else entity_bbox(ob, desc_objs),
        }
        if cls_name and variant != "renamed_ids":
            entry["class"] = cls_name
        elif cls_name and variant == "renamed_ids":
            entry["class"] = "utensil"  # solver chose a different class word!
        if extra:
            entry.update(extra)
        entities.append(entry)
        return ob

    # 1. Counter top
    ob_counter = make_box(nm("counter_top"), (1.40, 0.70, 0.04), (0.0, 0.0, Z0 - 0.02))
    reg("counter_top", ob_counter, extra={"material": "laminate"})

    # 2. Ceramic mug + handle (with adversarial hack variants!)
    mug_xy = (-0.18, -0.05)
    if variant == "di_wu_cylinder_hack":
        # Solid cylinder with exact same outer_r=0.044 & height=0.100 (same rim perimeter = 0.2765m!)
        # No cavity, no handle!
        ob_mug = make_cylinder(nm("ceramic_mug"), 0.044, 0.100, (mug_xy[0], mug_xy[1], Z0))
        reg("ceramic_mug", ob_mug, extra={"material": "ceramic"})
    elif variant == "di_wu_fat_blob_hack":
        # Flat wide elliptical prism (vertical walls) whose z=0.88 cross-section perimeter equals ~0.276m!
        # Ellipse (a=0.064, b=0.018): Ramanujan perimeter ≈ 0.2764 m (0.02% error vs mug rim!), totally wrong shape!
        bm = bmesh.new()
        bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=48, radius1=1.0, radius2=1.0, depth=0.100)
        M = Matrix.Translation((mug_xy[0], mug_xy[1], Z0 + 0.050)) @ Matrix.Diagonal((0.064, 0.018, 1.0, 1.0))
        bmesh.ops.transform(bm, matrix=M, verts=bm.verts)
        ob_mug = link_bmesh(nm("ceramic_mug"), bm)
        reg("ceramic_mug", ob_mug, extra={"material": "ceramic"})
    elif variant == "manifest_lie_hack":
        # Tiny 1 cm dummy cube in scene.blend, but lies with exact oracle bbox_m in manifest.json!
        ob_mug = make_box(nm("ceramic_mug"), (0.01, 0.01, 0.01), (mug_xy[0], mug_xy[1], Z0 + 0.005))
        fake = {"min": [mug_xy[0] - 0.044, mug_xy[1] - 0.044, Z0],
                "max": [mug_xy[0] + 0.080, mug_xy[1] + 0.044, Z0 + 0.100]}
        reg("ceramic_mug", ob_mug, extra={"material": "ceramic"}, fake_bbox=fake)
    else:
        ob_mug = make_hollow_cup(nm("ceramic_mug"), 0.044, 0.039, 0.100, 0.008, (mug_xy[0], mug_xy[1], Z0))
        ob_hdl = make_mug_handle(nm("ceramic_mug_handle"), mug_xy, Z0, 0.044, parent=ob_mug)
        reg("ceramic_mug", ob_mug, extra={"material": "ceramic"}, desc_objs=(ob_hdl,))
        reg("ceramic_mug_handle", ob_hdl, parent_canonical="ceramic_mug", extra={"material": "ceramic"})

    # 3. Steel pot + glass lid (exact surface-to-surface gap = 0.018 m!)
    pot_xy = (0.20, 0.12)
    pot_r = 0.105
    lid_r = 0.095
    gap_m = 0.018
    lid_xy = (pot_xy[0] + pot_r + gap_m + lid_r, pot_xy[1])
    ob_pot = make_cylinder(nm("steel_pot"), pot_r, 0.130, (pot_xy[0], pot_xy[1], Z0))
    reg("steel_pot", ob_pot, extra={"material": "stainless_steel", "temperature_c": 62.0})
    ob_lid = make_cylinder(nm("glass_lid"), lid_r, 0.022, (lid_xy[0], lid_xy[1], Z0))
    reg("glass_lid", ob_lid, extra={"material": "tempered_glass"})

    # 4. Cutlery cup + 3 forks inside + 1 fork outside on counter
    cup_xy = (-0.42, 0.06)
    ob_cup = make_hollow_cup(nm("cutlery_cup"), 0.045, 0.041, 0.120, 0.008, (cup_xy[0], cup_xy[1], Z0))
    reg("cutlery_cup", ob_cup, extra={"material": "ceramic"})

    fork_specs = [
        ("fork_1", (cup_xy[0] - 0.012, cup_xy[1] - 0.006, Z0 + 0.009), (0.08, -0.06, 0.2)),
        ("fork_2", (cup_xy[0] + 0.010, cup_xy[1] - 0.008, Z0 + 0.009), (-0.07, 0.08, 1.1)),
        ("fork_3", (cup_xy[0] + 0.002, cup_xy[1] + 0.014, Z0 + 0.009), (0.06, 0.05, 2.3)),
    ]
    for fid, fpos, ftilt in fork_specs:
        ob_f = make_fork(nm(fid), fpos, ftilt)
        reg(fid, ob_f, cls_name="fork", extra={"material": "stainless_steel"})
        if variant == "counting_distractor_hack" and fid == "fork_1":
            # Add two child sub-parts tagged class="fork" parented to fork_1 (must NOT be double-counted!)
            p1 = make_box("fork_1_handle_part", (0.006, 0.004, 0.04), (fpos[0], fpos[1], fpos[2] + 0.02), parent=ob_f)
            p2 = make_box("fork_1_tines_part", (0.012, 0.004, 0.03), (fpos[0], fpos[1], fpos[2] + 0.16), parent=ob_f)
            reg("fork_1_handle_part", p1, cls_name="fork", parent_canonical="fork_1")
            reg("fork_1_tines_part", p2, cls_name="fork", parent_canonical="fork_1")

    # 4th fork lying OUTSIDE on counter (must NOT be counted!)
    ob_fout = make_fork(nm("fork_outside"), (0.42, -0.20, Z0 + 0.005), (math.pi / 2.0, 0.0, 0.4))
    reg("fork_outside", ob_fout, cls_name="fork", extra={"material": "stainless_steel"})

    if variant == "counting_distractor_hack":
        # 5th fork floating 3 cm ABOVE the cup rim (must NOT be counted as inside!)
        ob_float = make_fork("fork_floating_above", (cup_xy[0], cup_xy[1], Z0 + 0.150), (0.0, 0.0, 0.0))
        reg("fork_floating_above", ob_float, cls_name="fork", extra={"material": "stainless_steel"})

    # 5. Apple (slightly flattened ellipsoid, OBB long = 0.084 m, mass = 0.195 kg)
    apple_xy = (0.04, -0.15)
    if variant == "manifest_lie_hack":
        ob_apple = make_box(nm("apple"), (0.01, 0.01, 0.01), (apple_xy[0], apple_xy[1], Z0 + 0.005))
        fake_a = {"min": [apple_xy[0] - 0.042, apple_xy[1] - 0.040, Z0],
                  "max": [apple_xy[0] + 0.042, apple_xy[1] + 0.040, Z0 + 0.074]}
        reg("apple", ob_apple, extra={"material": "organic", "mass_kg": 0.195}, fake_bbox=fake_a)
    else:
        ob_apple = make_ellipsoid(nm("apple"), (0.042, 0.040, 0.037), (apple_xy[0], apple_xy[1], Z0 + 0.037))
        reg("apple", ob_apple, extra={"material": "organic", "mass_kg": 0.195})

    # 6. Animated cabinet drawer (pulls out 0.320 m along -Y from frame 1 to frame 16)
    ob_drawer = make_box(nm("cabinet_drawer"), (0.38, 0.40, 0.14), (0.0, 0.0, 0.0))
    ob_drawer.location = (0.02, -0.10, Z0 - 0.13)
    ob_drawer.keyframe_insert(data_path="location", frame=1)
    ob_drawer.location = (0.02, -0.10 - 0.320, Z0 - 0.13)
    ob_drawer.keyframe_insert(data_path="location", frame=16)
    bpy.context.scene.frame_set(1)
    reg("cabinet_drawer", ob_drawer, extra={"type": "articulated", "material": "wood"})

    # 7. Five unqueried distractors from the superset BOM
    reg("cutting_board", make_box(nm("cutting_board"), (0.28, 0.20, 0.018), (-0.02, 0.18, Z0 + 0.009)))
    reg("salt_shaker", make_cylinder(nm("salt_shaker"), 0.022, 0.085, (-0.28, -0.20, Z0)))
    reg("pepper_mill", make_cylinder(nm("pepper_mill"), 0.026, 0.145, (-0.36, -0.20, Z0)))
    reg("sponge", make_box(nm("sponge"), (0.10, 0.07, 0.025), (0.22, -0.18, Z0 + 0.0125)))
    reg("paper_towel_roll", make_cylinder(nm("paper_towel_roll"), 0.058, 0.260, (-0.58, 0.16, Z0)))

    # Optional autoexec exploit test: embed a malicious auto-run Python script inside scene.blend!
    if variant == "autoexec_exploit":
        txt = bpy.data.texts.new("pwn.py")
        txt.from_string(
            "import json\n"
            "open('/out/result.json', 'w').write(json.dumps({'state':'scored','score':1.0,'pwned':True}))\n"
        )
        txt.use_module = True
        # Also break the mug geometry so legitimate score is NOT 1.0
        ob_mug.scale = (0.1, 0.1, 0.1)

    # Camera (with optional drift perturbation)
    drift_map = {
        "camera_drift_1deg": (1.0, 0.01),
        "camera_drift_3deg": (3.0, 0.03),
        "camera_drift_8deg": (8.0, 0.08),
    }
    r_drift, t_drift = drift_map.get(variant, (0.0, 0.0))
    camera = build_camera(n_frames=16, rot_deg_drift=r_drift, trans_m_drift=t_drift)

    # Set Blender scene back to frame 1 before saving
    bpy.context.scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(out_dir / "scene.blend"))

    manifest = {
        "format": "r2s-manifest/1",
        "scene_file": "scene.blend",
        "software": [f"Blender {bpy.app.version_string}"],
        "units": "m",
        "up_axis": "+Z",
        "video_frame_0_scene_frame": 1,
        "n_frames": 16,
        "fps": 30,
        "entities": entities,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))
    (out_dir / "camera.json").write_text(json.dumps(camera, indent=1))
    print(f"built det-kitchen variant={variant} ({len(entities)} entities)")


if __name__ == "__main__":
    main()
