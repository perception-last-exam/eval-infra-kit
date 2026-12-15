"""Generate private ground truth (gt.json + keyframe 2D instance masks) for tests/tasks/det-kitchen/gt/
from the extracted oracle scene. Runs inside r2s-base:0.2 (system python3).
"""
import json
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image


def main():
    ext_dir = Path(sys.argv[1])
    gt_dir = Path(sys.argv[2])
    masks_dir = gt_dir / "masks"
    masks_dir.mkdir(parents=True, exist_ok=True)

    summary = json.loads((ext_dir / "scene_extracted.json").read_text())
    children_map = {}
    for e in summary["entities"]:
        if e.get("parent"):
            children_map.setdefault(e["parent"], []).append(e["id"])

    # Export integer-coded 2D instance masks for frames 0 and 15 (0 = background, 1..N = entity_order)
    vis0 = np.load(ext_dir / "vis_f0000.npz", allow_pickle=True)
    vis15 = np.load(ext_dir / "vis_f0015.npz", allow_pickle=True)

    for fidx, vis in ((0, vis0), (15, vis15)):
        obj_map = vis["obj_map"]
        order = list(vis["entity_order"])
        # Shift by +1 so background (-1) -> 0, entity i -> i+1
        encoded = (obj_map + 1).astype(np.uint8)
        Image.fromarray(encoded).save(masks_dir / f"frame_{fidx:04d}.png")
        meta = {
            "frame": fidx,
            "stride": int(vis["stride"]),
            "width": int(vis["width"]),
            "height": int(vis["height"]),
            "id_to_label": {str(i + 1): eid for i, eid in enumerate(order)},
            "children": children_map,
        }
        (masks_dir / f"frame_{fidx:04d}.json").write_text(json.dumps(meta, indent=1))

    # Pick exact GT clicks on frame 0 for ray_two_point_distance:
    #   click_a = center of visible pixels of ceramic_mug_handle
    #   click_b = center of visible pixels of apple
    order0 = list(vis0["entity_order"])
    stride0 = int(vis0["stride"])
    obj_map0 = vis0["obj_map"]
    hit0 = vis0["hit_pts"]

    def center_click_and_pt(eid):
        idx = order0.index(eid)
        ys, xs = np.where(obj_map0 == idx)
        assert len(xs) > 0, f"{eid} not visible in frame 0!"
        # Pick the visible pixel closest to the centroid of its 2D mask (guaranteed on-object!)
        cy, cx = ys.mean(), xs.mean()
        best_k = int(np.argmin((ys - cy) ** 2 + (xs - cx) ** 2))
        iy, ix = int(ys[best_k]), int(xs[best_k])
        u_px = (ix + 0.5) * stride0
        v_px = (iy + 0.5) * stride0
        pt3d = hit0[iy, ix].astype(np.float64)
        return [round(float(u_px), 1), round(float(v_px), 1)], pt3d

    click_hdl, pt_hdl = center_click_and_pt("ceramic_mug_handle")
    click_app, pt_app = center_click_and_pt("apple")
    dist_hdl_app = float(np.linalg.norm(pt_hdl - pt_app))

    # Exact visible apple pixel area on frame 15
    order15 = list(vis15["entity_order"])
    stride15 = int(vis15["stride"])
    apple_px_f15 = float((vis15["obj_map"] == order15.index("apple")).sum()) * (stride15 * stride15)

    # Exact analytical ground truth values (cross-checked directly against oracle build parameters!)
    # Hollow mug: inner_r = 0.039, inner_h = 0.100 - 0.008 = 0.092 -> pi * 0.039^2 * 0.092 * 1e6 = 439.60 mL
    mug_cavity_ml = math.pi * (0.039 ** 2) * 0.092 * 1e6
    # Mug outer rim perimeter at z_frac=0.88 (above handle top z=0.081): 2 * pi * 0.044 = 0.27646 m
    mug_rim_perim_m = 2.0 * math.pi * 0.044

    gt = {
        "scene_id": "det-kitchen",
        "binding_mode": "hybrid",
        "tolerance_rel": 0.10,
        "tolerance_abs": 0.005,
        "min_silhouette_iou": 0.55,
        "min_projection_iou": 0.25,
        "measurements": [
            # --- Object-level geometric & semantic measurements ---
            {"id": "apple_obb_long_extent", "kind": "extent", "object": "apple", "obb_axis": "long",
             "expected": 0.084, "unit": "m", "require_watertight": True},
            {"id": "pot_to_lid_surface_gap", "kind": "gap", "a": "steel_pot", "b": "glass_lid",
             "expected": 0.018, "unit": "m", "tolerance_abs": 0.003},
            {"id": "mug_clearance_on_counter", "kind": "height_above", "object": "ceramic_mug", "below": "counter_top",
             "expected": 0.0, "unit": "m", "tolerance_abs": 0.005},
            {"id": "mug_interior_cavity_ml", "kind": "cavity_volume", "object": "ceramic_mug",
             "expected": round(mug_cavity_ml, 2), "unit": "mL", "scale": 1e6, "grid_n": 76, "require_watertight": True},
            {"id": "forks_inside_cutlery_cup", "kind": "count_inside", "class": "fork", "container": "cutlery_cup",
             "expected": 3, "unit": "count"},
            {"id": "apple_mass_g", "kind": "mass", "object": "apple", "scale": 1000.0,
             "expected": 195.0, "unit": "g"},
            {"id": "steel_pot_temperature_c", "kind": "declared", "object": "steel_pot", "property": "temperature_c",
             "expected": 62.0, "unit": "degC"},
            {"id": "drawer_pullout_distance", "kind": "motion_distance", "object": "cabinet_drawer",
             "frame_start": 0, "frame_end": 15, "expected": 0.320, "unit": "m"},
            {"id": "apple_visible_px_area_f15", "kind": "px_area", "object": "apple", "frame": 15,
             "expected": round(apple_px_f15, 1), "unit": "px"},

            # --- Intra-object & sub-object measurements (the hard cases in the Slack thread!) ---
            {"id": "mug_outer_rim_perimeter", "kind": "outer_perimeter", "object": "ceramic_mug",
             "z_frac": 0.88, "expected": round(mug_rim_perim_m, 5), "unit": "m",
             "require_watertight": True, "min_silhouette_iou": 0.72},
            {"id": "mug_handle_height", "kind": "extent", "object": "ceramic_mug_handle", "axis": 2,
             "expected": 0.062, "unit": "m", "require_watertight": True},
            {"id": "ray_handle_to_apple_distance", "kind": "ray_two_point_distance",
             "object_a": "ceramic_mug_handle", "object_b": "apple", "frame": 0,
             "click_a": click_hdl, "click_b": click_app, "ray_search_radius_px": 10,
             "expected": round(dist_hdl_app, 5), "unit": "m"},
        ],
    }
    (gt_dir / "gt.json").write_text(json.dumps(gt, indent=1))
    print(f"Wrote GT to {gt_dir}: cavity={mug_cavity_ml:.1f}mL, rim_perim={mug_rim_perim_m:.4f}m, "
          f"ray_dist={dist_hdl_app:.4f}m (clicks {click_hdl} -> {click_app}), apple_px_f15={apple_px_f15:.0f}")


if __name__ == "__main__":
    main()
