"""All numbers measured on a submission's Snapshot, and their comparison with the ground truth.

Sizes, distances, angles and times need no alignment of the two scenes. Only three things do: telling several objects of one
kind apart (which cube is which), the pixel areas, and the reported placement errors. They use one rigid fit (turn about the
vertical and shift, no scaling) of the objects that exist once.
"""
import re

import cv2
import numpy as np
from scipy.optimize import least_squares, linear_sum_assignment
from scipy.spatial import ConvexHull
from scipy.spatial.distance import cdist

from engines.snapshot import ARM_JOINT, CATEGORIES, COMMAND, OBJECT

GROUPS = {"size": "size", "center_distance": "layout", "gap": "layout", "mask_area": "image", "count": "count", "travel_angle": "motion",
          "direction": "motion", "orbit_radius": "motion", "wagon_pitch": "motion"}        # robot_* -> robot
MOVABLE = ("corn_can", "small_can", "candle", "water_bottle", "plate", "cube_yellow", "cube_black", "cube_pink", "cube_white", "grill_pan",
           "yellow_tray", "sushi")
RIDERS = ("plate", "sushi")             # some of them stand on the wagons
STILL_M, STILL_DEG, ARM_HOLDS_DEG, RESPONDS, ON_TRACK_M, PARALLEL_DEG, CARRIED_M = .02, 10., 2., .5, .01, 10., .01

category = lambda name: OBJECT.match(name)[1]
kind_of = lambda reference: re.sub(r"_\d+$", "", reference)


class Scene:
    """Named objects of a submission: geometry at the start, each with everything below it that is not itself a named object."""

    def __init__(self, snap):
        self.snap = snap
        parent = {b["name"]: b["parent"] for b in snap.bodies}

        def owner(name):
            while name in parent and not OBJECT.match(name):
                name = parent[name]
            return name if OBJECT.match(name) else None
        vertices, faces = {}, {}
        for b in snap.bodies:
            if (o := owner(b["name"])) is None:
                continue
            offset = sum(len(v) for v in vertices.setdefault(o, []))
            vertices[o].append(b["vertices"])
            faces.setdefault(o, []).append(b["faces"] + offset)
        self.dynamic = {b["name"]: b["dynamic"] for b in snap.bodies}
        self.vertices = {o: np.concatenate(v) for o, v in vertices.items() if sum(map(len, v)) > 3}
        self.faces = {o: np.concatenate(faces[o]) for o in self.vertices}
        self.names = sorted(self.vertices)
        self.rect = {o: cv2.minAreaRect(v[:, :2].astype(np.float32)) for o, v in self.vertices.items()}

    def of(self, kind):
        return [n for n in self.names if category(n) == kind]

    def center(self, name):
        return np.array(self.rect[name][0])

    def footprint(self, name):
        flat = self.vertices[name][:, :2]
        hull = flat[ConvexHull(flat).vertices]
        return np.concatenate([hull + (np.roll(hull, -1, 0) - hull) * t for t in np.linspace(0, 1, 40, endpoint=False)])


def align(scene, gt):
    """(turn, shift) taking the submission to the ground-truth frame, from the objects that exist once in both."""
    single = [n for n in gt["objects"] if kind_of(n) == n and len(scene.of(n)) == 1]
    if len(single) < 3:
        return None
    ours = np.array([scene.center(scene.of(n)[0]) for n in single])
    true = np.array([gt["objects"][n]["center"] for n in single])
    place = lambda p: ours @ rotation(p[0]).T + p[1:3] - true
    tries = []
    for a in np.arange(-np.pi, np.pi, np.pi / 4):
        shift = np.median(true - ours @ rotation(a).T, 0)
        tries.append(least_squares(lambda p: place(p).ravel(), [a, *shift], loss="soft_l1", f_scale=.02))
    p = min(tries, key=lambda r: r.cost).x
    ground = ["track"] if "track" in single else single     # the track lies flat on the table; the others might float
    lift = np.median([gt["objects"][n]["z"] - scene.vertices[scene.of(n)[0]][:, 2].min() for n in ground])
    return rotation(p[0]), np.array([*p[1:3], lift])


def rotation(a):
    return np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])


def match(scene, gt, pose):
    """{ground-truth object: submission body}. Kinds with several members are paired by place."""
    found = {}
    for kind in {kind_of(n) for n in gt["objects"]}:
        true = [n for n in gt["objects"] if kind_of(n) == kind]
        ours = scene.of(kind)
        if pose is None or len(true) == len(ours) == 1:
            found.update(zip(true, ours) if len(true) == len(ours) == 1 else ())
            continue
        if ours:
            at = np.array([pose[0] @ scene.center(n) + pose[1][:2] for n in ours])
            rows, cols = linear_sum_assignment(cdist([gt["objects"][n]["center"] for n in true], at))
            found.update({true[r]: ours[c] for r, c in zip(rows, cols)})
    return found


# ---- one function per kind of question; each returns a number, or None if the submission has no answer

def size(scene, names, query, **_):
    v, (_, (a, b), _) = scene.vertices[names[0]], scene.rect[names[0]]
    height = np.ptp(v[:, 2])
    return {"long": max(a, b), "short": min(a, b), "height": height, "diameter": (a + b) / 2, "outer_diameter": (a + b) / 2,
            "edge": (a + b + height) / 3, "inner_diameter": 2 * np.linalg.norm(v[:, :2] - scene.center(names[0]), axis=1).min()}[query["dim"]]


def center_distance(scene, names, **_):
    return np.linalg.norm(scene.center(names[0]) - scene.center(names[1]))


def gap(scene, names, **_):
    return cdist(scene.footprint(names[0]), scene.footprint(names[1])).min()


def mask_area(scene, names, query, gt, pose, **_):
    """Pixels the object covers when the aligned submission is seen through the ground truth's camera."""
    if pose is None:
        return None
    camera = gt["cameras"][f"f{query['frame']:04d}"]
    K, E = np.array(camera["K"]), np.array(camera["world_to_camera"])
    v = scene.vertices[names[0]]
    world = np.c_[v[:, :2] @ pose[0].T, v[:, 2]] + pose[1]
    p = (world @ E[:, :3].T + E[:, 3]) @ K.T
    if (p[:, 2] <= .01).any():
        return None
    pixel = p[:, :2] / p[:, 2:]
    fine = 4                            # drawn larger, because filling a polygon also fills the pixels on its border
    low = pixel.min(0)
    if (np.ptp(pixel, axis=0) > 6000).any():
        return None
    canvas = np.zeros(np.ceil(np.ptp(pixel, axis=0) * fine).astype(int)[::-1] + 3, np.uint8)
    for triangle in np.round(((pixel - low) * fine + 1)[scene.faces[names[0]]] * 16).astype(np.int32):
        cv2.fillConvexPoly(canvas, triangle, 1, shift=4)
    return float(canvas.sum()) / fine**2


def arms(scene, gt, pose):
    """{"left": arm, "right": arm}: the two arms told apart by their bases' places (in the scene's own frame if it cannot be aligned)."""
    found = {}
    for name in scene.of("robot_arm"):
        chain = sorted((int(m[2]), j) for j in scene.snap.joints if (m := ARM_JOINT.match(j["name"])) and m[1] == name and j["type"] == "revolute")
        if chain:
            found[name] = [j for _, j in chain]
    if len(found) != 2:
        return {}
    turn = np.eye(2) if pose is None else pose[0]
    side = lambda n: (turn @ found[n][0]["anchor"][:2])[0]
    left, right = sorted(found, key=side)
    return {"left": (left, found[left]), "right": (right, found[right])}


def off_axis(vector, axis):
    """The part of the vector square to the axis: the same wherever along its axis a joint is placed."""
    return vector - axis * (vector @ axis)


def tilt(vector):
    return np.degrees(np.arccos(np.clip(abs(vector[2]) / (np.linalg.norm(vector) + 1e-9), 0, 1)))


def robot(scene, query, gt, pose, **_):
    both, kind = arms(scene, gt, pose), query["type"]
    if not both:
        return None
    flanges = {side: scene.snap.frames.get(f"{name}_flange") for side, (name, _) in both.items()}
    if kind == "robot_flange_distance":
        return None if None in [f if f is None else 0 for f in flanges.values()] else np.linalg.norm(flanges["left"] - flanges["right"])
    if kind == "robot_base_distance":
        return np.linalg.norm(both["left"][1][0]["anchor"][:2] - both["right"][1][0]["anchor"][:2])
    name, chain = both[query["side"]]
    if kind == "robot_joints":
        return len(chain)
    if kind == "robot_flange_height":
        flange = scene.snap.frames.get(f"{name}_flange")
        return None if flange is None or pose is None else flange[2] + pose[1][2]
    if kind in ("robot_base_to", "robot_flange_to"):
        start, target = chain[0]["anchor"] if kind == "robot_base_to" else flanges[query["side"]], scene.of(query["objects"][1])
        return None if start is None or not target else np.linalg.norm(start[:2] - scene.center(target[0]))
    if len(chain) < 4:
        return None
    if kind == "robot_parallel_axes":
        return sum(abs(j["axis"] @ chain[2]["axis"]) > np.cos(np.radians(PARALLEL_DEG)) for j in chain)
    if kind in ("robot_elbow_height", "robot_wrist_height"):
        return None if pose is None else chain[2 if kind == "robot_elbow_height" else 3]["anchor"][2] + pose[1][2]
    if kind == "robot_lever":
        joint, flange = chain[query["joint"] - 1], flanges[query["side"]]
        return None if flange is None else np.linalg.norm(off_axis(flange - joint["anchor"], joint["axis"]))
    if kind == "robot_gripper_tilt":
        return tilt(chain[-1]["axis"])
    axis = chain[2]["axis"]             # the elbow's; link lengths and the angle are taken square to it
    a, b, c = (off_axis(chain[k]["anchor"], axis) for k in (1, 2, 3))
    upper, fore = a - b, c - b
    if kind in ("robot_upper_arm_tilt", "robot_forearm_tilt"):
        return tilt(upper if kind == "robot_upper_arm_tilt" else fore)
    if kind == "robot_elbow_angle":
        return np.degrees(np.arccos(upper @ fore / (np.linalg.norm(upper) * np.linalg.norm(fore) + 1e-9)))
    return np.linalg.norm(upper if kind == "robot_upper_arm" else fore)


def orbit(scene, name):
    """(angle over time, radius over time, height over time) of the body's middle around the circle it drives on."""
    snap = scene.snap
    if name not in snap.poses:
        return None
    poses = snap.poses[name]
    middle = np.r_[scene.center(name), scene.vertices[name][:, 2].mean()]
    local = quaternion_matrix(poses[0, 3:]).T @ (middle - poses[0, :3])
    path = np.array([p[:3] + quaternion_matrix(p[3:]) @ local for p in poses])
    if np.linalg.norm(path[:, :2] - path[0, :2], axis=1).max() < .05 or not np.isfinite(path).all():
        return None                     # it does not drive
    A = np.c_[2 * path[:, :2], np.ones(len(path))]
    centre = np.linalg.lstsq(A, (path[:, :2]**2).sum(1), rcond=None)[0][:2]
    away = path[:, :2] - centre
    return np.unwrap(np.arctan2(away[:, 1], away[:, 0])), np.linalg.norm(away, axis=1), path[:, 2]


def quaternion_matrix(q):
    w, x, y, z = q / np.linalg.norm(q)
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)], [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def motion(scene, query, **_):
    kind = query["type"]
    if kind == "wagon_pitch":
        wagons, track = scene.of("wagon"), scene.of("track")
        if len(wagons) < 2 or not track:
            return None
        away = np.array([scene.center(w) for w in wagons]) - scene.center(track[0])
        angle = np.sort(np.arctan2(away[:, 1], away[:, 0]))
        steps = np.sort(np.diff(np.r_[angle, angle[0] + 2 * np.pi]))[:-1]       # without the gap where the train is not
        return float(steps.mean() * np.linalg.norm(away, axis=1).mean())
    loco = scene.of("locomotive")
    path = orbit(scene, loco[0]) if loco else None
    if path is None:
        return None
    speed = np.polyfit(scene.snap.times, path[0], 1)[0]
    return {"travel_angle": np.degrees(abs(speed)) * 5, "direction": float(speed > 0), "orbit_radius": path[1].mean()}[kind]


def count(scene, query, **_):
    return len(scene.of(query["objects"][0]))


MEASURE = dict(size=size, center_distance=center_distance, gap=gap, mask_area=mask_area, count=count, travel_angle=motion, direction=motion,
               orbit_radius=motion, wagon_pitch=motion)


def carries(snap, joint):
    """Whether the flange swung about the joint's axis by the angle the joint turned."""
    from scipy.spatial.transform import Rotation
    name = joint["name"]
    flange = snap.frames.get(f"{ARM_JOINT.match(name)[1]}_flange")
    if flange is None or name not in snap.carried or abs(snap.response.get(name, 0.)) < RESPONDS:
        return False
    arm = flange - joint["anchor"]
    due = [Rotation.from_rotvec(joint["axis"] * s * snap.response[name] * COMMAND).apply(arm) - arm for s in (1, -1)]      # (either sense: limits may reverse it)
    return bool(min(np.linalg.norm(snap.carried[name] - d) for d in due) < CARRIED_M)


def physics(scene, gt, pose):
    """Shares in 0..1 that need no ground truth beyond which objects can be picked up."""
    snap, track = scene.snap, scene.of("track")
    rides = lambda n: category(n) in RIDERS and track and np.linalg.norm(scene.center(n) - scene.center(track[0])) < .24
    still, free = [], []
    for n in scene.names:
        if category(n) in ("locomotive", "wagon", "robot_arm", "flame") or rides(n):
            continue
        if category(n) in MOVABLE:
            free.append(scene.dynamic[n])
        start, end = snap.poses[n][0], snap.poses[n][-1]
        turned = np.degrees(2 * np.arccos(np.clip(abs(start[3:] @ end[3:]), 0, 1)))
        still.append(bool(np.linalg.norm(end[:3] - start[:3]) < STILL_M and turned < STILL_DEG))
    arm_joints = [j for j in snap.joints if ARM_JOINT.match(j["name"])]
    joints = [j["name"] for j in arm_joints]
    path = orbit(scene, scene.of("locomotive")[0]) if scene.of("locomotive") else None
    share = lambda values: float(np.mean(values)) if len(values) else 0.
    return {"objects stay where they were put": share(still), "objects that can be picked up are free bodies": share(free),
            "arms hold their pose": share([np.degrees(np.ptp(snap.angles[j])) < ARM_HOLDS_DEG if j in snap.angles else False for j in joints]),
            "arm joints follow a command": share([RESPONDS < snap.response.get(j, 0.) < 2 - RESPONDS for j in joints]),
            "turning a joint swings the gripper": share([carries(snap, j) for j in arm_joints]),
            "the train stays on its circle": float(path is not None and np.ptp(path[1]) < ON_TRACK_M and np.ptp(path[2]) < ON_TRACK_M)}


def describe(q):
    points = [f"{k[-1].upper()}: {q[k]}" for k in ("point_a", "point_b") if q[k]]
    return "; ".join([q["definition"], *points, *([q["object"]] if q["object"] else [])])


def evaluate(snap, gt):
    """The report: every question with the measured value and verdict, the score of each group and their mean."""
    report = dict(engine=snap.engine, error=snap.error, groups={}, score=0., questions=[], physics={}, placement_error_m={})
    if not snap.bodies:
        return report
    scene = Scene(snap)
    pose = align(scene, gt)
    pairs = match(scene, gt, pose)
    for q in gt["queries"]:
        query = q["evaluator"]
        kind = query["type"]
        about_objects = kind in ("size", "center_distance", "gap", "mask_area")
        names = [pairs.get(n) or (scene.of(n) + [None])[0] for n in query["objects"]] if about_objects else []
        value = None if None in names else MEASURE.get(kind, robot)(scene=scene, names=names, query=query, gt=gt, pose=pose)
        if value is not None:
            value = float(value) * (100 if q["gt_unit"] == "cm" else 1)         # (the scene is in metres)
        error = None if value is None else abs(value - q["gt_value"]) / abs(q["gt_value"])
        bound = q["error_bound"]                # "2%", "abs:2" in the question's unit, or "exact"
        limit = 1e-9 if bound == "exact" else float(bound[4:]) / abs(q["gt_value"]) if bound.startswith("abs:") else float(bound.rstrip("%")) / 100
        report["questions"].append(dict(id=q["query_id"], group=GROUPS.get(kind, "robot"), question=describe(q), truth=q["gt_value"], unit=q["gt_unit"],
                                        measured=None if value is None else round(value, 3), error=error, limit=limit, correct=error is not None and error <= limit))
    report["physics"] = physics(scene, gt, pose) if snap.poses and not snap.error else {}
    for group in dict.fromkeys(q["group"] for q in report["questions"]):
        report["groups"][group] = float(np.mean([q["correct"] for q in report["questions"] if q["group"] == group]))
    report["groups"]["physics"] = float(np.mean(list(report["physics"].values()))) if report["physics"] else 0.
    report["score"] = float(np.mean(list(report["groups"].values())))
    if pose is not None:
        report["placement_error_m"] = {n: round(float(np.linalg.norm(pose[0] @ scene.center(b) + pose[1][:2] - gt["objects"][n]["center"])), 4)
                                       for n, b in sorted(pairs.items())}
    report["simulated_seconds_per_second"] = round(snap.speed, 2)
    report["aligned"] = pose is not None
    report["kinds_missing"] = sorted(set(CATEGORIES) - {"flame"} - {category(n) for n in scene.names})
    return report
