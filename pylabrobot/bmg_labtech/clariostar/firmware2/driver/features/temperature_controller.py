"""The temperature controller: the incubator's two heating plates (bottom and top) and their
sensors."""

import logging
import time
from typing import TYPE_CHECKING, Literal, Optional, Tuple

if TYPE_CHECKING:
  from ..master import CLARIOstarFirmware2Driver, CLARIOstarFirmware2Status

logger = logging.getLogger(__name__)

# IncubatorCommand types, as Voyager sends them: off (no heating, no sensors), heat to the nominal
# temperature, or monitor only (the sensors report, nothing heats).
_INCUBATOR_OFF = 0x00
_INCUBATOR_ON = 0x01
_INCUBATOR_MONITOR = 0x02

Sensor = Literal["bottom", "top", "mean"]


class TemperatureController:
  """The temperature controller (IncubatorCommand).

  Reached as ``driver.temperature_controller``.  The reader holds one setting at a time (off,
  heating to a target, or monitoring only), so the target is kept here.  Its sensors report nothing
  until heating or monitoring is started; ``measure_temperature`` starts monitoring when they are
  off.

  Attributes:
    target_temperature: the temperature it heats to, in degrees C; None while it does not heat.
  """

  default_temperature_tolerance: float = 0.5
  default_temperature_timeout: float = 600.0
  # Seconds to wait for the sensors to report: the tested reader reported its temperatures one
  # status poll after the monitoring command.
  default_sensor_timeout: float = 5.0

  def __init__(self, driver: "CLARIOstarFirmware2Driver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    self._driver = driver
    self.target_temperature: Optional[float] = None

  def _get_temperature_range(self) -> Tuple[float, float]:
    """The targets the firmware takes, degrees C (its limits; the tested reader's are 25-45)."""
    limits = self._driver.firmware_limits
    if limits is None or limits.temperature_range is None:
      raise RuntimeError("the firmware limits are not read yet; call `setup` first")
    return limits.temperature_range

  @staticmethod
  def _select(status: "CLARIOstarFirmware2Status", sensor: Sensor) -> Optional[float]:
    """The reading of ``sensor`` in ``status``; None while either sensor reports none."""
    bottom, top = status.temperature_bottom, status.temperature_top
    if bottom is None or top is None:
      return None
    if sensor == "bottom":
      return bottom
    if sensor == "top":
      return top
    return (bottom + top) / 2

  async def start_monitoring(self) -> None:
    """Start the sensors without heating (Voyager's monitoring).  While heating, nothing is sent:
    the sensors already report, and monitoring would stop the heating."""
    if self.target_temperature is not None:
      return
    await self._driver._set_incubator(_INCUBATOR_MONITOR, 0)
    logger.info("temperature monitoring started")

  async def measure_temperature(
    self, sensor: Sensor = "mean", timeout: Optional[float] = None
  ) -> float:
    """The measured temperature, in degrees C; starts monitoring if the sensors are off.

    Args:
      sensor: the bottom or top heating plate's sensor, or their mean.
      timeout: seconds to wait for the sensors to report; ``default_sensor_timeout`` when None.

    Raises:
      ValueError: if ``sensor`` is not "bottom", "top" or "mean".
      TimeoutError: if the sensors do not report within ``timeout``.
    """
    if sensor not in ("bottom", "top", "mean"):
      raise ValueError(f"sensor must be 'bottom', 'top' or 'mean', got {sensor!r}")
    status = await self._driver.request_status()
    if self._select(status, sensor) is None:
      await self.start_monitoring()
      status = await self._driver._wait_until_ready(
        self.default_sensor_timeout if timeout is None else timeout,
        self._driver.default_poll_interval,
        until=lambda s: self._select(s, sensor) is not None,
      )
    value = self._select(status, sensor)
    assert value is not None
    return value

  async def measure_humidity(self, timeout: Optional[float] = None) -> float:
    """The relative humidity in the reader, percent; starts monitoring if the sensors are off.

    Raises:
      RuntimeError: if the reader has no humidity sensor.
      TimeoutError: if the sensor does not report within ``timeout`` seconds
        (``default_sensor_timeout`` when None).
    """
    if not self._driver.configuration.humidity_sensor:
      raise RuntimeError("the reader has no humidity sensor")
    status = await self._driver.request_status()
    if status.humidity is None:
      await self.start_monitoring()
      status = await self._driver._wait_until_ready(
        self.default_sensor_timeout if timeout is None else timeout,
        self._driver.default_poll_interval,
        until=lambda s: s.humidity is not None,
      )
    assert status.humidity is not None
    return status.humidity

  async def start_temperature_control(self, temperature: float) -> None:
    """Start heating both plates to ``temperature``, in degrees C, and hold it.  The reader has no
    cooling: below the current temperature it only stops heating.

    Raises:
      RuntimeError: if the firmware limits are not read yet.
      ValueError: if ``temperature`` is outside the firmware's range.
    """
    low, high = self._get_temperature_range()
    if not low <= temperature <= high:
      raise ValueError(f"temperature must be {low}-{high} C, got {temperature}")
    await self._driver._set_incubator(_INCUBATOR_ON, temperature)
    self.target_temperature = temperature
    logger.info("temperature control started: %.1f C", temperature)

  async def stop_temperature_control(self) -> None:
    """Stop heating; the sensors keep reporting (Voyager's monitoring)."""
    await self._driver._set_incubator(_INCUBATOR_MONITOR, 0)
    self.target_temperature = None
    logger.info("temperature control stopped; the sensors keep reporting")

  async def stop_monitoring(self) -> None:
    """Stop heating and the sensors (Voyager's incubator off)."""
    await self._driver._set_incubator(_INCUBATOR_OFF, 0)
    self.target_temperature = None
    logger.info("temperature control and monitoring stopped")

  async def wait_for_temperature(
    self,
    *,
    sensor: Sensor = "mean",
    tolerance: Optional[float] = None,
    timeout: Optional[float] = None,
  ) -> float:
    """Wait until the temperature (``measure_temperature``) is within ``tolerance`` of the target;
    return it.

    Args:
      sensor: the bottom or top heating plate's sensor, or their mean.
      tolerance: degrees C; ``default_temperature_tolerance`` when None.
      timeout: seconds; ``default_temperature_timeout`` when None.

    Raises:
      RuntimeError: if no target temperature is set.
      TimeoutError: if it is not reached within ``timeout``.
    """
    if self.target_temperature is None:
      raise RuntimeError("no target temperature set; call `start_temperature_control` first")
    target = self.target_temperature
    tolerance = self.default_temperature_tolerance if tolerance is None else tolerance
    timeout = self.default_temperature_timeout if timeout is None else timeout
    start = time.monotonic()

    def reached(status: "CLARIOstarFirmware2Status") -> bool:
      """Whether ``sensor`` reads within the tolerance of the target."""
      value = self._select(status, sensor)
      return value is not None and abs(value - target) <= tolerance

    status = await self._driver._wait_until_ready(
      timeout, self._driver.default_poll_interval, until=reached
    )
    value = self._select(status, sensor)
    assert value is not None
    logger.info(
      "%.1f C reached (target %.1f C) after %.0f s", value, target, time.monotonic() - start
    )
    return value
