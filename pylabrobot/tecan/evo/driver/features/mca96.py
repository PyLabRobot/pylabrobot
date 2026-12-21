"""The 96-channel arm."""

from typing import TYPE_CHECKING, FrozenSet, List, Optional, Sequence

from pylabrobot.tecan.evo.driver.configuration import (
  MCA96Configuration,
  increments_to_mm,
  mm_to_increments,
)
from pylabrobot.tecan.evo.driver.features.arm import Arm

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver


class MCA96(Arm):
  """A 96-channel arm.

  Positions are of the arm's own axes: x along the rail, y towards the front, and z upwards from the
  lowest position to `configuration.z_max`, raised.
  """

  _initialized_codes: FrozenSet[int] = frozenset({0, 25})

  # Where in y the arm parks, in mm.
  park_y = 100.0

  # The plunger's position with nothing drawn, and the ramps and speed it goes there with, in steps,
  # steps/s2 and steps/s.
  _plunger_ready = 50000
  _plunger_ready_speed = (1152000, 80000, 3200000)

  def __init__(self, driver: "EVODriver", configuration: MCA96Configuration):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
    """
    super().__init__(driver, configuration)
    self._configuration = configuration

  @property
  def configuration(self) -> MCA96Configuration:
    """What the arm reported about itself at discovery."""
    return self._configuration

  def _drive_states(self, states: str) -> str:
    """Leave out the gripper drive, the fourth, of an arm without one."""
    if self._configuration.gripper_max is None:
      return states[:3] + states[4:]
    return states

  # -- reading ------------------------------------------------------------------------------

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    return (await self._request("RPA", 0, count=3))[0]

  async def request_y_position(self) -> float:
    """Where the arm is in y, in mm."""
    return increments_to_mm((await self._request("RPA", 0, count=3))[1])

  async def request_z_position(self) -> float:
    """How high the arm is, in mm."""
    return increments_to_mm((await self._request("RPA", 0, count=3))[2])

  # -- moving -------------------------------------------------------------------------------

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way."""
    await self._send("PAA", [x])

  async def _request_x_speed(self) -> List[int]:
    """The speeds in x and y."""
    return (await self._request("RPA", 2, count=2))[:2]

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the speeds in x and y."""
    await self._send("SPA", [2, *registers])

  def _limited_x_speed(self, registers: Sequence[int], speed: int) -> List[int]:
    """The registers with both speeds no higher than `speed`."""
    return [min(register, speed) for register in registers]

  async def move_to_safe_z(self) -> None:
    """Raise the arm all the way, if it is lower."""
    if await self.request_z_position() < self._configuration.z_max - self.safe_z_tolerance:
      await self.move_to_z_position(self._configuration.z_max)

  async def move_to_z_position(self, z: float) -> None:
    """Move the arm up or down.

    Args:
      z: where to, in mm.

    Raises:
      ValueError: If the height is out of range.
    """
    self._check_range("z", z, (0.0, self._configuration.z_max))
    await self._send("PAA", [None, None, mm_to_increments(z)])

  async def move_to(self, x: float, y: float) -> None:
    """Raise the arm and move it over a place.

    Args:
      x: along the rail, in mm.
      y: in mm.

    Raises:
      ValueError: If a position is out of range. Nothing has moved.
    """
    self._check_range("y", y, (0.0, self._configuration.y_max))
    async with self._driver.x_axis.path(self, x):
      await self.move_to_safe_z()
      await self._send("PAA", [mm_to_increments(x), mm_to_increments(y)])

  # -- initializing -------------------------------------------------------------------------

  async def initialize_plunger(self) -> None:
    """Initialize the plunger, which the arm's own initialization leaves out.

    Raises:
      RuntimeError: If the arm is not raised.
    """
    z = await self.request_z_position()
    if z < self._configuration.z_max - self.safe_z_tolerance:
      raise RuntimeError(f"{self.module} is at {z} mm; raise it before initializing the plunger")
    gripper: Optional[float] = self._configuration.gripper_max
    if gripper is not None:
      await self._send("PAA", [None, None, None, mm_to_increments(gripper)])
    await self._send("PID", read_timeout=self._driver.initialization_timeout)
    await self._send("ASH", [0])
    await self._send("ASH", [0])
    await self._send("SLP", list(self._plunger_ready_speed))
    await self._send("PPA", [self._plunger_ready])
