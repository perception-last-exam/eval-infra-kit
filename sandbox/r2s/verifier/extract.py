"""Run inside `blender -b --disable-autoexec --factory-startup` to extract evaluated
world-space meshes, topology stats, and exact BVH visibility maps from a submitted scene.

Never executes submitted Python. Writes:
  <out_dir>/scene_extracted.json   metadata, per-entity stats, per-frame AABBs & transforms
  <out_dir>/meshes_f<frame>.npz    per-entity world-space verts & triangulated faces
  <out_dir>/vis_f<frame>.npz       exact BVH object-index map + 3D hit points for camera.json
"""
import json
import math
import sys
from pathlib import Path

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:]
    out = {}
    i = 0
    while i < len(argv):
        if argv[i].startswith("--"):
            k = argv[i][2:]
            out[k] = argv[i + 1]
            i += 2
        else:
            i += 1
    return out


def collect_descendants(entities):
    """Map each entity id -> list of entity ids (self + manifest parent-chain descendants)."""
    children = {}
    for e in entities:
        p = e.get("parent")
        if p:
            children.setdefault(p, []).append(e["id"])

    def walk(eid, seen):
        res = [eid]
        seen.add(eid)
        for c in children.get(eid, []):
            if c not in seen:
                res.extend(walk(c, seen))
        return res

    return {e["id"]: walk(e["id"], set()) for e in entities}


def blender_hierarchy_meshes(root_obj):
    """Return root_obj and all Blender-parented MESH descendants."""
    out = []
    stack = [root_obj]
    seen = set()
    while stack:
        ob = stack.pop()
        if ob.name in seen:
            continue
        seen.add(ob.name)
        if ob.type == "MESH":
            out.append(ob)
        for ch in ob.children:
            stack.append(ch)
    return out


def extract_entity_mesh(obj_list, dg, scale):
    """Evaluate all Blender mesh objects in obj_list, triangulate in world metres, and compute bmesh stats."""
    all_verts = []
    all_faces = []
    v_offset = 0
    total_boundary = 0
    total_non_manifold = 0
    total_signed_vol = 0.0
    total_area = 0.0

    for ob in obj_list:
        ev = ob.evaluated_get(dg)
        me = ev.to_mesh()
        if not me or len(me.vertices) == 0:
            if me:
                ev.to_mesh_clear()
            continue
        bm = bmesh.new()
        bm.from_mesh(me)
        bmesh.ops.transform(bm, matrix=ev.matrix_world, verts=bm.verts)
        if scale != 1.0:
            for v in bm.verts:
                v.co *= scale
        bm.edges.ensure_lookup_table()
        for ed in bm.edges:
            n_l = len(ed.link_faces)
            if n_l == 1:
                total_boundary += 1
            elif n_l > 2:
                total_non_manifold += 1
        bmesh.ops.triangulate(bm, faces=bm.faces[:])
        bm.verts.ensure_lookup_table()
        bm.faces.ensure_lookup_table()

        verts = np.array([[v.co.x, v.co.y, v.co.z] for v in bm.verts], dtype=np.float32)
        faces = np.array([[v.index + v_offset for v in f.verts] for f in bm.faces if len(f.verts) == 3], dtype=np.int32)
        if len(verts) and len(faces):
            all_verts.append(verts)
            all_faces.append(faces)
            # Signed volume & surface area on triangulated mesh
            f_local = faces - v_offset
            v0 = verts[f_local[:, 0]].astype(np.float64)
            v1 = verts[f_local[:, 1]].astype(np.float64)
            v2 = verts[f_local[:, 2]].astype(np.float64)
            cross = np.cross(v1 - v0, v2 - v0)
            total_area += 0.5 * float(np.linalg.norm(cross, axis=1).sum())
            total_signed_vol += float(np.einsum("ij,ij->i", v0, np.cross(v1, v2)).sum()) / 6.0
            v_offset += len(verts)
        bm.free()
        ev.to_mesh_clear()

    if not all_verts:
        return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32), {
            "verts": 0, "faces": 0, "boundary_edges": 0, "non_manifold_edges": 0,
            "watertight": False, "signed_volume_m3": 0.0, "surface_area_m2": 0.0,
            "aabb_min": None, "aabb_max": None,
        }

    verts_arr = np.concatenate(all_verts, axis=0)
    faces_arr = np.concatenate(all_faces, axis=0)
    vmin = verts_arr.min(axis=0).tolist()
    vmax = verts_arr.max(axis=0).tolist()
    watertight = (total_boundary == 0 and total_non_manifold == 0 and len(faces_arr) >= 4)
    return verts_arr, faces_arr, {
        "verts": int(len(verts_arr)),
        "faces": int(len(faces_arr)),
        "boundary_edges": int(total_boundary),
        "non_manifold_edges": int(total_non_manifold),
        "watertight": bool(watertight),
        "signed_volume_m3": float(abs(total_signed_vol)),
        "surface_area_m2": float(total_area),
        "aabb_min": [float(x) for x in vmin],
        "aabb_max": [float(x) for x in vmax],
    }


def render_bvh_visibility(entity_meshes, entity_order, cam_frame, width, height, stride=1):
    """Exact CPU raycast visibility map using Blender's C++ BVHTree and OpenCV camera.json.

    Returns:
      obj_map: int32 (H_s, W_s), index into entity_order (-1 = background)
      depth_map: float32 (H_s, W_s), ray hit distance in metres (inf = background)
      hit_pts: float32 (H_s, W_s, 3), world hit points (NaN = background)
    """
    K = np.asarray(cam_frame["K"], dtype=np.float64)
    c2w = np.asarray(cam_frame["cam_to_world"], dtype=np.float64)
    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    R = c2w[:3, :3]
    origin = Vector((float(c2w[0, 3]), float(c2w[1, 3]), float(c2w[2, 3])))

    # Build one combined BVHTree over all top-level (or own-mesh) entities so occlusion is exact
    all_v = []
    all_f = []
    face_owner = []
    off = 0
    for idx, eid in enumerate(entity_order):
        v, f = entity_meshes[eid]
        if len(v) == 0 or len(f) == 0:
            continue
        all_v.append(v)
        all_f.append(f + off)
        face_owner.append(np.full(len(f), idx, dtype=np.int32))
        off += len(v)

    hs = (height + stride - 1) // stride
    ws = (width + stride - 1) // stride
    obj_map = np.full((hs, ws), -1, dtype=np.int32)
    depth_map = np.full((hs, ws), np.inf, dtype=np.float32)
    hit_pts = np.full((hs, ws, 3), np.nan, dtype=np.float32)

    if not all_v:
        return obj_map, depth_map, hit_pts

    V = np.concatenate(all_v, axis=0)
    F = np.concatenate(all_f, axis=0)
    owners = np.concatenate(face_owner, axis=0)

    verts_list = [Vector((float(p[0]), float(p[1]), float(p[2]))) for p in V]
    polys_list = [(int(tri[0]), int(tri[1]), int(tri[2])) for tri in F]
    bvh = BVHTree.FromPolygons(verts_list, polys_list)

    # Precompute pixel center coordinates (OpenCV: pixel (0,0) center at (0.5, 0.5))
    us = (np.arange(ws, dtype=np.float64) * stride + 0.5 * stride)
    vs = (np.arange(hs, dtype=np.float64) * stride + 0.5 * stride)
    uu, vv = np.meshgrid(us, vs)
    dirs_cam = np.stack([(uu - cx) / fx, (vv - cy) / fy, np.ones_like(uu)], axis=-1)
    dirs_cam /= np.linalg.norm(dirs_cam, axis=-1, keepdims=True)
    dirs_world = np.einsum("ij,hwj->hwi", R, dirs_cam)

    for iy in range(hs):
        row_dirs = dirs_world[iy]
        for ix in range(ws):
            d = row_dirs[ix]
            loc, _norm, face_idx, dist = bvh.ray_cast(origin, Vector((float(d[0]), float(d[1]), float(d[2]))))
            if face_idx is not None:
                obj_map[iy, ix] = int(owners[face_idx])
                depth_map[iy, ix] = float(dist)
                hit_pts[iy, ix, 0] = loc.x
                hit_pts[iy, ix, 1] = loc.y
                hit_pts[iy, ix, 2] = loc.z

    return obj_map, depth_map, hit_pts


def main():
    args = parse_args()
    sub_dir = Path(args["submission"])
    out_dir = Path(args["out"])
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = [int(x) for x in args.get("frames", "0").split(",") if x.strip()]
    vis_frames = [int(x) for x in args.get("vis-frames", "0").split(",") if x.strip()]
    vis_stride = int(args.get("vis-stride", "2"))

    manifest_p = sub_dir / "manifest.json"
    manifest = json.loads(manifest_p.read_text()) if manifest_p.exists() else {}
    entities = manifest.get("entities", [])
    cam_p = sub_dir / "camera.json"
    camera = json.loads(cam_p.read_text()) if cam_p.exists() else None

    frame0 = int(manifest.get("video_frame_0_scene_frame", 1))
    scale = bpy.context.scene.unit_settings.scale_length or 1.0

    # Fallback if manifest has no entities: index all Blender MESH objects directly
    if not entities:
        entities = [{"id": ob.name, "name": ob.name, "scene_path": ob.name, "parent": None}
                    for ob in bpy.data.objects if ob.type == "MESH"]

    ent_by_id = {e["id"]: e for e in entities}
    descendants = collect_descendants(entities)
    # Build visibility meshes using OWN geometry of each entity (so sub-parts can be distinguished from parents!)
    entity_order = [e["id"] for e in entities]

    frames_data = {}
    for fidx in sorted(set(frames + vis_frames)):
        bpy.context.scene.frame_set(frame0 + fidx)
        dg = bpy.context.evaluated_depsgraph_get()

        # 1. Extract own-mesh per entity (for visibility raycasting without double-counting parent+child)
        own_meshes = {}
        for e in entities:
            eid = e["id"]
            sp = e.get("scene_path") or eid
            ob = bpy.data.objects.get(sp)
            if ob is None:
                own_meshes[eid] = (np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32))
            else:
                v, f, _ = extract_entity_mesh([ob] if ob.type == "MESH" else [], dg, scale)
                own_meshes[eid] = (v, f)

        # 2. Extract full entity mesh (self + manifest parent-chain descendants + Blender children)
        full_npz = {}
        ent_stats = {}
        for e in entities:
            eid = e["id"]
            objs = []
            seen_names = set()
            for did in descendants.get(eid, [eid]):
                sp = ent_by_id[did].get("scene_path") or did
                ob = bpy.data.objects.get(sp)
                if ob is None:
                    continue
                for mob in blender_hierarchy_meshes(ob):
                    if mob.name not in seen_names:
                        seen_names.add(mob.name)
                        objs.append(mob)
            v, f, stats = extract_entity_mesh(objs, dg, scale)
            ent_stats[eid] = stats
            full_npz[f"v__{eid}"] = v
            full_npz[f"f__{eid}"] = f

        np.savez_compressed(out_dir / f"meshes_f{fidx:04d}.npz", **full_npz)
        frames_data[str(fidx)] = ent_stats

        # 3. Exact BVH visibility map for requested vis_frames
        if fidx in vis_frames and camera and fidx < len(camera.get("frames", [])):
            obj_map, depth_map, hit_pts = render_bvh_visibility(
                own_meshes, entity_order, camera["frames"][fidx],
                int(camera["width"]), int(camera["height"]), stride=vis_stride,
            )
            np.savez_compressed(
                out_dir / f"vis_f{fidx:04d}.npz",
                obj_map=obj_map, depth_map=depth_map, hit_pts=hit_pts,
                entity_order=np.array(entity_order, dtype=object),
                stride=np.int32(vis_stride),
                width=np.int32(camera["width"]),
                height=np.int32(camera["height"]),
            )

    summary = {
        "blender": bpy.app.version_string,
        "unit_scale": scale,
        "video_frame_0_scene_frame": frame0,
        "entity_order": entity_order,
        "entities": entities,
        "frames": frames_data,
        "unindexed_scene_meshes": sorted(
            ob.name for ob in bpy.data.objects
            if ob.type == "MESH" and ob.name not in {e.get("scene_path", e["id"]) for e in entities}
        ),
    }
    (out_dir / "scene_extracted.json").write_text(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
