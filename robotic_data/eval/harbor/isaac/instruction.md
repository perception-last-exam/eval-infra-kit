Rebuild the scene in the video `/work/input.mp4` as a physics simulation scene for NVIDIA Isaac Sim. You have 30 minutes in total; a scene that is not in `/work/output/` by then does not count, so save a complete rough version early and improve it.

## What to rebuild
Two tables and what is on them. The table with the white cloth: the table itself, the robot arms with their grippers, the moving toy train with its track, and all the objects on and beside the cloth. The side desk that the video turns to at the end: the desk itself and everything on its top. Leave out the room, the chairs, the monitors, the boxes behind and under the tables, and any people.

After you finish, hidden questions are answered by measuring your scene and by running it: sizes of objects, distances between them, how many there are, the arms' joints with their ranges of motion and motor torques, the train's motion, and whether the scene behaves physically. Metric accuracy comes first. Nothing in the video states a length, so work out the scale carefully.

## Output: `/work/output/scene.usda`
Metres, kilograms, seconds, +Z up, gravity 9.81 along -Z. The start state is frame 0 of the video. Keep every file the scene needs inside `/work/output/`, with relative paths. Also write `/work/output/NOTES.md`: how you got the scale, and what you are least sure of.

**Names.** Every object is one prim named `<kind>_<number>`, numbered from 1. Kinds:
on the table with the cloth: `corn_can`, `small_can`, `candle` (the glass jar with its wax), `flame` (the orange piece in a candle), `water_bottle` (with its cap), `plate`, `spinner_board` (the white board with the radial pattern), `black_pad`, `yellow_tray`, `cube_yellow`, `cube_black`, `track`, `locomotive`, `wagon`, `grill_pan` (with its red handle cover), `sushi`, `robot_arm`, `table` (the table itself, with its top);
on the side desk: `side_desk` (the desk itself, with its top), `keyboard`, `black_case` (the flat black case in front of the keyboard), and `desk_item` for every other object on the desk, even one that looks like a kind of the other table.
This list does not say how many there are of a kind. A part of an object gets any other name. Name other things on the table with the cloth (clamps, tools) as you like.

**Geometry.** Real geometry at true size: primitives or meshes. An object's geometry is what hangs below it, except other named objects. No helper geometry larger than the object.

**Physics.**
- Objects that a person could pick up are free rigid bodies with a plausible mass, and stay at rest where you put them. Tables, track and arm bases are fixed.
- Each `robot_arm_<k>` is a chain of joints named `robot_arm_<k>_joint_1`, `robot_arm_<k>_joint_2`, ... in order from the base to the wrist, each a hinge with a position drive that holds the pose of the video. Give each joint the range of motion and the motor torque limit of the real arm. Gripper joints get other names, such as `robot_arm_<k>_finger_1`. An Xform named `robot_arm_<k>_flange` marks the centre of the mounting face at the end of the last link, where the gripper is attached.
- The train drives as in the video from the moment the simulation starts, in the same direction and at the same speed, and keeps going round. How you drive it is up to you.

**Format.** One OpenUSD stage for Isaac Sim 6.2 (PhysX), `upAxis = "Z"`, `metersPerUnit = 1`, using the UsdPhysics schemas: `RigidBodyAPI`, `CollisionAPI`, `MassAPI`, joints with `DriveAPI`. Rigid bodies must not be nested in each other: make an arm's links siblings below the `robot_arm_<k>` prim, which carries the `ArticulationRootAPI`. Drive each arm joint with an angular position drive whose target is the start pose. `usd-core` is installed; Isaac Sim is not, so check the physics set-up with care.

`python /opt/check_scene.py` checks the format of your output. It does not judge accuracy.
