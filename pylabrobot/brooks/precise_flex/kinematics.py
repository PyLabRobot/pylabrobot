"""
PF400 kinematics: FK and IK for a 4-DOF SCARA + prismatic Z + optional rail.

Joint dict keys match the firmware and `PreciseFlexAxis` enum:
  1: J1 (Z lift) [mm]
  2: J2 (shoulder) [deg]
  3: J3 (elbow) [deg]
  4: J4 (wrist) [deg]
  6: rail position [mm] (optional; 0 if missing)

Task pose p = (x, y, z, yaw) with yaw in degrees. The gripper stays level
(all revolute axes parallel to world +Z), so IK is closed-form:
Z is decoupled, planar 2R for (x, y), wrist yaw for orientation.

Sign conventions follow right-hand rule about +Z (CCW positive looking down).
"""

import warnings
from dataclasses import dataclass
from enum import IntEnum
from math import atan2, cos, degrees, hypot, pi, radians, sin
from typing import Dict, Literal, Optional, Sequence, Tuple

from pylabrobot.resources import Coordinate, Rotation

# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


class PreciseFlexAxis(IntEnum):
  """The arm's axes, numbered as the firmware numbers them."""

  BASE = 1
  SHOULDER = 2
  ELBOW = 3
  WRIST = 4
  GRIPPER = 5
  RAIL = 6


JointState = Dict[PreciseFlexAxis, float]
"""Where every axis is, in its own units: the base, gripper and rail in mm, the shoulder, elbow and
wrist in degrees."""


@dataclass
class CartesianPose:
  """Location and rotation of the gripper."""

  location: Coordinate
  rotation: Rotation


ElbowOrientation = Literal["right", "left"]
Wrist = Literal["cw", "ccw"]


@dataclass
class PreciseFlexCartesianPose(CartesianPose):
  rail_position: Optional[float] = None
  orientation: Optional[ElbowOrientation] = None
  wrist: Optional[Wrist] = None


@dataclass(frozen=True)
class PreciseFlexPose:
  """Where every joint of the arm is, and where its gripper is, in the arm's base frame.

  One answer for the whole arm rather than for its end: whether the arm clears something depends
  on its elbow and wrist as much as on the gripper.
  """

  shoulder_joint_location: Coordinate
  """The shoulder axis: on the rail, at the Z drive's height."""
  elbow_joint_location: Coordinate
  """Link 1's far end, the joint link 2 turns about."""
  wrist_joint_location: Coordinate
  """Link 2's far end, the joint the gripper turns about."""
  gripper_pose: PreciseFlexCartesianPose
  """Where the gripper is and which way it faces, as ``fk`` returns it."""
  joints: JointState
  """What each drive reported, as ``request_joint_state`` returns it."""


@dataclass(frozen=True)
class WorkEnvelope:
  """Reachable tool-tip envelope: an annulus about the shoulder, over a Z range (mm)."""

  inner: float
  outer: float
  zmin: float
  zmax: float


# ---------------------------------------------------------------------------
# Kinematic parameters
# ---------------------------------------------------------------------------


# Known PF400 link-length configs (l1 = shoulder->elbow, l2 = elbow->wrist), in mm, per the 615287
# System Dimensions - the single source of truth for the standard vs extended arm.
ARM_LINKS_STANDARD = (225.0, 210.0)
ARM_LINKS_EXTENDED = (302.0, 289.0)
_LINK_MATCH_TOLERANCE = 5.0  # mm; per-link calibration spread allowed when matching a read


@dataclass
class PF400Params:
  """Calibrated link lengths; sub-mm FK residual on a held-out probe set."""

  l1: float = ARM_LINKS_EXTENDED[0]  # shoulder -> elbow [mm]
  l2: float = ARM_LINKS_EXTENDED[1]  # elbow -> wrist [mm]
  gripper_length: float = 162.0  # wrist -> TCP [mm]
  gripper_z_offset: float = 0.0
  eps: float = 1e-6


def _classify_pf400_reach(links: Tuple[float, float]) -> Literal["standard", "extended", "unknown"]:
  """Classify (l1, l2) link lengths as the standard or extended PF400 arm, or "unknown".

  "unknown" means the lengths match neither known config - a sign the arm's device-stored link
  lengths may have been changed.

  Args:
    links: (l1, l2) link lengths in mm (inner shoulder -> elbow, outer elbow -> wrist).
  Returns:
    "standard", "extended", or "unknown".
  """
  l1, l2 = links
  tol = _LINK_MATCH_TOLERANCE
  if abs(l1 - ARM_LINKS_STANDARD[0]) <= tol and abs(l2 - ARM_LINKS_STANDARD[1]) <= tol:
    return "standard"
  if abs(l1 - ARM_LINKS_EXTENDED[0]) <= tol and abs(l2 - ARM_LINKS_EXTENDED[1]) <= tol:
    return "extended"
  return "unknown"


# ---------------------------------------------------------------------------
# Forward / inverse kinematics
# ---------------------------------------------------------------------------

# -- forward kinematics ----------------------------------------------------


def compute_elbow_and_wrist(
  p: PF400Params, shoulder: float, elbow: float
) -> Tuple[Tuple[float, float], Tuple[float, float]]:
  """Where the elbow joint and the wrist joint stand, from the shoulder axis, seen from above.

  Args:
    p: kinematic parameters.
    shoulder: the shoulder's angle, in radians.
    elbow: the elbow's angle from link 1, in radians.

  Returns:
    The elbow joint (x, y) and the wrist joint (x, y), in mm.
  """
  elbow_x, elbow_y = p.l1 * cos(shoulder), p.l1 * sin(shoulder)
  return (
    (elbow_x, elbow_y),
    (elbow_x + p.l2 * cos(shoulder + elbow), elbow_y + p.l2 * sin(shoulder + elbow)),
  )


def fk(joints: JointState, p: PF400Params) -> PreciseFlexCartesianPose:
  """Forward kinematics.

  Args:
    joints: {1: J1 mm, 2: J2 deg, 3: J3 deg, 4: J4 deg, 6: rail position mm (optional)}.
    p: kinematic parameters.
  Returns:
    PreciseFlexCartesianPose with location, rotation.yaw, rail_position, and
    orientation/wrist derived from the joint configuration (J3 sign and
    wrapped J4 sign, respectively).
  """
  j1 = joints[PreciseFlexAxis.BASE]
  j2 = radians(joints[PreciseFlexAxis.SHOULDER])
  j3 = radians(joints[PreciseFlexAxis.ELBOW])
  j4 = radians(joints[PreciseFlexAxis.WRIST])
  rail_position = joints.get(PreciseFlexAxis.RAIL, 0.0)
  yaw = j2 + j3 + j4
  _, (wrist_x, wrist_y) = compute_elbow_and_wrist(p, j2, j3)
  x = rail_position + wrist_x + p.gripper_length * cos(yaw)
  y = wrist_y + p.gripper_length * sin(yaw)
  z = j1 + p.gripper_z_offset
  j3_wrapped = (joints[PreciseFlexAxis.ELBOW] + 180) % 360 - 180
  orientation: ElbowOrientation = "right" if j3_wrapped >= 0 else "left"
  wrist: Wrist = "ccw" if joints[PreciseFlexAxis.WRIST] >= 0 else "cw"
  return PreciseFlexCartesianPose(
    location=Coordinate(x, y, z),
    rotation=Rotation(-180, 90, z=degrees(yaw)),
    orientation=orientation,
    wrist=wrist,
    rail_position=rail_position,
  )


def compute_outline_clearance(
  outline: Sequence[Tuple[float, float]], other: Sequence[Tuple[float, float]]
) -> float:
  """How far apart two convex outlines stand, in mm. Negative when they overlap, by how deep.

  The widest gap any edge of either leaves to the other. Never more than the true distance.

  Args:
    outline: the points (x, y) round one part, counter-clockwise.
    other: the points round the other, in the same frame and the same sense.
  """
  clearance = float("-inf")
  for edges, points in ((outline, other), (other, outline)):
    for (x_1, y_1), (x_2, y_2) in zip(edges, list(edges[1:]) + list(edges[:1])):
      length = hypot(x_2 - x_1, y_2 - y_1)
      if length == 0.0:
        continue
      # Outwards from this edge: how far the nearest point of the other part stands off it.
      out_x, out_y = (y_2 - y_1) / length, (x_1 - x_2) / length
      clearance = max(clearance, min((x - x_1) * out_x + (y - y_1) * out_y for x, y in points))
  return clearance


# -- inverse kinematics ----------------------------------------------------


class IKError(ValueError):
  """Target pose is unreachable."""


# mm. A Coordinate is rounded to 1e-4 mm, so a pose `fk` gives for a fully straightened or fully
# folded arm can stand that far outside the reachable annulus.
_REACH_TOLERANCE = 1e-3


def _wrap(a: float) -> float:
  """Wrap angle to (-pi, pi]."""
  return (a + pi) % (2 * pi) - pi


def ik(pose: PreciseFlexCartesianPose, p: PF400Params) -> JointState:
  """Inverse kinematics.

  Args:
    pose: PreciseFlexCartesianPose. Requires location.{x,y,z}, rotation.yaw,
      orientation ("right"/"left" — elbow branch), wrist ("cw"/"ccw" —
      absolute J4 sign), and rail_position (mm, arm's X origin).
    p: kinematic parameters.
  Returns:
    joints dict {1: J1 mm, 2: J2 deg, 3: J3 deg, 4: J4 deg, 6: rail position mm}.
    J4 is in (-360°, 0°] for wrist="cw" and [0°, 360°) for wrist="ccw"
    (J4=0 qualifies for both).
  Raises:
    IKError if the target is unreachable or the wrist coincides with the
    shoulder axis (singularity where the shoulder angle is undefined).
  """
  if pose.orientation not in ("right", "left"):
    raise ValueError(f"pose.orientation must be 'right' or 'left', got {pose.orientation!r}")
  if pose.wrist not in ("cw", "ccw"):
    raise ValueError(f"pose.wrist must be 'cw' or 'ccw', got {pose.wrist!r}")
  if pose.rail_position is None:
    raise ValueError("pose.rail_position must be set")
  yaw = radians(pose.rotation.yaw)

  # Shoulder is at (pose.rail_position, 0) in world; work in shoulder-centered coords.
  x_w = pose.location.x - pose.rail_position - p.gripper_length * cos(yaw)
  y_w = pose.location.y - p.gripper_length * sin(yaw)

  r = hypot(x_w, y_w)
  r_max = p.l1 + p.l2
  r_min = abs(p.l1 - p.l2)
  if r > r_max + _REACH_TOLERANCE or r < r_min - _REACH_TOLERANCE:
    raise IKError(f"wrist target r={r:.3f} mm outside annulus [{r_min:.3f}, {r_max:.3f}]")
  if r < p.eps:
    raise IKError("wrist target coincides with shoulder axis (singular)")

  c_elbow = (r * r - p.l1 * p.l1 - p.l2 * p.l2) / (2.0 * p.l1 * p.l2)
  c_elbow = max(-1.0, min(1.0, c_elbow))
  s_elbow = (1 if pose.orientation == "right" else -1) * (1.0 - c_elbow * c_elbow) ** 0.5
  elbow_delta = atan2(s_elbow, c_elbow)
  alpha = atan2(y_w, x_w) - atan2(p.l2 * s_elbow, p.l1 + p.l2 * c_elbow)

  j2 = _wrap(alpha)
  j3 = _wrap(elbow_delta)
  j4 = _wrap(yaw - alpha - elbow_delta)
  # Tolerance on the sign check so J4 values within FP dust of 0 aren't
  # pushed to ±2π; J4 ≈ 0 satisfies both conventions.
  if pose.wrist == "cw" and j4 > p.eps:
    j4 -= 2 * pi
  elif pose.wrist == "ccw" and j4 < -p.eps:
    j4 += 2 * pi

  return {
    PreciseFlexAxis.BASE: pose.location.z - p.gripper_z_offset,
    PreciseFlexAxis.SHOULDER: degrees(j2),
    PreciseFlexAxis.ELBOW: degrees(j3),
    PreciseFlexAxis.WRIST: degrees(j4),
    PreciseFlexAxis.RAIL: pose.rail_position,
  }


def __getattr__(name: str) -> object:
  """``JointPose`` and ``Axis``, deprecated: they are ``JointState`` and ``PreciseFlexAxis``."""
  if name == "JointPose":
    warnings.warn("`JointPose` is deprecated, use `JointState`.", DeprecationWarning, stacklevel=2)
    return JointState
  if name == "Axis":
    warnings.warn("`Axis` is deprecated, use `PreciseFlexAxis`.", DeprecationWarning, stacklevel=2)
    return PreciseFlexAxis
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
