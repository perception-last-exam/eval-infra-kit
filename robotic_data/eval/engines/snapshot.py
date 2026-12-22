"""What the metrics see of a submission, whichever simulator ran it. Each engine module writes one of these.

bodies   [{name, parent, dynamic, vertices (n, 3), faces (m, 3)}]      geometry in world coordinates at the start
joints   [{name, body, type ("revolute", "prismatic", "other"), axis, anchor}]     world coordinates at the start
         and range (lower, upper) in degrees or metres, torque: the largest force or torque its motor may apply; None if unbounded
frames   {name: position}                                              named points such as robot_arm_1_flange
times    (t,)  and  poses {body: (t, 7)}  position and wxyz quaternion, over RUN_S seconds from the start state
angles   {joint: (t,)}      joint positions over that time, in radians or metres
response {joint: share}     of an extra COMMAND on its target that each driven joint carried out within RESPONSE_S
carried  {joint: (3,)}      how far the arm's flange moved during that command, in metres
"""
import pickle
import re
from dataclasses import dataclass, field

RUN_S, SAMPLE_S = 8., .05
COMMAND, RESPONSE_S = .15, 1.5          # radians, seconds
CATEGORIES = ("corn_can", "small_can", "candle", "flame", "water_bottle", "plate", "spinner_board", "black_pad", "yellow_tray", "cube_yellow",
              "cube_black", "track", "locomotive", "wagon", "grill_pan", "sushi", "robot_arm", "table", "side_desk", "keyboard", "black_case",
              "desk_item")
OBJECT = re.compile(rf"^({'|'.join(CATEGORIES)})_(\d+)$")
ARM_JOINT = re.compile(r"^(robot_arm_\d+)_joint_(\d+)$")


@dataclass
class Snapshot:
    engine: str
    bodies: list = field(default_factory=list)
    joints: list = field(default_factory=list)
    frames: dict = field(default_factory=dict)
    times: object = None
    poses: dict = field(default_factory=dict)
    angles: dict = field(default_factory=dict)
    response: dict = field(default_factory=dict)
    carried: dict = field(default_factory=dict)
    error: str = ""                     # why the scene did not load or run
    speed: float = 0.                   # simulated seconds per second of wall time

    def save(self, path):
        with open(path, "wb") as f:
            pickle.dump(self.__dict__, f)

    @classmethod
    def load(cls, path):
        with open(path, "rb") as f:
            return cls(**pickle.load(f))
