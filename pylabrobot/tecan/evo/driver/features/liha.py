"""The liquid handling arm with syringe dilutors."""

import logging
from typing import TYPE_CHECKING, FrozenSet, List, Optional, Sequence, Tuple

from pylabrobot.tecan.evo.driver.configuration import (
  LiHaConfiguration,
  LiHaSettings,
  increments_to_mm,
  mm_to_increments,
)
from pylabrobot.tecan.evo.driver.errors import EVODilutorError, EVOError
from pylabrobot.tecan.evo.driver.features.arm import Arm

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver

logger = logging.getLogger(__name__)


class LiHa(Arm):
  """A liquid handling arm with syringe dilutors.

  Positions are of the arm's own axes: x along the rail and y towards the front, both of the
  rearmost channel, and z upwards from the lowest position to `configuration.z_max`, raised.
  """

  _initialized_codes: FrozenSet[int] = frozenset({0, 9, 11, 12, 17, 18, 19, 20, 21, 24, 25, 26, 27})

  # How far apart the channels can stand in y, in mm.
  y_spacing_range: Tuple[float, float] = (9.0, 38.0)

  # The flush after the plungers are initialized: full steps drawn from the system liquid, and how
  # fast they are pushed out, in half steps per second.
  _flush_steps = 100
  _flush_speed = 1800

  def __init__(
    self, driver: "EVODriver", configuration: LiHaConfiguration, settings: Optional[LiHaSettings]
  ):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
      settings: what it does not report. Initializing the arm needs them.
    """
    super().__init__(driver, configuration)
    self._configuration = configuration
    self.settings = settings

  @property
  def configuration(self) -> LiHaConfiguration:
    """What the arm reported about itself at discovery."""
    return self._configuration

  @property
  def num_channels(self) -> int:
    """How many channels the arm has."""
    return self._configuration.num_channels

  # -- reading ------------------------------------------------------------------------------

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    return (await self._request("RPX", 0))[0]

  async def request_y_position(self) -> float:
    """Where the rearmost channel is in y, in mm."""
    return increments_to_mm((await self._request("RPY", 0))[0])

  async def request_y_spacing(self) -> float:
    """How far apart the channels stand, in mm."""
    return increments_to_mm((await self._request("RPY", 0, count=2))[1])

  async def request_z_positions(self) -> List[float]:
    """How high each channel is, in mm."""
    heights = await self._request("RPZ", 0, count=self.num_channels)
    return [increments_to_mm(z) for z in heights[: self.num_channels]]

  async def sense_tip_presence(self) -> List[bool]:
    """Whether each channel carries a disposable tip."""
    values = await self._send("RTS")
    if len(values) == 0 or not isinstance(values[0], int):
      raise ValueError(f"unexpected reply to {self.module}RTS: {values}")
    return [bool(values[0] >> channel & 1) for channel in range(self.num_channels)]

  async def request_failed_dilutors(self) -> List[int]:
    """The channels whose dilutor reports an error, 0-indexed from the back."""
    states = (await self._send("RDS"))[-self.num_channels :]
    return [channel for channel, state in enumerate(states) if state != 0]

  # -- moving -------------------------------------------------------------------------------

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way."""
    await self._send("PAX", [x])

  async def _request_x_speed(self) -> List[int]:
    """The speed and acceleration along the rail."""
    return [(await self._request("RPX", 2))[0], (await self._request("RPX", 1))[0]]

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the speed and acceleration along the rail."""
    await self._send("SFX", list(registers))

  async def move_to_safe_z(self) -> None:
    """Raise every channel all the way, if one is lower."""
    if min(await self.request_z_positions()) < self._configuration.z_max - self.safe_z_tolerance:
      await self.move_channels_in_z([self._configuration.z_max] * self.num_channels)

  async def move_channels_in_z(self, zs: Sequence[float]) -> None:
    """Move the channels up or down.

    Args:
      zs: where to, in mm, one per channel.

    Raises:
      ValueError: If a height is out of range, or there is not one per channel.
    """
    await self._send("PAZ", self._z_increments(zs))

  def _z_increments(self, zs: Sequence[float]) -> List[int]:
    """Checked heights, one per channel, as the firmware counts them."""
    if len(zs) != self.num_channels:
      raise ValueError(f"expected {self.num_channels} heights, got {len(zs)}")
    for z in zs:
      self._check_range("z", z, (0.0, self._configuration.z_max))
    return [mm_to_increments(z) for z in zs]

  async def move_to(self, x: float, y: float, zs: Sequence[float], y_spacing: float = 9.0) -> None:
    """Raise the channels, move over a place, and lower them there.

    Args:
      x: along the rail, in mm.
      y: of the rearmost channel, in mm.
      zs: how high each channel ends, in mm.
      y_spacing: how far apart the channels stand, in mm.

    Raises:
      ValueError: If a position is out of range. Nothing has moved.
    """
    self._check_range("y_spacing", y_spacing, self.y_spacing_range)
    if y > self._configuration.y_max:
      raise ValueError(f"y must be at most {self._configuration.y_max}, got {y}")
    heights = self._z_increments(zs)
    top = mm_to_increments(self._configuration.z_max)
    async with self._driver.x_axis.path(self, x):
      await self._send("SHZ", [top] * self.num_channels)
      await self._send(
        "PAA", [mm_to_increments(x), mm_to_increments(y), mm_to_increments(y_spacing), *heights]
      )

  # -- initializing -------------------------------------------------------------------------

  def check_settings(self) -> LiHaSettings:
    """The settings, once they are known to allow an initialization.

    Raises:
      ValueError: If they are missing, or do not fit the arm.
    """
    if self.settings is None:
      raise ValueError(
        f"{self.module} is a LiHa: declare its LiHaSettings, whose flush_position says where its "
        "wash station is"
      )
    bad = [c for c in self.settings.out_of_service_channels if not 0 <= c < self.num_channels]
    if bad:
      raise ValueError(f"{self.module} has {self.num_channels} channels, not {bad}")
    z = self.settings.flush_position[2]
    self._check_range("flush_position z", z, (0.0, self._configuration.z_max))
    return self.settings

  async def initialize_plungers(self) -> None:
    """Initialize the plungers over the wash station and flush them, then raise the channels.

    Raises:
      EVODilutorError: If a dilutor fails. The channels stay where they are.
    """
    settings = self.check_settings()
    x, y, z = settings.flush_position
    top = self._configuration.z_max
    working = [c for c in range(self.num_channels) if c not in settings.out_of_service_channels]

    def each(value: int) -> List[Optional[int]]:
      """A plunger parameter for the working channels."""
      return [value if c in working else None for c in range(self.num_channels)]

    await self.move_to(x, y, [z if c in working else top for c in range(self.num_channels)])
    if working:
      try:
        await self._send(
          "PID", [sum(1 << c for c in working)], read_timeout=self._driver.initialization_timeout
        )
      except EVODilutorError:
        await self._log_failed_dilutors()
        raise
      await self._send("PVL", each(1))
      await self._send("PPR", each(self._flush_steps))
      await self._send("PVL", each(0))
      await self._send("SEP", each(self._flush_speed))
      await self._send("PPR", each(-self._flush_steps))
    await self.move_channels_in_z([top] * self.num_channels)

  async def _log_failed_dilutors(self) -> None:
    """Say which dilutors failed, so they can be repaired or declared out of service."""
    try:
      failed = await self.request_failed_dilutors()
    except EVOError as error:
      logger.error("%s: which dilutors failed could not be read: %s", self.module, error)
    else:
      logger.error("%s: the dilutors of channels %s failed", self.module, failed)
