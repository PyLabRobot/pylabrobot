"""EVO arm X layout built from measured pairwise separations.

A separation is the closest acceptable X distance between neighbouring arms, clearance already
included; with each arm's permitted X range it describes the layout. Separations are *pairwise*,
not individual arm widths. The planner in
``x_clearance`` works with per-arm extents, so each separation ``s`` is split
into integer extents ``right(left arm) + left(right arm) = s - margin``; the
planner then enforces exactly ``gap >= s`` between neighbours. Non-adjacent
arms cannot meet without first meeting the arm between them (fixed rail order),
so adjacent separations are sufficient.

All values are firmware X coordinates in 1/10 mm, in the same frame for all arms.

The defaults (``EVO_ARMS``, ``EVO_SEPARATIONS``) were measured on one Freedom EVO 200 with a LiHa,
an MCA96 and a RoMa. Arm widths depend on the installed arm types and options: measure them on
other instruments and pass ``specs`` and ``separations`` to ``evo_planner``.
"""

import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

from .x_clearance import Arm, Planner

# Integer margin so every planned target is an integer firmware coordinate.
MARGIN = 1


@dataclass(frozen=True)
class ArmSpec:
  name: str
  module: str
  kind: str
  minimum: int
  maximum: int


# Left-to-right rail order with the permitted X ranges, measured on one EVO 200.
EVO_ARMS: Tuple[ArmSpec, ...] = (
  ArmSpec("liha", "C5", "LiHa", -140, 13540),
  ArmSpec("mca", "W1", "MCA", 1180, 14860),
  ArmSpec("roma", "C1", "RoMa", 3620, 17280),
)

# Z travel heights for X moves. RoMa travels at its existing PLR park height
# (``EVOBackend._park_roma`` uses Z=2464; its Z range is 2540). LiHa and MCA
# travel fully raised (their Z range), so they are not listed.
EVO_Z_TRAVEL = {"roma": 2464}

# Minimum X distance between neighbours (clearance included), measured on one EVO 200.
# MCA-RoMa: 2440 at the minimum end and 2420 at the maximum end; the larger value is used
# everywhere. LiHa-MCA: the arms touch at a separation of about 1870 (LiHa at Y -348, MCA at
# Y 1000); 2200 adds about 33 mm clearance.
EVO_SEPARATIONS: Tuple[int, ...] = (2200, 2440)


def installed_layout(
  names: Sequence[str],
  specs: Sequence[ArmSpec] = EVO_ARMS,
  separations: Sequence[int] = EVO_SEPARATIONS,
) -> Tuple[Tuple[ArmSpec, ...], Tuple[int, ...]]:
  """The arms of ``specs`` named in ``names``, in rail order, with their separations.

  Arms next to each other in ``specs`` keep their separation. Two installed arms that are not
  neighbours in ``specs`` (e.g. LiHa and RoMa without the MCA between them) have no measured
  separation and are refused: pass a planner for that layout instead.
  """
  known = [spec.name for spec in specs]
  unknown = set(names) - set(known)
  if unknown:
    raise ValueError(f"unknown arms {sorted(unknown)}; known: {known}")
  indices = [i for i, spec in enumerate(specs) if spec.name in names]
  kept: List[int] = []
  for left, right in zip(indices, indices[1:]):
    if right != left + 1:
      raise ValueError(
        f"no measured X separation between {specs[left].name} and {specs[right].name}; "
        "pass a planner for this layout"
      )
    kept.append(separations[left])
  return tuple(specs[i] for i in indices), tuple(kept)


def arms_from_separations(
  specs: Sequence[ArmSpec], separations: Sequence[int], margin: int = MARGIN
) -> Tuple[Arm, ...]:
  """Convert pairwise separations into planner extents (all integers)."""
  if len(separations) != len(specs) - 1:
    raise ValueError("need exactly one separation per neighbouring pair")
  if type(margin) is not int or margin <= 0:
    raise ValueError("margin must be a positive integer")
  left = [0] * len(specs)
  right = [0] * len(specs)
  for i, s in enumerate(separations):
    if type(s) is not int or s <= margin:
      raise ValueError("separations must be integers larger than the margin")
    budget = s - margin
    right[i] = budget // 2
    left[i + 1] = budget - budget // 2
  if len(specs) == 1:
    right[0] = margin  # a lone arm has no neighbour; the planner needs a nonzero width
  return tuple(
    Arm(spec.name, spec.module, spec.kind, left[i], right[i], spec.minimum, spec.maximum)
    for i, spec in enumerate(specs)
  )


def evo_planner(
  max_age: float = 5.0,
  clock: Optional[Callable[[], float]] = None,
  specs: Sequence[ArmSpec] = EVO_ARMS,
  separations: Sequence[int] = EVO_SEPARATIONS,
) -> Planner:
  """Planner for the installed LiHa / MCA / RoMa layout."""
  return Planner(
    arms_from_separations(specs, separations),
    margin=MARGIN,
    max_age=max_age,
    clock=clock or time.monotonic,
  )
