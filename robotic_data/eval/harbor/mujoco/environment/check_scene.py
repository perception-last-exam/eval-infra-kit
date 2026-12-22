"""Checks the format of /work/output: the scene loads, runs, and uses the agreed names. Says nothing about accuracy.

    python check_scene.py [output folder]            exit code 0 if there are no errors
"""
import re
import sys
from pathlib import Path

KINDS = ("corn_can small_can candle flame water_bottle plate spinner_board black_pad yellow_tray cube_yellow cube_black track locomotive wagon "
         "grill_pan sushi robot_arm table side_desk keyboard black_case desk_item").split()


def mujoco_scene(path):
    """(object names, joint names, frame names, errors)"""
    import mujoco
    import numpy as np
    model = mujoco.MjModel.from_xml_path(str(path))
    data, errors = mujoco.MjData(model), []
    if model.nkey:
        mujoco.mj_resetDataKeyframe(model, data, 0)
    else:
        errors.append("no keyframe with the start state")
    for _ in range(round(2 / model.opt.timestep)):
        mujoco.mj_step(model, data)
    if not np.isfinite(data.qpos).all() or any(data.warning[w].number for w in (mujoco.mjtWarning.mjWARN_BADQPOS, mujoco.mjtWarning.mjWARN_BADQACC)):
        errors.append("the simulation becomes unstable within 2 s")
    names = lambda kind, count: [mujoco.mj_id2name(model, kind, i) or "" for i in range(count)]
    obj = mujoco.mjtObj
    driven = {names(obj.mjOBJ_JOINT, model.njnt)[j] for j in model.actuator_trnid[:, 0] if j >= 0}
    return names(obj.mjOBJ_BODY, model.nbody), names(obj.mjOBJ_JOINT, model.njnt), names(obj.mjOBJ_SITE, model.nsite) + names(obj.mjOBJ_BODY, model.nbody), driven, errors


def usd_scene(path):
    from pxr import Usd, UsdGeom, UsdPhysics
    stage, errors = Usd.Stage.Open(str(path)), []
    if UsdGeom.GetStageUpAxis(stage) != "Z" or abs(UsdGeom.GetStageMetersPerUnit(stage) - 1) > 1e-6:
        errors.append("upAxis must be Z and metersPerUnit 1")
    prims = list(stage.Traverse())
    for p in prims:
        q = p.GetParent()
        while q and p.HasAPI(UsdPhysics.RigidBodyAPI):
            if q.HasAPI(UsdPhysics.RigidBodyAPI):
                errors.append(f"rigid body {p.GetPath()} is nested in rigid body {q.GetPath()}")
                break
            q = q.GetParent()
    names = [p.GetName() for p in prims]
    joints = [p for p in prims if p.IsA(UsdPhysics.Joint)]
    return names, [p.GetName() for p in joints], names, {p.GetName() for p in joints if p.HasAPI(UsdPhysics.DriveAPI, "angular")}, errors


def check(folder):
    scenes = [(folder / n, usd_scene if "usd" in n else mujoco_scene) for n in ("scene.xml", "scene.usda", "scene.usd", "scene.usdc") if (folder / n).is_file()]
    if not scenes:
        return ["there is no scene file"]
    path, load = scenes[0]
    try:
        bodies, joints, frames, driven, errors = load(path)
    except Exception as e:
        return [f"the scene does not load: {type(e).__name__}: {e}"]
    objects = [b for b in bodies if re.fullmatch(rf"({'|'.join(KINDS)})_\d+", b)]
    errors += [f"the name {n} is used {objects.count(n)} times" for n in sorted(set(objects)) if objects.count(n) > 1]
    for kind in KINDS:
        if kind != "flame" and not any(re.fullmatch(rf"{kind}_\d+", o) for o in objects):
            errors.append(f"nothing is named {kind}_<number>")
    for arm in [o for o in objects if o.startswith("robot_arm")]:
        chain = [j for j in joints if re.fullmatch(rf"{arm}_joint_\d+", j)]
        if not chain:
            errors.append(f"{arm} has no joints named {arm}_joint_<number>")
        errors += [f"{j} has no drive" for j in chain if j not in driven]
        if f"{arm}_flange" not in frames:
            errors.append(f"{arm}_flange is missing")
    return errors


if __name__ == "__main__":
    problems = check(Path(sys.argv[1] if len(sys.argv) > 1 else "/work/output"))
    print("\n".join(f"ERROR {p}" for p in problems) or "format ok")
    sys.exit(bool(problems))
