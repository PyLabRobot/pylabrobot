"""The rail the arms share.

The arms cannot pass each other, and each reports its position on one common X axis. The firmware
does not keep them apart, so a move that would bring two arms closer than they fit pushes the other
arm aside first.
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple

from pylabrobot.tecan.evo.driver.configuration import increments_to_mm, mm_to_increments
from pylabrobot.tecan.evo.driver.features.arm import Arm

logger = logging.getLogger(__name__)


def plan_x_moves(
  positions: Sequence[int],
  limits: Sequence[Tuple[int, int]],
  separations: Sequence[int],
  index: int,
  target: int,
  tolerance: int = 0,
) -> List[Tuple[int, int]]:
  """The moves that bring one arm to a target, the arms in its way first.

  Args:
    positions: where the arms are, left to right.
    limits: the lowest and highest position of each arm.
    separations: how close each arm may come to its right neighbour.
    index: the arm to move.
    target: where to move it.
    tolerance: how much closer than its separation a pair may read without counting as too close.

  Returns:
    `(arm index, target)` in the order to run them, `index` itself last. An arm that is not in the
    way is not moved.

  Raises:
    ValueError: If an arm would leave its limits, or end too close to a neighbour.
  """
  now = list(positions)
  moves: List[Tuple[int, int]] = []

  def move(arm: int, destination: int) -> None:
    """Clear the way for one arm, then move it."""
    lowest, highest = limits[arm]
    if not lowest <= destination <= highest:
      raise ValueError(f"arm {arm} cannot go to {destination}, only {lowest} to {highest}")
    if destination > now[arm] and arm + 1 < len(now):
      needed = destination + separations[arm]
      if now[arm + 1] < needed - tolerance:
        move(arm + 1, needed)
    if destination < now[arm] and arm > 0:
      needed = destination - separations[arm - 1]
      if now[arm - 1] > needed + tolerance:
        move(arm - 1, needed)
    moves.append((arm, destination))
    now[arm] = destination
    # The neighbour it moves away from may have been too close to begin with.
    for left in (arm - 1, arm):
      if 0 <= left < len(separations):
        gap = now[left + 1] - now[left]
        if gap < separations[left] - tolerance:
          raise ValueError(
            f"arms {left} and {left + 1} would be {gap} apart, less than {separations[left]}"
          )

  move(index, target)
  return moves


class XAxis:
  """Moves the arms along their rail without letting them meet."""

  # How far a position may read from where the arm was sent, in tenths of a millimetre.
  position_tolerance = 2
  # How long an arm may take to arrive, and how often it is asked, in s.
  arrival_timeout = 60.0
  poll_interval = 0.05

  def __init__(
    self,
    arms: Sequence[Arm],
    separations: Optional[Mapping[Tuple[str, str], float]] = None,
    clearance: float = 60.0,
    x_min: float = -14.0,
  ):
    """
    Args:
      arms: the arms on the rail, in any order.
      separations: the closest two neighbours may come, in mm between their reported positions, by
        their modules from left to right. A pair not given keeps `clearance` more than the distance
        at which they touch.
      clearance: added to the distance at which two arms touch, in mm.
      x_min: how far left the leftmost arm may go, in mm.

    Raises:
      ValueError: If two arms report the same range, or a separation is given for arms that are not
        neighbours or that would touch at it.
    """
    # An arm's range ends where the arms to its right are pushed to the end of the rail. So the
    # ranges grow from left to right, and two neighbours touch at the difference of theirs.
    self.arms: List[Arm] = sorted(arms, key=lambda arm: arm.configuration.x_max)
    given = dict(separations or {})
    self._separations: List[int] = []
    for left, right in zip(self.arms, self.arms[1:]):
      contact = right.configuration.x_max - left.configuration.x_max
      if contact <= 0:
        raise ValueError(f"{left.module} and {right.module} report one range; their order is open")
      separation = given.pop((left.module, right.module), contact + clearance)
      if separation < contact:
        raise ValueError(
          f"{left.module} and {right.module} touch at {contact:.1f} mm, more than {separation} mm"
        )
      self._separations.append(mm_to_increments(separation))
    if given:
      raise ValueError(f"separations of arms that are not neighbours: {sorted(given)}")
    self._limits: List[Tuple[int, int]] = []
    lowest = mm_to_increments(x_min)
    for index, arm in enumerate(self.arms):
      if index > 0:
        lowest += self._separations[index - 1]
      self._limits.append((lowest, mm_to_increments(arm.configuration.x_max)))
    self._lock = asyncio.Lock()
    self._fault: Optional[str] = None

  @property
  def separations(self) -> Dict[Tuple[str, str], float]:
    """The closest each pair of neighbours may come, in mm."""
    return {
      (left.module, right.module): increments_to_mm(separation)
      for left, right, separation in zip(self.arms, self.arms[1:], self._separations)
    }

  def x_range(self, arm: Arm) -> Tuple[float, float]:
    """The lowest and highest position of an arm, the others out of its way, in mm."""
    lowest, highest = self._limits[self.arms.index(arm)]
    return increments_to_mm(lowest), increments_to_mm(highest)

  def park_positions(self, margin: float = 150.0) -> Dict[str, float]:
    """Where the arms right of the LiHas park, in mm by module.

    Args:
      margin: how far short of its range each parks. An arm parks further left when its right
        neighbour would be too close.

    Raises:
      ValueError: If an arm has no room to park.
    """
    parks: Dict[str, float] = {}
    neighbour: Optional[int] = None
    for index in range(len(self.arms) - 1, -1, -1):
      arm = self.arms[index]
      if arm.configuration.kind == "liha":
        break
      lowest, highest = self._limits[index]
      x = highest - mm_to_increments(margin)
      if neighbour is not None:
        x = min(x, neighbour - self._separations[index])
      if x < lowest:
        raise ValueError(f"{arm.module} has no room to park")
      parks[arm.module] = increments_to_mm(x)
      neighbour = x
    return parks

  def check_positions(self, positions: Mapping[str, float]) -> None:
    """Refuse positions at which two arms would be too close.

    Args:
      positions: in mm by module, one for every arm.

    Raises:
      ValueError: If two neighbours are closer than their separation.
    """
    for (left, right), separation in self.separations.items():
      gap = positions[right] - positions[left]
      if mm_to_increments(gap) < mm_to_increments(separation):
        raise ValueError(f"{left} and {right} would be {gap:.1f} mm apart, less than {separation}")

  def acknowledge_fault(self) -> None:
    """Allow moves again after one failed, once the arms have been looked at."""
    self._fault = None

  async def _wait_for_arrival(self, arm: Arm, target: int) -> None:
    """Wait until an arm reports the position it was sent to."""
    deadline = time.monotonic() + self.arrival_timeout
    while abs(await arm.fw_request_x() - target) > self.position_tolerance:
      if time.monotonic() > deadline:
        raise TimeoutError(f"{arm.module} did not arrive at {increments_to_mm(target)} mm")
      await asyncio.sleep(self.poll_interval)

  async def _plan(self, arm: Arm, x: float) -> List[Tuple[int, int]]:
    """Which arms have to move aside for `arm`, and where to."""
    positions = [await each.fw_request_x() for each in self.arms]
    moves = plan_x_moves(
      positions,
      self._limits,
      self._separations,
      self.arms.index(arm),
      mm_to_increments(x),
      tolerance=self.position_tolerance,
    )
    return moves[:-1]

  async def _move_aside(self, moves: Sequence[Tuple[int, int]]) -> None:
    """Raise and move the arms that are in the way, one after another."""
    for index, target in moves:
      blocking = self.arms[index]
      logger.debug("moving %s aside to %.1f mm", blocking.module, increments_to_mm(target))
      await blocking.move_to_safe_z()
      await blocking.fw_move_x(target)
      await self._wait_for_arrival(blocking, target)

  @asynccontextmanager
  async def path(self, arm: Arm, x: float) -> AsyncIterator[None]:
    """Hold the rail while an arm moves to a position, with the way cleared first.

    A move that fails inside leaves the arms where they stopped and refuses every later one until
    `acknowledge_fault`, since a position may no longer be what it was sent to.

    Args:
      arm: the arm that moves inside the context.
      x: how far it goes, in mm.

    Raises:
      RuntimeError: If an earlier move failed.
      ValueError: If the arm cannot go there. Nothing has moved.
    """
    async with self._lock:
      if self._fault is not None:
        raise RuntimeError(f"an earlier move failed ({self._fault}); look at the arms first")
      moving = False
      try:
        lowest, highest = self.x_range(arm)
        if not lowest <= x <= highest:
          raise ValueError(f"{arm.module} goes from {lowest} to {highest} mm, not to {x}")
        moves = await self._plan(arm, x)
        moving = True
        await self._move_aside(moves)
        yield
      except BaseException as error:
        if moving or not isinstance(error, ValueError):
          self._fault = f"{type(error).__name__}: {error}"
        raise
