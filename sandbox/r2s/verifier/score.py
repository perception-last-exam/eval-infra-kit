"""Deterministic 3D scene scorer for r2s (zero LLM in the loop).

Supports three binding modes so we can compare them directly:
  - id:          contracted superset IDs (and class+spatial filters for countables)
  - projection:  zero-ID camera-projected 2D mask IoU + Hungarian matching (BenchCAD T6 style)
  - hybrid:      contracted IDs + mandatory 2D silhouette IoU & geometry anti-cheat gates

Usage:
  python3 /opt/r2s/score.py --extracted /tmp/extracted --gt /gt --submission /submission/output \
                            --out /out/result.json [--binding-mode hybrid]
"""
import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy import ndimage
from scipy.optimize import linear_sum_assignment
from scipy.spatial import ConvexHull, cKDTree


# ------------------------------------------------------------------ geometry primitives

def sample_mesh_surface(verts, faces, n_samples=8000, seed=0):
    """Deterministic area-weighted surface samples + all vertices."""
    if len(verts) == 0 or len(faces) == 0:
        return verts.astype(np.float64)
    v0 = verts[faces[:, 0]].astype(np.float64)
    v1 = verts[faces[:, 1]].astype(np.float64)
    v2 = verts[faces[:, 2]].astype(np.float64)
    areas = 0.5 * np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1)
    total = float(areas.sum())
    if total <= 0:
        return verts.astype(np.float64)
    rng = np.random.default_rng(seed)
    probs = areas / total
    idx = rng.choice(len(faces), size=n_samples, p=probs)
    r1 = np.sqrt(rng.random(n_samples))
    r2 = rng.random(n_samples)
    pts = (1.0 - r1)[:, None] * v0[idx] + (r1 * (1.0 - r2))[:, None] * v1[idx] + (r1 * r2)[:, None] * v2[idx]
    return np.vstack([verts.astype(np.float64), pts])


def min_area_rect_xy(verts):
    """Frame-invariant horizontal bounding extents (long_xy, short_xy) via 2D convex hull rotating calipers."""
    xy = verts[:, :2].astype(np.float64)
    if len(xy) < 3:
        span = xy.max(axis=0) - xy.min(axis=0)
        return float(max(span)), float(min(span))
    try:
        hull = ConvexHull(xy)
        hpts = xy[hull.vertices]
    except Exception:
        span = xy.max(axis=0) - xy.min(axis=0)
        return float(max(span)), float(min(span))
    best_area = float("inf")
    best_dims = (0.0, 0.0)
    n = len(hpts)
    for i in range(n):
        e = hpts[(i + 1) % n] - hpts[i]
        el = float(np.hypot(e[0], e[1]))
        if el < 1e-12:
            continue
        ux, uy = e[0] / el, e[1] / el
        proj_u = hpts[:, 0] * ux + hpts[:, 1] * uy
        proj_v = -hpts[:, 0] * uy + hpts[:, 1] * ux
        du = float(proj_u.max() - proj_u.min())
        dv = float(proj_v.max() - proj_v.min())
        area = du * dv
        if area < best_area:
            best_area = area
            best_dims = (max(du, dv), min(du, dv))
    return best_dims


def obb_extents(verts):
    """Return sorted [long, mid, short] extents using Z-up minimum-area XY rectangle + Z span."""
    lxy, sxy = min_area_rect_xy(verts)
    dz = float(verts[:, 2].max() - verts[:, 2].min())
    return sorted([lxy, sxy, dz], reverse=True)


def surface_gap(va, fa, vb, fb):
    """Exact-ish surface-to-surface closest distance in metres via dense surface cKDTree."""
    pa = sample_mesh_surface(va, fa, n_samples=10000, seed=1)
    pb = sample_mesh_surface(vb, fb, n_samples=10000, seed=2)
    tree = cKDTree(pb)
    dists, _ = tree.query(pa, k=1)
    return float(dists.min())


def height_above_surface(va, vb, z_margin=0.02):
    """Vertical clearance (+Z) from object A's lowest point to surface B directly beneath A's XY footprint."""
    amin = va.min(axis=0)
    amax = va.max(axis=0)
    mask = (
        (vb[:, 0] >= amin[0] - z_margin) & (vb[:, 0] <= amax[0] + z_margin) &
        (vb[:, 1] >= amin[1] - z_margin) & (vb[:, 1] <= amax[1] + z_margin)
    )
    ref_z = float(vb[mask, 2].max()) if mask.any() else float(vb[:, 2].max())
    return float(amin[2] - ref_z)


def rasterize_triangles_to_grid(verts, faces, origin, voxel_size, dims):
    """Deterministic pinhole-free voxelization of triangulated mesh surface (spacing <= 0.45 * voxel_size)."""
    shell = np.zeros(tuple(dims), dtype=bool)
    step = 0.45 * voxel_size
    v = verts.astype(np.float64)
    for tri in faces:
        p0, p1, p2 = v[tri[0]], v[tri[1]], v[tri[2]]
        e1 = p1 - p0
        e2 = p2 - p0
        n1 = max(1, int(math.ceil(float(np.linalg.norm(e1)) / step)))
        n2 = max(1, int(math.ceil(float(np.linalg.norm(e2)) / step)))
        n = max(n1, n2)
        if n == 1:
            pts = np.vstack([p0, p1, p2])
        else:
            # Uniform barycentric grid on triangle (i + j <= n)
            ii, jj = np.meshgrid(np.arange(n + 1), np.arange(n + 1), indexing="ij")
            mask = (ii + jj) <= n
            u = ii[mask].astype(np.float64) / n
            w = jj[mask].astype(np.float64) / n
            pts = p0[None, :] + u[:, None] * e1[None, :] + w[:, None] * e2[None, :]
        ijk = np.floor((pts - origin[None, :]) / voxel_size).astype(int)
        ijk = np.clip(ijk, 0, dims - 1)
        shell[ijk[:, 0], ijk[:, 1], ijk[:, 2]] = True
    return shell


def cavity_volume_m3(verts, faces, grid_n=72):
    """Two-pass 3D voxel flood-fill computing interior capacity of an open-top container.

    Pass 1 (open top): flood-fill from all 6 boundaries -> reaches exterior air + open interior cavity.
      Solid material & sealed hollow interiors are NOT reached (solid cylinders score 0!).
    Pass 2 (flat cap at rim): flood-fill from X/Y/bottom boundaries only -> reaches strictly exterior air.
    Interior cavity = (reached in Pass 1) & (~reached in Pass 2).
    """
    if len(verts) < 4 or len(faces) < 4:
        return 0.0
    vmin = verts.min(axis=0).astype(np.float64)
    vmax = verts.max(axis=0).astype(np.float64)
    span = vmax - vmin
    if np.any(span <= 1e-6):
        return 0.0

    # Uniform cubic voxel size with 3-voxel air padding on every side
    pad_vox = 3
    voxel_size = float(span.max()) / (grid_n - 2 * pad_vox)
    origin = vmin - pad_vox * voxel_size
    dims = np.ceil((vmax - origin) / voxel_size).astype(int) + pad_vox
    dims = np.clip(dims, 8, 128)

    # Exact deterministic pinhole-free surface voxelization
    shell = rasterize_triangles_to_grid(verts, faces, origin, voxel_size, dims)

    free = ~shell
    struct6 = ndimage.generate_binary_structure(3, 1)

    # Pass 1: all 6 borders are exterior+open-top seeds
    labeled1, _ = ndimage.label(free, structure=struct6)
    border_labels1 = set()
    for sl in (
        labeled1[0, :, :], labeled1[-1, :, :],
        labeled1[:, 0, :], labeled1[:, -1, :],
        labeled1[:, :, 0], labeled1[:, :, -1],
    ):
        border_labels1.update(np.unique(sl).tolist())
    border_labels1.discard(0)
    open_air = np.isin(labeled1, list(border_labels1))

    # Pass 2: place a flat virtual lid at the container rim z_rim (highest occupied z-slice)
    occ_z = np.where(shell.any(axis=(0, 1)))[0]
    if len(occ_z) == 0:
        return 0.0
    z_rim_idx = int(occ_z.max())
    free_capped = free.copy()
    free_capped[:, :, z_rim_idx:] = False

    labeled2, _ = ndimage.label(free_capped, structure=struct6)
    border_labels2 = set()
    for sl in (
        labeled2[0, :, :], labeled2[-1, :, :],
        labeled2[:, 0, :], labeled2[:, -1, :],
        labeled2[:, :, 0],
    ):
        border_labels2.update(np.unique(sl).tolist())
    border_labels2.discard(0)
    exterior_below_rim = np.isin(labeled2, list(border_labels2))

    cavity = open_air & free_capped & (~exterior_below_rim)
    return float(cavity.sum()) * (voxel_size ** 3)


def horizontal_slice_points(verts, faces, z_val):
    """Exact intersection points of triangulated mesh with plane z = z_val."""
    v = verts.astype(np.float64)
    z = v[:, 2]
    pts = []
    # Check each triangle edge crossing z_val
    for e0, e1 in ((0, 1), (1, 2), (2, 0)):
        i0 = faces[:, e0]
        i1 = faces[:, e1]
        z0 = z[i0]
        z1 = z[i1]
        cross = ((z0 <= z_val) & (z1 > z_val)) | ((z1 <= z_val) & (z0 > z_val))
        if not np.any(cross):
            continue
        p0 = v[i0[cross]]
        p1 = v[i1[cross]]
        dz = p1[:, 2] - p0[:, 2]
        t = (z_val - p0[:, 2]) / dz
        p = p0 + t[:, None] * (p1 - p0)
        pts.append(p[:, :2])
    if not pts:
        return np.zeros((0, 2), dtype=np.float64)
    return np.vstack(pts)


def slice_outer_perimeter_and_diameter(verts, faces, z_frac=0.85):
    """Compute outer convex-hull perimeter & max diameter of horizontal slice at z_frac."""
    zmin = float(verts[:, 2].min())
    zmax = float(verts[:, 2].max())
    z_val = zmin + z_frac * (zmax - zmin)
    pts = horizontal_slice_points(verts, faces, z_val)
    if len(pts) < 3:
        return 0.0, 0.0
    hull = ConvexHull(pts)
    hv = pts[hull.vertices]
    diffs = np.roll(hv, -1, axis=0) - hv
    perim = float(np.linalg.norm(diffs, axis=1).sum())
    # Max pairwise distance on convex hull vertices = exact diameter
    dmat = np.linalg.norm(hv[:, None, :] - hv[None, :, :], axis=-1)
    diam = float(dmat.max())
    return perim, diam


def point_in_hull_xy(pt_xy, hull_verts_xy, margin=0.01):
    """Check if 2D point lies inside (or within `margin` m of) a 2D convex polygon."""
    try:
        hull = ConvexHull(hull_verts_xy)
    except Exception:
        return False
    # ConvexHull equations: a*x + b*y + c <= 0 inside (normal is unit length)
    eq = hull.equations
    signed = eq[:, 0] * pt_xy[0] + eq[:, 1] * pt_xy[1] + eq[:, 2]
    return bool(np.all(signed <= margin))


def is_inside_container(obj_verts, cont_verts, xy_margin=0.01, z_bottom_margin=0.02):
    """Judge rule: lowest point lies inside container's XY convex hull and strictly below rim."""
    if len(obj_verts) == 0 or len(cont_verts) == 0:
        return False
    z_min_obj = float(obj_verts[:, 2].min())
    z_min_cont = float(cont_verts[:, 2].min())
    z_max_cont = float(cont_verts[:, 2].max())
    if z_min_obj >= z_max_cont - 0.002:
        return False
    if z_min_obj < z_min_cont - z_bottom_margin:
        return False
    # Lowest 5% vertices centroid in XY (robust to tilted narrow items like forks)
    thresh = z_min_obj + 0.01
    low_pts = obj_verts[obj_verts[:, 2] <= thresh]
    low_xy = low_pts[:, :2].mean(axis=0)
    return point_in_hull_xy(low_xy, cont_verts[:, :2], margin=xy_margin)


# ------------------------------------------------------------------ camera / mask projection

def load_gt_masks(gt_dir, frame_idx):
    """Load private GT 2D instance masks: gt/masks/frame_XXXX.png + .json."""
    mp = Path(gt_dir) / "masks" / f"frame_{frame_idx:04d}.png"
    jp = Path(gt_dir) / "masks" / f"frame_{frame_idx:04d}.json"
    if not mp.exists() or not jp.exists():
        return None, None
    mask = np.array(Image.open(mp))
    meta = json.loads(jp.read_text())
    return mask, meta


def entity_mask_from_vis(vis_npz, entity_ids_set):
    """Binary 2D mask of union of entity_ids_set from extracted BVH vis_fXXXX.npz."""
    obj_map = vis_npz["obj_map"]
    order = list(vis_npz["entity_order"])
    indices = [i for i, eid in enumerate(order) if eid in entity_ids_set]
    if not indices:
        return np.zeros_like(obj_map, dtype=bool)
    return np.isin(obj_map, indices)


def compute_mask_iou(pred_mask, gt_mask_bool, align_centroid=False):
    """Resize pred_mask to gt_mask_bool shape with nearest-neighbor and compute exact IoU.

    If align_centroid=True, translates pred_mask so its 2D mask centroid aligns with gt_mask_bool's
    centroid before computing IoU. This decouples 3D shape quality from small camera pose drift.
    """
    if pred_mask.shape != gt_mask_bool.shape:
        pred_u8 = cv2.resize(
            pred_mask.astype(np.uint8),
            (gt_mask_bool.shape[1], gt_mask_bool.shape[0]),
            interpolation=cv2.INTER_NEAREST,
        )
        pred_b = pred_u8 > 0
    else:
        pred_b = pred_mask
    if align_centroid and pred_b.any() and gt_mask_bool.any():
        py, px = np.where(pred_b)
        gy, gx = np.where(gt_mask_bool)
        dy = int(round(float(gy.mean() - py.mean())))
        dx = int(round(float(gx.mean() - px.mean())))
        if dy != 0 or dx != 0:
            H, W = pred_b.shape
            shifted = np.zeros_like(pred_b)
            ys = py + dy
            xs = px + dx
            valid = (ys >= 0) & (ys < H) & (xs >= 0) & (xs < W)
            shifted[ys[valid], xs[valid]] = True
            pred_b = shifted
    inter = int(np.logical_and(pred_b, gt_mask_bool).sum())
    union = int(np.logical_or(pred_b, gt_mask_bool).sum())
    return (inter / union) if union > 0 else 0.0


def build_descendant_map(entities):
    children = {}
    for e in entities:
        p = e.get("parent")
        if p:
            children.setdefault(p, []).append(e["id"])

    def walk(eid, seen):
        res = {eid}
        seen.add(eid)
        for c in children.get(eid, []):
            if c not in seen:
                res |= walk(c, seen)
        return res

    return {e["id"]: walk(e["id"], set()) for e in entities}


def gt_mask_for_label(mask_arr, meta, gid):
    """Return boolean 2D mask for GT label `gid`, unioning any child labels listed in meta['children']."""
    lbl_to_code = {v: int(k) for k, v in meta.get("id_to_label", {}).items()}
    labels = [gid] + list(meta.get("children", {}).get(gid, []))
    codes = [lbl_to_code[l] for l in labels if l in lbl_to_code]
    if not codes:
        return None
    return np.isin(mask_arr, codes)


def match_by_projection(gt_dir, vis_by_frame, entities, desc_map, min_iou=0.25):
    """BenchCAD T6 style zero-ID binding: match GT object ids to submission entity ids via 2D mask IoU."""
    gt_objs = set()
    gt_masks_per_frame = {}
    for fidx, vis in vis_by_frame.items():
        mask_arr, meta = load_gt_masks(gt_dir, fidx)
        if mask_arr is None:
            continue
        gt_masks_per_frame[fidx] = (mask_arr, meta)
        for gid in meta.get("id_to_label", {}).values():
            gt_objs.add(gid)

    gt_list = sorted(gt_objs)
    sub_list = [e["id"] for e in entities]
    if not gt_list or not sub_list or not gt_masks_per_frame:
        return {}, {}

    # Compute mean IoU across all keyframes where each GT object is visible
    iou_mat = np.zeros((len(gt_list), len(sub_list)), dtype=np.float64)
    for gi, gid in enumerate(gt_list):
        for si, sid in enumerate(sub_list):
            ious = []
            for fidx, (mask_arr, meta) in gt_masks_per_frame.items():
                gt_b = gt_mask_for_label(mask_arr, meta, gid)
                if gt_b is None or not gt_b.any():
                    continue
                is_parent = bool(meta.get("children", {}).get(gid))
                m_sub = entity_mask_from_vis(vis_by_frame[fidx], desc_map[sid] if is_parent else {sid})
                ious.append(compute_mask_iou(m_sub, gt_b))
            if ious:
                iou_mat[gi, si] = float(np.mean(ious))

    row_ind, col_ind = linear_sum_assignment(-iou_mat)
    binding = {}
    iou_scores = {}
    for r, c in zip(row_ind, col_ind):
        sc = float(iou_mat[r, c])
        iou_scores[gt_list[r]] = round(sc, 4)
        if sc >= min_iou:
            binding[gt_list[r]] = sub_list[c]
    return binding, iou_scores


def silhouette_iou_for_entity(gt_dir, vis_by_frame, gt_obj_id, sub_eid, desc_map, align_centroid=False):
    """Compute mean projected 2D silhouette IoU of bound submission entity against hidden GT masks."""
    ious = []
    for fidx, vis in vis_by_frame.items():
        mask_arr, meta = load_gt_masks(gt_dir, fidx)
        if mask_arr is None:
            continue
        gt_b = gt_mask_for_label(mask_arr, meta, gt_obj_id)
        if gt_b is None or not gt_b.any():
            continue
        is_parent = bool(meta.get("children", {}).get(gt_obj_id))
        m_sub = entity_mask_from_vis(vis, desc_map[sub_eid] if is_parent else {sub_eid})
        ious.append(compute_mask_iou(m_sub, gt_b, align_centroid=align_centroid))
    return float(np.mean(ious)) if ious else None


def ray_hit_at_pixel(vis_npz, u_px, v_px, allowed_eids=None, search_radius_px=6):
    """Lookup 3D surface hit point at normalized video pixel (u_px, v_px) from exact BVH map."""
    stride = int(vis_npz["stride"])
    obj_map = vis_npz["obj_map"]
    hit_pts = vis_npz["hit_pts"]
    order = list(vis_npz["entity_order"])
    hs, ws = obj_map.shape
    ix0 = int(round((u_px - 0.5 * stride) / stride))
    iy0 = int(round((v_px - 0.5 * stride) / stride))
    ix0 = max(0, min(ws - 1, ix0))
    iy0 = max(0, min(hs - 1, iy0))

    allowed_idx = None
    if allowed_eids is not None:
        allowed_idx = {i for i, eid in enumerate(order) if eid in allowed_eids}

    # Check exact pixel first, then spiral out up to search_radius_px
    rad = max(0, int(math.ceil(search_radius_px / stride)))
    best = None
    best_r2 = 1e9
    for dy in range(-rad, rad + 1):
        for dx in range(-rad, rad + 1):
            r2 = dx * dx + dy * dy
            if r2 > rad * rad or r2 >= best_r2:
                continue
            iy, ix = iy0 + dy, ix0 + dx
            if not (0 <= iy < hs and 0 <= ix < ws):
                continue
            oi = int(obj_map[iy, ix])
            if oi < 0:
                continue
            if allowed_idx is not None and oi not in allowed_idx:
                continue
            pt = hit_pts[iy, ix]
            if np.all(np.isfinite(pt)):
                best = (pt.astype(np.float64), order[oi], math.sqrt(r2) * stride)
                best_r2 = r2
    return best


# ------------------------------------------------------------------ anti-cheat gates

def check_manifest_bbox_consistency(summary, frame0_stats, tol_m=0.025):
    """Catch submissions whose manifest.json bbox_m lies relative to actual Blender geometry."""
    mismatches = []
    for e in summary.get("entities", []):
        eid = e["id"]
        decl = e.get("bbox_m")
        st = frame0_stats.get(eid)
        if not decl or not st or st["aabb_min"] is None:
            continue
        dmin = np.asarray(decl.get("min", [0, 0, 0]), dtype=np.float64)
        dmax = np.asarray(decl.get("max", [0, 0, 0]), dtype=np.float64)
        amin = np.asarray(st["aabb_min"], dtype=np.float64)
        amax = np.asarray(st["aabb_max"], dtype=np.float64)
        err = float(max(np.abs(dmin - amin).max(), np.abs(dmax - amax).max()))
        if err > tol_m:
            mismatches.append({"id": eid, "max_err_m": round(err, 4)})
    return mismatches


# ------------------------------------------------------------------ main scoring

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--extracted", required=True)
    ap.add_argument("--gt", required=True)
    ap.add_argument("--submission", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--binding-mode", default="", choices=["", "id", "projection", "hybrid"])
    ap.add_argument("--disable-shape-gate", action="store_true")
    ap.add_argument("--align-silhouette", action="store_true")
    args = ap.parse_args()

    ext_dir = Path(args.extracted)
    gt_dir = Path(args.gt)
    gt = json.loads((gt_dir / "gt.json").read_text())
    summary = json.loads((ext_dir / "scene_extracted.json").read_text())

    binding_mode = args.binding_mode or gt.get("binding_mode", "hybrid")
    tol_rel = float(gt.get("tolerance_rel", 0.10))
    tol_abs = float(gt.get("tolerance_abs", 0.005))
    min_sil_iou = float(gt.get("min_silhouette_iou", 0.40))
    min_proj_iou = float(gt.get("min_projection_iou", 0.25))

    entities = summary.get("entities", [])
    ent_by_id = {e["id"]: e for e in entities}
    desc_map = build_descendant_map(entities)
    frames_stats = summary.get("frames", {})

    # Load mesh NPZs and vis NPZs
    meshes_by_frame = {}
    for p in sorted(ext_dir.glob("meshes_f*.npz")):
        fidx = int(p.stem.split("_f")[1])
        meshes_by_frame[fidx] = np.load(p)
    vis_by_frame = {}
    for p in sorted(ext_dir.glob("vis_f*.npz")):
        fidx = int(p.stem.split("_f")[1])
        vis_by_frame[fidx] = np.load(p, allow_pickle=True)

    def get_mesh(eid, fidx=0):
        npz = meshes_by_frame[fidx]
        vk, fk = f"v__{eid}", f"f__{eid}"
        if vk not in npz:
            return np.zeros((0, 3), dtype=np.float32), np.zeros((0, 3), dtype=np.int32)
        return npz[vk], npz[fk]

    # 1. Anti-cheat manifest consistency check
    bbox_mismatches = check_manifest_bbox_consistency(summary, frames_stats.get("0", {}))
    mismatched_ids = {m["id"] for m in bbox_mismatches}

    # 2. Projection binding (always computed for diagnostics; authoritative in projection mode)
    proj_binding, proj_ious = match_by_projection(gt_dir, vis_by_frame, entities, desc_map, min_iou=min_proj_iou)

    def resolve_entity(gt_obj_id):
        if binding_mode == "projection":
            return proj_binding.get(gt_obj_id)
        # id or hybrid
        return gt_obj_id if gt_obj_id in ent_by_id else None

    def resolve_class_entities(cls_name):
        """Find top-level entities belonging to a countable class (never double-count child parts)."""
        if binding_mode == "projection":
            # In projection mode, match all GT masks prefixed with "<cls_name>_"
            matched = [sub_id for g_id, sub_id in proj_binding.items()
                       if g_id == cls_name or g_id.startswith(cls_name + "_")]
            matched_set = set(matched)
            return [sid for sid in matched if ent_by_id[sid].get("parent") not in matched_set]
        # Contracted class field or id prefix
        matched = [
            e["id"] for e in entities
            if e.get("class") == cls_name or e["id"] == cls_name or e["id"].startswith(cls_name + "_")
        ]
        matched_set = set(matched)
        return [eid for eid in matched if ent_by_id[eid].get("parent") not in matched_set]

    def check_gates(m, bound_pairs):
        """Enforce anti-cheat gates on all bound (gt_id, sub_eid) pairs for measurement m."""
        reasons = []
        sil_details = {}
        for gid, sid in bound_pairs:
            if sid in mismatched_ids:
                reasons.append(f"manifest_bbox_mismatch({sid})")
            st = frames_stats.get("0", {}).get(sid, {})
            if m.get("require_watertight") and not st.get("watertight", False):
                reasons.append(f"not_watertight({sid}:boundary={st.get('boundary_edges')})")
            if not args.disable_shape_gate and binding_mode in ("hybrid", "projection"):
                siou = silhouette_iou_for_entity(
                    gt_dir, vis_by_frame, gid, sid, desc_map, align_centroid=args.align_silhouette
                )
                if siou is not None:
                    sil_details[gid] = round(siou, 4)
                    gate_thr = m.get("min_silhouette_iou", min_sil_iou)
                    if siou < gate_thr:
                        reasons.append(f"silhouette_iou_too_low({gid}->{sid}:{siou:.3f}<{gate_thr})")
        return reasons, sil_details

    rows = []
    for m in gt["measurements"]:
        mid = m["id"]
        kind = m["kind"]
        expected = m["expected"]
        fidx = int(m.get("frame", 0))
        row = {
            "id": mid, "kind": kind, "expected": expected,
            "unit": m.get("unit", ""), "got": None, "rel_err": None,
            "ok": False, "bound": {}, "gates": {},
        }
        try:
            bound_pairs = []
            if kind == "extent":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                v, _ = get_mesh(sid, fidx)
                if len(v) == 0:
                    raise ValueError("empty mesh")
                if "axis" in m:
                    ax = int(m["axis"])
                    val = float(v[:, ax].max() - v[:, ax].min())
                else:
                    exts = obb_extents(v)
                    idx = {"long": 0, "mid": 1, "short": 2}[m.get("obb_axis", "long")]
                    val = exts[idx]

            elif kind == "gap":
                sa, sb = resolve_entity(m["a"]), resolve_entity(m["b"])
                if not sa or not sb:
                    raise KeyError(f"{m['a']},{m['b']}")
                bound_pairs += [(m["a"], sa), (m["b"], sb)]
                va, fa = get_mesh(sa, fidx)
                vb, fb = get_mesh(sb, fidx)
                val = surface_gap(va, fa, vb, fb)

            elif kind == "height_above":
                sa, sb = resolve_entity(m["object"]), resolve_entity(m["below"])
                if not sa or not sb:
                    raise KeyError(f"{m['object']},{m['below']}")
                bound_pairs += [(m["object"], sa), (m["below"], sb)]
                va, _ = get_mesh(sa, fidx)
                vb, _ = get_mesh(sb, fidx)
                val = height_above_surface(va, vb)

            elif kind == "cavity_volume":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                v, f = get_mesh(sid, fidx)
                val = cavity_volume_m3(v, f, grid_n=int(m.get("grid_n", 72))) * float(m.get("scale", 1e6))

            elif kind == "solid_volume":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                val = float(frames_stats[str(fidx)][sid]["signed_volume_m3"]) * float(m.get("scale", 1e6))

            elif kind in ("outer_perimeter", "cross_section_diameter"):
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                v, f = get_mesh(sid, fidx)
                perim, diam = slice_outer_perimeter_and_diameter(v, f, z_frac=float(m.get("z_frac", 0.85)))
                val = perim if kind == "outer_perimeter" else diam

            elif kind == "count_inside":
                sc = resolve_entity(m["container"])
                if not sc:
                    raise KeyError(m["container"])
                bound_pairs.append((m["container"], sc))
                vc, _ = get_mesh(sc, fidx)
                cands = resolve_class_entities(m["class"])
                inside_ids = []
                for cid in cands:
                    vo, _ = get_mesh(cid, fidx)
                    if is_inside_container(vo, vc):
                        inside_ids.append(cid)
                row["bound"]["matched_inside"] = inside_ids
                val = float(len(inside_ids))

            elif kind == "mass":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                mk = ent_by_id[sid].get("mass_kg")
                if mk is None:
                    raise ValueError("mass_kg missing")
                val = float(mk) * float(m.get("scale", 1.0))

            elif kind == "declared":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                prop = m["property"]
                if prop not in ent_by_id[sid] or ent_by_id[sid][prop] is None:
                    raise ValueError(f"{prop} missing")
                val = float(ent_by_id[sid][prop])

            elif kind == "motion_distance":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                f0 = int(m.get("frame_start", 0))
                f1 = int(m.get("frame_end", 15))
                v0, _ = get_mesh(sid, f0)
                v1, _ = get_mesh(sid, f1)
                c0 = v0.mean(axis=0).astype(np.float64)
                c1 = v1.mean(axis=0).astype(np.float64)
                val = float(np.linalg.norm(c1 - c0))

            elif kind == "px_area":
                sid = resolve_entity(m["object"])
                if not sid:
                    raise KeyError(m["object"])
                bound_pairs.append((m["object"], sid))
                vis = vis_by_frame[fidx]
                stride = int(vis["stride"])
                mask = entity_mask_from_vis(vis, desc_map[sid])
                val = float(mask.sum()) * (stride * stride)

            elif kind == "ray_two_point_distance":
                # Deterministic sub-object 2-point distance via hidden GT keyframe clicks!
                vis = vis_by_frame[fidx]
                allow_a = allow_b = None
                if m.get("object_a"):
                    sa = resolve_entity(m["object_a"])
                    if not sa:
                        raise KeyError(m["object_a"])
                    bound_pairs.append((m["object_a"], sa))
                    allow_a = desc_map[sa]
                if m.get("object_b"):
                    sb = resolve_entity(m["object_b"])
                    if not sb:
                        raise KeyError(m["object_b"])
                    bound_pairs.append((m["object_b"], sb))
                    allow_b = desc_map[sb]
                rad = float(m.get("ray_search_radius_px", 8))
                ha = ray_hit_at_pixel(vis, m["click_a"][0], m["click_a"][1], allowed_eids=allow_a, search_radius_px=rad)
                hb = ray_hit_at_pixel(vis, m["click_b"][0], m["click_b"][1], allowed_eids=allow_b, search_radius_px=rad)
                if ha is None or hb is None:
                    raise ValueError(f"ray miss (a={'ok' if ha else 'miss'}, b={'ok' if hb else 'miss'})")
                row["bound"]["ray_a"] = {"hit_entity": ha[1], "offset_px": round(ha[2], 1)}
                row["bound"]["ray_b"] = {"hit_entity": hb[1], "offset_px": round(hb[2], 1)}
                val = float(np.linalg.norm(ha[0] - hb[0]))

            else:
                raise KeyError(f"unknown kind: {kind}")

            row["bound"].update({gid: sid for gid, sid in bound_pairs})
            row["got"] = round(val, 5)

            gate_fails, sil_details = check_gates(m, bound_pairs)
            row["gates"] = {"silhouette_iou": sil_details, "failed": gate_fails}

            if kind == "count_inside":
                num_ok = (int(round(val)) == int(round(expected)))
                row["rel_err"] = 0.0 if num_ok else abs(val - expected) / max(1.0, abs(expected))
            else:
                err = abs(val - expected)
                denom = abs(expected)
                m_rel = float(m.get("tolerance_rel", tol_rel))
                m_abs = float(m.get("tolerance_abs", tol_abs))
                row["rel_err"] = round(err / denom, 5) if denom > 1e-9 else round(err, 5)
                num_ok = err <= max(m_abs, m_rel * denom)

            row["numeric_ok"] = bool(num_ok)
            row["ok"] = bool(num_ok and not gate_fails)
            if gate_fails:
                row["why"] = "; ".join(gate_fails)
        except Exception as exc:
            row["why"] = f"{type(exc).__name__}: {exc}"
        rows.append(row)

    passed = sum(1 for r in rows if r["ok"])
    numeric_passed = sum(1 for r in rows if r.get("numeric_ok"))
    result = {
        "state": "scored",
        "binding_mode": binding_mode,
        "shape_gate_enabled": not args.disable_shape_gate,
        "score": round(passed / len(rows), 4) if rows else 0.0,
        "numeric_only_score": round(numeric_passed / len(rows), 4) if rows else 0.0,
        "all_pass": passed == len(rows),
        "passed": passed,
        "numeric_passed": numeric_passed,
        "total": len(rows),
        "anti_cheat": {
            "manifest_bbox_mismatches": bbox_mismatches,
            "projection_matched_count": len(proj_binding),
            "projection_ious": proj_ious,
        },
        "measurements": rows,
    }
    Path(args.out).write_text(json.dumps(result, indent=1))
    print(f"scored {passed}/{len(rows)} (numeric {numeric_passed}/{len(rows)}) mode={binding_mode}")


if __name__ == "__main__":
    main()
