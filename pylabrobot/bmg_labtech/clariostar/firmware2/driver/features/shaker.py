"""The shaker: moves the plate to mix its wells (IdleMoveCommand)."""

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
  from ..master import CLARIOstarFirmware2Driver

ShakePattern = Literal["orbital", "linear", "double_orbital"]

# IdleMoveCommand modes for the CLARIOstar's shaking patterns.
_SHAKE_PATTERNS = {"orbital": 3, "double_orbital": 4, "linear": 8}
# Shakes this long or longer pause 1 s every 59 s, as Voyager sends them.
_SHAKE_LONG = 300
_SHAKE_ON_OFF = (59, 1)


class Shaker:
  """The shaker (IdleMoveCommand).  Orbital and linear shaking ran on the tested reader
  (CLARIOstar Plus, firmware 2.11), alone and before a read; double orbital has not run on a reader.

  Reached as ``driver.shaker``.
  """

  def __init__(self, driver: "CLARIOstarFirmware2Driver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    self._driver = driver

  @staticmethod
  def build_shake(pattern: ShakePattern, speed: int, duration: int) -> bytes:
    """IdleMoveCommand fields: mode (the pattern), speed code (rpm / 100 - 1), duration (s), off and
    on times.

    Raises:
      ValueError: if the pattern is unknown, the speed not a positive multiple of 100 rpm, or the
        duration not 1-65535 s.
    """
    if pattern not in _SHAKE_PATTERNS:
      raise ValueError(f"shake pattern must be one of {sorted(_SHAKE_PATTERNS)}, got {pattern!r}")
    if speed < 100 or speed % 100 != 0:
      raise ValueError(f"shake speed must be a positive multiple of 100 rpm, got {speed}")
    if not 1 <= duration <= 0xFFFF:
      raise ValueError(f"shake duration must be 1-65535 s, got {duration}")
    on, off = _SHAKE_ON_OFF if duration >= _SHAKE_LONG else (0, 0)
    return (
      bytes([_SHAKE_PATTERNS[pattern], speed // 100 - 1])
      + duration.to_bytes(2, "big")
      + off.to_bytes(2, "big")
      + on.to_bytes(2, "big")
    )

  def _check_limits(self, pattern: ShakePattern, speed: int, duration: int) -> None:
    """Raise if the firmware limits (read at setup) refuse the speed or the duration.

    Raises:
      RuntimeError: if the firmware limits are not read yet.
      ValueError: if the speed is above the pattern's limit or the duration outside the range.
    """
    limits = self._driver.firmware_limits
    if limits is None or limits.shake_speed is None or limits.shake_duration_range is None:
      raise RuntimeError("the firmware's shaking limits are not read yet; call `setup` first")
    if speed > limits.shake_speed[pattern]:
      raise ValueError(f"{pattern} shaking goes up to {limits.shake_speed[pattern]} rpm")
    low, high = limits.shake_duration_range
    if not low <= duration <= high:
      raise ValueError(f"shake duration must be {low}-{high} s, got {duration}")

  async def shake(self, pattern: ShakePattern, speed: int, duration: int) -> None:
    """Shake the plate and wait until the shaking is done.

    Like Voyager, first moves the plate in when the drawer is out or the motors are off.  A shake
    that fails, times out or is cancelled once sent is stopped with STOP, as a read is; whether
    STOP ends a shake has not been seen on a reader.

    Args:
      pattern: "orbital", "linear" or "double_orbital".
      speed: rpm, a multiple of 100, up to the firmware's limit (700 rpm on the tested reader, for
        every pattern).
      duration: seconds, within the firmware's limits (1-3600 s on the tested reader).

    Raises:
      ValueError: if an argument is invalid (``build_shake``) or outside the firmware's limits.
      CLARIOstarCommandRefusedError: if the reader refuses the shake.
      RuntimeError: if the reader already runs a read, an adjustment or a shake for this driver.
    """
    body = self.build_shake(pattern, speed, duration)
    self._check_limits(pattern, speed, duration)
    async with self._driver._claimed("a shake"):
      status = await self._driver.request_status()
      if status.drawer_open or not status.motors_enabled:
        await self._driver.drawer.close()
      try:
        await self._driver._idle_move(body)
        await self._driver._wait_until_ready(duration + 60.0, self._driver.default_poll_interval)
      except BaseException:
        await self._driver._drain_and_stop()
        raise
