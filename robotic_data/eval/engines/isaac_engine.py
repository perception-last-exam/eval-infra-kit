"""Runs an OpenUSD submission (scene.usda / .usd / .usdc) in Isaac Sim (PhysX, on the CPU) and writes its Snapshot.

    OMNI_KIT_ACCEPT_EULA=YES python -m engines.isaac_engine <scene.usda> <snapshot.pkl>
"""
import sys
import time

import numpy as np
import trimesh
from scipy.spatial.transform import Rotation

from .snapshot import ARM_JOINT, COMMAND, OBJECT, RESPONSE_S, RUN_S, SAMPLE_S, Snapshot

STEP_S = 1 / 240


def matrix(prim, cache):
    return np.array(cache.GetLocalToWorldTransform(prim)).T


def prim_mesh(prim):
    """(vertices, faces) of a USD gprim in its own frame, else None."""
    from pxr import UsdGeom
    turn = {"X": [[0, 0, 1], [0, 1, 0], [-1, 0, 0]], "Y": [[1, 0, 0], [0, 0, 1], [0, -1, 0]], "Z": np.eye(3)}
    get = lambda a: prim.GetAttribute(a).Get()
    if prim.IsA(UsdGeom.Mesh):
        points, counts, index = get("points"), get("faceVertexCounts"), get("faceVertexIndices")
        if not points or not counts:
            return None
        faces, at, index = [], 0, np.array(index)
        for n in counts:
            faces += [(index[at], index[at + k], index[at + k + 1]) for k in range(1, n - 1)]
            at += n
        return np.array(points, float), np.array(faces, int).reshape(-1, 3)
    kind = prim.GetTypeName()
    if kind == "Cube":
        shape = trimesh.creation.box([get("size")] * 3)
    elif kind == "Sphere":
        shape = trimesh.creation.icosphere(3, get("radius"))
    elif kind in ("Cylinder", "Capsule", "Cone"):
        make = getattr(trimesh.creation, kind.lower())
        shape = make(height=get("height"), radius=get("radius"))
        if kind == "Cone":              # trimesh puts a cone's base at 0, USD its middle
            shape.vertices[:, 2] -= get("height") / 2
        shape.vertices = shape.vertices @ np.array(turn[get("axis")], float).T
    else:
        return None
    return shape.vertices, shape.faces


def run(path, app):
    import omni.physx
    import omni.usd
    from pxr import Gf, PhysxSchema, Usd, UsdGeom, UsdPhysics
    snap = Snapshot("isaac")
    context = omni.usd.get_context()
    if not context.open_stage(str(path)):
        raise RuntimeError("the stage does not open")
    while context.get_stage_loading_status()[2] > 0:
        app.update()
    stage = context.get_stage()
    if UsdGeom.GetStageUpAxis(stage) != "Z" or abs(UsdGeom.GetStageMetersPerUnit(stage) - 1) > 1e-6:
        raise RuntimeError("the stage must have upAxis = Z and metersPerUnit = 1")
    scenes = [p for p in stage.Traverse() if p.IsA(UsdPhysics.Scene)] or [UsdPhysics.Scene.Define(stage, "/physicsScene").GetPrim()]
    physx = PhysxSchema.PhysxSceneAPI.Apply(scenes[0])
    physx.CreateEnableGPUDynamicsAttr(False)
    physx.CreateBroadphaseTypeAttr("MBP")

    cache = UsdGeom.XformCache(Usd.TimeCode.EarliestTime())
    rigid = lambda p: p.HasAPI(UsdPhysics.RigidBodyAPI) and UsdPhysics.RigidBodyAPI(p).GetRigidBodyEnabledAttr().Get() is not False
    prims = [p for p in Usd.PrimRange(stage.GetPseudoRoot(), Usd.TraverseInstanceProxies()) if p.IsA(UsdGeom.Imageable)]
    owners = {p.GetPath() for p in prims if rigid(p) or OBJECT.match(p.GetName())}

    def owner(prim):                    # the nearest rigid body or named object at or above the prim
        while prim and prim.GetPath() not in owners:
            prim = prim.GetParent()
        return prim if prim and not prim.IsPseudoRoot() else None
    parts, bodies = {}, [stage.GetPrimAtPath(p) for p in owners]
    for p in prims:
        snap.frames[p.GetName()] = matrix(p, cache)[:3, 3]
        if (o := owner(p)) and UsdGeom.Imageable(p).ComputePurpose() != "guide" and (mesh := prim_mesh(p)) is not None:
            M = matrix(p, cache)
            parts.setdefault(o.GetPath(), []).append((mesh[0] @ M[:3, :3].T + M[:3, 3], mesh[1]))
    for b in bodies:
        own = parts.get(b.GetPath(), [])
        starts = np.cumsum([0, *(len(v) for v, _ in own)])
        above = owner(b.GetParent())
        dynamic = any(rigid(q) and not UsdPhysics.RigidBodyAPI(q).GetKinematicEnabledAttr().Get() for q in (b, *iter_up(b)))
        snap.bodies.append(dict(name=b.GetName(), parent=above.GetName() if above else "world", dynamic=dynamic,
                                vertices=np.concatenate([v for v, _ in own]) if own else np.zeros((0, 3)),
                                faces=np.concatenate([f + s for (_, f), s in zip(own, starts)]) if own else np.zeros((0, 3), int)))

    axes, driven = {"X": [1, 0, 0], "Y": [0, 1, 0], "Z": [0, 0, 1]}, {}
    ends = {}                           # joint -> (parent prim or None, child prim, axis in the child's frame, kind)
    for p in stage.Traverse():
        if not p.IsA(UsdPhysics.Joint):
            continue
        joint = UsdPhysics.Joint(p)
        below, above = joint.GetBody1Rel().GetTargets(), joint.GetBody0Rel().GetTargets()
        if not below:
            continue
        child = stage.GetPrimAtPath(below[0])
        M, q = matrix(child, cache), joint.GetLocalRot1Attr().Get() or Gf.Quatf(1)
        local = np.array(Gf.Matrix3d(Gf.Quatd(q))).T
        anchor = (M @ [*(joint.GetLocalPos1Attr().Get() or (0, 0, 0)), 1])[:3]
        kind = "revolute" if p.IsA(UsdPhysics.RevoluteJoint) else "prismatic" if p.IsA(UsdPhysics.PrismaticJoint) else "other"
        axis = local @ axes[p.GetAttribute("physics:axis").Get() or "X"] if kind != "other" else np.array([0., 0, 1])
        turned = M[:3, :3] @ axis
        value = lambda attribute: (lambda v: None if v is None or not np.isfinite(v) or abs(v) >= 1e30 else float(v))(p.GetAttribute(attribute).Get() if p.GetAttribute(attribute) else None)
        lower, upper = value("physics:lowerLimit"), value("physics:upperLimit")
        drive = "drive:angular:physics:maxForce" if kind == "revolute" else "drive:linear:physics:maxForce"
        snap.joints.append(dict(name=p.GetName(), body=child.GetName(), type=kind, axis=turned / np.linalg.norm(turned), anchor=anchor,
                                range=(lower, upper) if lower is not None and upper is not None else None, torque=value(drive)))
        ends[p.GetName()] = (stage.GetPrimAtPath(above[0]) if above else None, child, axis, kind)
        if kind == "revolute" and p.HasAPI(UsdPhysics.DriveAPI, "angular"):
            driven[p.GetName()] = p

    physics, sim = omni.physx.get_physx_interface(), omni.physx.get_physx_simulation_interface()
    moving = [b for b in bodies if rigid(b)]

    def pose(prim):
        if prim is None or not rigid(prim):
            M = matrix(prim, cache) if prim else np.eye(4)
            return M[:3, 3], M[:3, :3] / np.linalg.norm(M[:3, :3], axis=0)
        t = physics.get_rigidbody_transformation(str(prim.GetPath()))
        x, y, z, w = t["rotation"]
        return np.array(t["position"]), np.array(Gf.Matrix3d(Gf.Quatd(w, x, y, z))).T

    def turn(name, rest):
        """Angle of a revolute joint away from `rest`, the child's starting orientation in its parent."""
        parent, child, axis, _ = ends[name]
        R = rest.T @ pose(parent)[1].T @ pose(child)[1]
        return float(np.arctan2(np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]]) @ axis / 2, (np.trace(R) - 1) / 2))

    flanges = {p.GetName(): p for p in prims if p.GetName().endswith("_flange")}

    def flange_places():
        places = {}
        for n, p in flanges.items():
            carrier = next((q for q in (p, *iter_up(p)) if rigid(q)), None)
            at, rest = matrix(p, cache)[:3, 3], matrix(carrier, cache) if carrier else np.eye(4)
            R = rest[:3, :3] / np.linalg.norm(rest[:3, :3], axis=0)
            now, turned = pose(carrier) if carrier else (rest[:3, 3], R)
            places[n] = now + turned @ R.T @ (at - rest[:3, 3])
        return places

    def simulate(seconds, sample=None):
        sim.attach_stage(context.get_stage_id())
        physics.force_load_physics_from_usd()
        rest = {n: pose(ends[n][0])[1].T @ pose(ends[n][1])[1] for n in ends if ends[n][3] == "revolute"}
        for step in range(round(seconds / STEP_S) + 1):
            if sample and step % round(SAMPLE_S / STEP_S) == 0:
                sample(step * STEP_S, rest)
            sim.simulate(STEP_S, step * STEP_S)
            sim.fetch_results()
        moved, places = {n: turn(n, r) for n, r in rest.items()}, flange_places()
        sim.detach_stage()
        return moved, places

    times, poses, angles = [], {b.GetName(): [] for b in moving}, {n: [] for n in ends if ends[n][3] == "revolute"}

    def sample(t, rest):
        times.append(t)
        for b in moving:
            p, R = pose(b)
            poses[b.GetName()].append([*p, *quaternion(R)])
        for n, r in rest.items():
            angles[n].append(turn(n, r))
    started = time.time()
    simulate(RUN_S, sample)
    snap.speed = RUN_S / (time.time() - started)
    snap.times, snap.angles = np.array(times), {n: np.array(a) for n, a in angles.items()}
    snap.poses = {n: np.array(p) for n, p in poses.items()}
    for b in bodies:                    # the others move with the rigid body above them, or stay where they are
        if b.GetName() not in snap.poses:
            M = matrix(b, cache)
            R = M[:3, :3] / np.linalg.norm(M[:3, :3], axis=0)
            carrier = next((q for q in iter_up(b) if q.GetName() in poses), None)
            if carrier is None:
                snap.poses[b.GetName()] = np.tile([*M[:3, 3], *quaternion(R)], (len(times), 1))
                continue
            C = matrix(carrier, cache)
            Rc = C[:3, :3] / np.linalg.norm(C[:3, :3], axis=0)
            at, turned = Rc.T @ (M[:3, 3] - C[:3, 3]), Rc.T @ R
            now = [(p[:3], Rotation.from_quat([*p[4:], p[3]]).as_matrix()) for p in snap.poses[carrier.GetName()]]
            snap.poses[b.GetName()] = np.array([[*(x + Q @ at), *quaternion(Q @ turned)] for x, Q in now])
    if not all(np.isfinite(p).all() for p in snap.poses.values()):
        snap.error = "the simulation became unstable"
    drift, rest_places = simulate(RESPONSE_S)
    for n, p in driven.items():
        if not ARM_JOINT.match(n):
            continue
        target, upper = UsdPhysics.DriveAPI(p, "angular").GetTargetPositionAttr(), p.GetAttribute("physics:upperLimit").Get()
        before = target.Get() or 0.
        sign = -1 if upper is not None and np.isfinite(upper) and before + np.degrees(COMMAND) > upper else 1
        target.Set(before + sign * float(np.degrees(COMMAND)))
        moved, places = simulate(RESPONSE_S)
        snap.response[n] = sign * (moved[n] - drift[n]) / COMMAND
        if (flange := ARM_JOINT.match(n)[1] + "_flange") in places:
            snap.carried[n] = places[flange] - rest_places[flange]
        target.Set(before)
    return snap


def iter_up(prim):
    while (prim := prim.GetParent()) and not prim.IsPseudoRoot():
        yield prim


def quaternion(R):
    from scipy.spatial.transform import Rotation
    x, y, z, w = Rotation.from_matrix(R).as_quat()
    return w, x, y, z


def main(path, out):
    import os
    from pathlib import Path

    from isaacsim import SimulationApp
    path, out = Path(path).resolve(), Path(out).resolve()
    app = SimulationApp({"headless": True, "fast_shutdown": True})
    try:
        snap = run(path, app)
    except Exception as e:              # a submission that does not load is a result, not a crash
        import traceback
        traceback.print_exc()
        snap = Snapshot("isaac", error=f"{type(e).__name__}: {e}")
    snap.save(out)
    sys.stdout.flush()
    os._exit(0)                         # Kit's own shutdown can hang


if __name__ == "__main__":
    main(*sys.argv[1:])
