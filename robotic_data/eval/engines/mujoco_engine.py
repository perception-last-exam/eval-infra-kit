"""Runs an MJCF submission (scene.xml) in MuJoCo and writes its Snapshot.

    python -m engines.mujoco_engine <scene.xml> <snapshot.pkl>
"""
import sys
import time

import mujoco
import numpy as np
import trimesh

from .snapshot import ARM_JOINT, COMMAND, RESPONSE_S, RUN_S, SAMPLE_S, Snapshot

GEOM, JOINT = mujoco.mjtGeom, mujoco.mjtJoint


def geom_mesh(model, g):
    """(vertices, faces) of a geom in its own frame; None for planes and height fields."""
    kind, size = model.geom_type[g], model.geom_size[g]
    if kind == GEOM.mjGEOM_MESH:
        m = model.geom_dataid[g]
        return (model.mesh_vert[model.mesh_vertadr[m]:][:model.mesh_vertnum[m]], model.mesh_face[model.mesh_faceadr[m]:][:model.mesh_facenum[m]])
    if kind == GEOM.mjGEOM_BOX:
        shape = trimesh.creation.box(2 * size)
    elif kind == GEOM.mjGEOM_CYLINDER:
        shape = trimesh.creation.cylinder(size[0], 2 * size[1])
    elif kind == GEOM.mjGEOM_CAPSULE:
        shape = trimesh.creation.capsule(2 * size[1], size[0])
    elif kind in (GEOM.mjGEOM_SPHERE, GEOM.mjGEOM_ELLIPSOID):
        shape = trimesh.creation.icosphere(3).apply_scale(size if kind == GEOM.mjGEOM_ELLIPSOID else size[0])
    else:
        return None
    return shape.vertices, shape.faces


def run(path):
    snap = Snapshot("mujoco")
    model = mujoco.MjModel.from_xml_path(str(path))
    data = mujoco.MjData(model)

    def reset():
        mujoco.mj_resetDataKeyframe(model, data, 0) if model.nkey else mujoco.mj_resetData(model, data)
        mujoco.mj_forward(model, data)
    reset()
    name = lambda kind, i: mujoco.mj_id2name(model, kind, i) or f"unnamed_{i}"
    body_names = [name(mujoco.mjtObj.mjOBJ_BODY, b) for b in range(model.nbody)]
    for b in range(1, model.nbody):
        vertices, faces, count = [], [], 0
        for g in range(model.body_geomadr[b], model.body_geomadr[b] + model.body_geomnum[b]):
            if (mesh := geom_mesh(model, g)) is not None:
                vertices.append(mesh[0] @ data.geom_xmat[g].reshape(3, 3).T + data.geom_xpos[g])
                faces.append(mesh[1] + count)
                count += len(mesh[0])
        snap.bodies.append(dict(name=body_names[b], parent=body_names[model.body_parentid[b]], dynamic=bool(model.body_weldid[b]),
                                vertices=np.concatenate(vertices) if count else np.zeros((0, 3)),
                                faces=np.concatenate(faces) if count else np.zeros((0, 3), int)))
    joints = [name(mujoco.mjtObj.mjOBJ_JOINT, j) for j in range(model.njnt)]
    kinds = {int(JOINT.mjJNT_HINGE): "revolute", int(JOINT.mjJNT_SLIDE): "prismatic"}
    def bounds(j):
        turn = np.degrees if int(model.jnt_type[j]) == int(JOINT.mjJNT_HINGE) else float
        limits = tuple(float(turn(v)) for v in model.jnt_range[j]) if model.jnt_limited[j] else None
        motors = [abs(model.actuator_forcerange[u]).max() * abs(model.actuator_gear[u, 0]) for u in range(model.nu)
                  if model.actuator_trntype[u] == mujoco.mjtTrn.mjTRN_JOINT and model.actuator_trnid[u, 0] == j and model.actuator_forcelimited[u]]
        if model.jnt_actfrclimited[j]:
            motors.append(abs(model.jnt_actfrcrange[j]).max())
        return dict(range=limits, torque=float(min(motors)) if motors else None)
    snap.joints = [dict(name=n, body=body_names[model.jnt_bodyid[j]], type=kinds.get(int(model.jnt_type[j]), "other"),
                        axis=data.xaxis[j].copy(), anchor=data.xanchor[j].copy(), **bounds(j)) for j, n in enumerate(joints)]
    snap.frames = {name(mujoco.mjtObj.mjOBJ_SITE, s): data.site_xpos[s].copy() for s in range(model.nsite)} | \
                  {n: data.xpos[b].copy() for b, n in enumerate(body_names)}
    hinged = [(n, model.jnt_qposadr[j]) for j, n in enumerate(joints) if int(model.jnt_type[j]) in kinds]

    started, every = time.time(), max(1, round(SAMPLE_S / model.opt.timestep))
    times, poses, angles = [], [], []
    for step in range(round(RUN_S / model.opt.timestep) + 1):
        if step % every == 0:
            times.append(data.time)
            poses.append(np.c_[data.xpos, data.xquat])
            angles.append([data.qpos[a] for _, a in hinged])
        mujoco.mj_step(model, data)
    if data.warning[mujoco.mjtWarning.mjWARN_BADQACC].number or data.warning[mujoco.mjtWarning.mjWARN_BADQPOS].number:
        snap.error = "the simulation became unstable"
    snap.speed = RUN_S / (time.time() - started)
    snap.times, poses, angles = np.array(times) - times[0], np.array(poses), np.array(angles)
    snap.poses = {n: poses[:, b] for b, n in enumerate(body_names)}
    snap.angles = {n: angles[:, k] for k, (n, _) in enumerate(hinged)}

    for u in range(model.nu):           # one joint at a time, from the start state
        j = model.actuator_trnid[u, 0]
        if model.actuator_trntype[u] != mujoco.mjtTrn.mjTRN_JOINT or not ARM_JOINT.match(joints[j]):
            continue
        reset()
        start, sign = data.qpos[model.jnt_qposadr[j]], 1
        flange = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, ARM_JOINT.match(joints[j])[1] + "_flange")
        before = data.site_xpos[flange].copy()
        if model.jnt_limited[j] and start + COMMAND > model.jnt_range[j, 1]:
            sign = -1
        data.ctrl[u] += sign * COMMAND
        for _ in range(round(RESPONSE_S / model.opt.timestep)):
            mujoco.mj_step(model, data)
        snap.response[joints[j]] = float(sign * (data.qpos[model.jnt_qposadr[j]] - start) / COMMAND)
        if flange >= 0:
            mujoco.mj_kinematics(model, data)
            snap.carried[joints[j]] = data.site_xpos[flange] - before
    return snap


def main(path, out):
    try:
        snap = run(path)
    except Exception as e:              # a submission that does not load is a result, not a crash
        snap = Snapshot("mujoco", error=f"{type(e).__name__}: {e}")
    snap.save(out)


if __name__ == "__main__":
    main(*sys.argv[1:])
