"""What the arms on an EVO's rail have in common."""

from typing import TYPE_CHECKING, FrozenSet, List, Optional, Sequence, Tuple

from pylabrobot.tecan.evo.driver.configuration import ArmConfiguration, increments_to_mm
from pylabrobot.tecan.evo.driver.protocol import Value

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver


class Arm:
  """An arm on the rail. Each kind says how it reads its position and moves."""

  # Error codes a drive may still report while it is initialized: the outcome of an earlier step.
  _initialized_codes: FrozenSet[int] = frozenset({0})

  # How far below its safe height an arm still counts as raised, in mm.
  safe_z_tolerance = 5.0

  def __init__(self, driver: "EVODriver", configuration: ArmConfiguration):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
    """
    self._driver = driver
    self._arm_configuration = configuration
    self._saved_x_speed: Optional[List[int]] = None

  @property
  def configuration(self) -> ArmConfiguration:
    """What the arm reported about itself at discovery."""
    return self._arm_configuration

  @property
  def module(self) -> str:
    """The address the arm answers at."""
    return self._arm_configuration.module

  async def _send(
    self,
    command: str,
    params: Sequence[Optional[int]] = (),
    read_timeout: Optional[float] = None,
  ) -> List[Value]:
    """Send this arm a command."""
    return await self._driver.send_command(self.module, command, params, read_timeout=read_timeout)

  async def _request(self, command: str, selector: int, count: int = 1) -> List[int]:
    """Read at least `count` integers from a report command."""
    values = await self._send(command, [selector])
    numbers = [value for value in values if isinstance(value, int)]
    if len(numbers) != len(values) or len(numbers) < count:
      raise ValueError(f"unexpected reply to {self.module}{command}{selector}: {values}")
    return numbers

  def _drive_states(self, states: str) -> str:
    """The states of the fitted drives, out of those of all."""
    return states

  async def request_initialized(self) -> bool:
    """Whether every drive of the arm is initialized."""
    values = await self._send("REE")
    states = str(values[0]) if values else ""
    # One character per drive: its error code plus 0x40.
    fitted = self._drive_states(states)
    return len(fitted) > 0 and all(ord(s) - 0x40 in self._initialized_codes for s in fitted)

  async def request_x_position(self) -> float:
    """Where the arm is on the rail, in mm."""
    return increments_to_mm(await self.fw_request_x())

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    raise NotImplementedError

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way. `XAxis` clears it first."""
    raise NotImplementedError

  async def move_to_safe_z(self) -> None:
    """Raise the arm to the height it travels at, if it is lower."""
    raise NotImplementedError

  async def _request_x_speed(self) -> List[int]:
    """The registers `_set_x_speed` changes."""
    raise NotImplementedError

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the registers `_request_x_speed` read."""
    raise NotImplementedError

  def _limited_x_speed(self, registers: Sequence[int], speed: int) -> List[int]:
    """The registers with the speed along the rail no higher than `speed`."""
    return [min(registers[0], speed), *registers[1:]]

  async def limit_x_speed(self, speed: float) -> None:
    """Make the arm travel no faster along the rail, until `restore_x_speed`.

    Args:
      speed: in mm/s.

    Raises:
      ValueError: If the speed is not positive.
    """
    if speed <= 0:
      raise ValueError("speed must be positive")
    if self._saved_x_speed is None:
      self._saved_x_speed = await self._request_x_speed()
    await self._set_x_speed(self._limited_x_speed(self._saved_x_speed, round(speed * 10)))

  async def restore_x_speed(self) -> None:
    """Put back the speed the arm had before `limit_x_speed`."""
    if self._saved_x_speed is not None:
      await self._set_x_speed(self._saved_x_speed)
      self._saved_x_speed = None

  @staticmethod
  def _check_range(what: str, value: float, allowed: Tuple[float, float]) -> None:
    """Refuse a value outside the range an axis has."""
    if not allowed[0] <= value <= allowed[1]:
      raise ValueError(f"{what} must be from {allowed[0]} to {allowed[1]}, got {value}")
