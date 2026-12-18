import asyncio
import logging
import math
from typing import Any, Literal, Optional, Union

from pylabrobot.events import event_operation, is_event_bus_active, resource_reference
from pylabrobot.io.serial import Serial
from pylabrobot.resources import Coordinate
from pylabrobot.resources.carrier import PlateHolder

try:
  import serial

  HAS_SERIAL = True
except ImportError as e:
  HAS_SERIAL = False
  _SERIAL_IMPORT_ERROR = e

logger = logging.getLogger(__name__)

ShakeState = Literal[
  "shaking",
  "stopping",
  "braking",
  "home",
  "manual",
  "accelerating",
  "decelerating",
  "eco",
  "booting",
]
ElmState = Literal["undefined", "locked", "unlocked", "error"]

_SHAKE_STATES: dict[str, ShakeState] = {
  "0": "shaking",
  "1": "stopping",
  "2": "braking",
  "3": "home",
  "4": "manual",
  "5": "accelerating",
  "6": "decelerating",
  "7": "braking",
  "90": "eco",
  "99": "booting",
}
_ELM_STATES: dict[str, ElmState] = {"0": "undefined", "1": "locked", "3": "unlocked", "9": "error"}


class BioShake(PlateHolder):
  """Serial driver for QInstruments BioShake devices."""

  def __init__(
    self,
    port: str,
    name: str,
    size_x: float,
    size_y: float,
    size_z: float,
    child_location: Coordinate,
    pedestal_size_z: float,
    model: Optional[str] = None,
    timeout: int = 60,
    supports_shaking: bool = False,
    supports_locking: bool = False,
    supports_temperature_control: bool = False,
    supports_active_cooling: bool = False,
  ):
    if not HAS_SERIAL:
      raise RuntimeError(f"pyserial is required for BioShake. Import error: {_SERIAL_IMPORT_ERROR}")

    PlateHolder.__init__(
      self,
      name=name,
      size_x=size_x,
      size_y=size_y,
      size_z=size_z,
      child_location=child_location,
      pedestal_size_z=pedestal_size_z,
      category="bioshake",
      model=model,
    )

    self.port = port
    self.timeout = timeout
    self.io = Serial(
      human_readable_device_name="QInstruments BioShake",
      port=self.port,
      baudrate=9600,
      bytesize=serial.EIGHTBITS,
      parity=serial.PARITY_NONE,
      stopbits=serial.STOPBITS_ONE,
      write_timeout=10,
      timeout=self.timeout,
    )
    self.supports_shaking = supports_shaking
    self.supports_locking = supports_locking
    self.supports_temperature_control = supports_temperature_control
    self.supports_active_cooling = supports_active_cooling
    self._serial_lock = asyncio.Lock()
    self._motion_lock = asyncio.Lock()

  async def send_command(self, cmd: str, delay: float = 0.5, timeout: float = 2) -> Optional[str]:
    """Send one serial command and read its reply before sending another."""
    try:
      async with self._serial_lock:
        await self.io.reset_input_buffer()
        await self.io.reset_output_buffer()
        await self.io.write((cmd + "\r").encode("ascii"))
        await asyncio.sleep(delay)
        with self.io.temporary_timeout(timeout):
          response = await self.io.readline()

      decoded = response.decode("ascii", errors="ignore").strip()

      if not decoded:
        raise RuntimeError(f"Timed out waiting for response to '{cmd}'")

      if decoded.startswith("e"):
        logger.error("[BioShake %s] error for '%s': '%s'", self.port, cmd, decoded)
        raise RuntimeError(f"Device returned error for '{cmd}': '{decoded}'")

      if decoded.startswith("u ->"):
        raise NotImplementedError(f"'{cmd}' not supported: '{decoded}'")

      if decoded.lower() == "ok":
        return None

      return decoded

    except Exception as e:
      raise RuntimeError(f"Unexpected error while sending '{cmd}': {type(e).__name__}: {e}") from e

  async def _request_number(self, command: str) -> float:
    """Read a finite numeric value from the device."""
    response = await self.send_command(command, delay=0.2)
    if response is None:
      raise RuntimeError(f"Expected a numeric BioShake reply to {command}, got 'ok'")
    try:
      value = float(response)
    except ValueError as exc:
      raise RuntimeError(f"Unexpected BioShake reply to {command}: {response!r}") from exc
    if not math.isfinite(value):
      raise RuntimeError(f"Unexpected BioShake reply to {command}: {response!r}")
    return value

  async def request_shake_state(self) -> ShakeState:
    """Read the shaker's motion and home state."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    response = await self.send_command("getShakeState", delay=0.2)
    if response is None or response not in _SHAKE_STATES:
      raise RuntimeError(f"Unknown BioShake shaker state: {response!r}")
    return _SHAKE_STATES[response]

  async def request_current_speed_rpm(self) -> float:
    """Read the current shaking speed in revolutions per minute."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    return await self._request_number("getShakeActualSpeed")

  async def request_elm_state(self) -> ElmState:
    """Read the physical state of the edge-locking mechanism."""
    if not self.supports_locking:
      raise RuntimeError("This BioShake device does not have an ELM.")
    response = await self.send_command("getElmState", delay=0.2)
    if response is None or response not in _ELM_STATES:
      raise RuntimeError(f"Unknown BioShake ELM state: {response!r}")
    return _ELM_STATES[response]

  async def request_shake_speed_limits_rpm(self) -> tuple[int, int]:
    """Read the firmware's minimum and maximum target speeds in revolutions per minute."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    minimum = await self._request_number("getShakeMinRpm")
    maximum = await self._request_number("getShakeMaxRpm")
    if not minimum.is_integer() or not maximum.is_integer() or not 0 < minimum <= maximum:
      raise RuntimeError(f"Invalid BioShake speed limits: {minimum}, {maximum} rpm")
    return int(minimum), int(maximum)

  async def request_shake_ramp_limits(self) -> tuple[int, int]:
    """Read the minimum and maximum acceleration/deceleration times in seconds."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    minimum = await self._request_number("getShakeAccelerationMin")
    maximum = await self._request_number("getShakeAccelerationMax")
    if not minimum.is_integer() or not maximum.is_integer() or not 0 <= minimum <= maximum:
      raise RuntimeError(f"Invalid BioShake ramp limits: {minimum}, {maximum} seconds")
    return int(minimum), int(maximum)

  async def _expect_ok(self, command: str, timeout: float = 2) -> None:
    """Require the firmware's acknowledgement for a state-changing command."""
    response = await self.send_command(command, delay=0.2, timeout=timeout)
    if response is not None:
      raise RuntimeError(f"Expected 'ok' after {command}, got {response!r}")

  async def _move_to_home(self, command: str, timeout: float) -> None:
    """Allow for a delayed acknowledgement and then verify the home position."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    await self._expect_ok(command, timeout=timeout)
    while await self.request_shake_state() != "home":
      if loop.time() >= deadline:
        raise TimeoutError(f"BioShake did not report home after {command}")
      await asyncio.sleep(0.2)

  async def _home(self) -> None:
    """Move to home if needed and verify the position."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    async with self._motion_lock:
      if await self.request_shake_state() != "home":
        await self._move_to_home("shakeGoHome", timeout=8)

  async def _resolve_ramp_time(self, seconds: Optional[Union[int, float]], label: str) -> int:
    """Validate a ramp time against the limits reported by this instrument."""
    minimum, maximum = await self.request_shake_ramp_limits()
    if seconds is None:
      return minimum
    if (
      isinstance(seconds, bool)
      or not isinstance(seconds, (int, float))
      or not minimum <= seconds <= maximum
      or int(seconds) != seconds
    ):
      raise ValueError(f"{label} must be a whole number between {minimum} and {maximum} seconds.")
    return int(seconds)

  async def setup(self, skip_home: bool = False):
    """
    Args:
      skip_home: If True, skip the reset and home steps during setup.
    """
    if self.model == "BioShake5000Elm":
      logger.warning("BioShake 5000 elm needs hardware verification; please report a verified run.")
    await self.io.setup()
    try:
      if not skip_home and self.supports_shaking:
        await self.reset()
        await asyncio.sleep(4)
        await self._home()
    except BaseException:
      try:
        await self.io.stop()
      except Exception:
        logger.exception("Could not close BioShake serial port after setup failed")
      raise
    logger.info("[BioShake %s] connected", self.port)

  async def stop(self):
    await self.io.stop()
    logger.info("[BioShake %s] disconnected", self.port)

  async def reset(self):
    """Reset the instrument and wait for its initialization message."""
    async with self._motion_lock, self._serial_lock:
      await self.io.reset_input_buffer()
      await self.io.reset_output_buffer()
      await self.io.write(b"resetDevice\r")

      loop = asyncio.get_running_loop()
      deadline = loop.time() + 30
      while (remaining := deadline - loop.time()) > 0:
        with self.io.temporary_timeout(min(2, remaining)):
          response = await self.io.readline()
        decoded = response.decode("ascii", errors="ignore").strip()
        if (
          "Initialization complete" in decoded or "Initialization successfully completed" in decoded
        ):
          return
      raise TimeoutError("Reset did not complete in time")

  def _event_data(self, **values: object) -> dict[str, Any]:
    """Snapshot the shaker and its directly loaded plate, if present."""
    if not is_event_bus_active():
      return {}
    data = {"device": resource_reference(self), **values}
    if self.resource is not None:
      data["resources"] = [resource_reference(self.resource)]
    return data

  async def home(self):
    """Move the shaker to home and verify that it has arrived."""
    with event_operation("shaker.home", **self._event_data()):
      await self._home()

  async def _start_shaking(self, speed: float, acceleration: Optional[Union[int, float]]) -> None:
    """Configure the shaking speed and ramp, then start the motor."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    if isinstance(speed, float):
      if not speed.is_integer():
        raise ValueError(f"Speed must be a whole number, not {speed}")
      speed = int(speed)
    if not isinstance(speed, int):
      raise TypeError(
        f"Speed must be an integer or a whole number float, not {type(speed).__name__}"
      )

    async with self._motion_lock:
      min_speed, max_speed = await self.request_shake_speed_limits_rpm()

      if not (min_speed <= speed <= max_speed):
        raise ValueError(
          f"Speed {speed} RPM is out of range. Allowed range is {min_speed}-{max_speed} RPM"
        )

      ramp = await self._resolve_ramp_time(acceleration, "Acceleration")
      await self._expect_ok(f"setShakeTargetSpeed{speed}")
      await self._expect_ok(f"setShakeAcceleration{ramp}")
      await self._expect_ok("shakeOn", timeout=ramp + 3)
      logger.info("[BioShake %s] started shaking: speed=%d, accel=%d", self.port, speed, ramp)

  async def _stop_shaking(self, deceleration: Optional[Union[int, float]]) -> None:
    """Stop the motor and verify home."""
    async with self._motion_lock:
      if await self.request_shake_state() == "home":
        return
      ramp = await self._resolve_ramp_time(deceleration, "Deceleration")
      await self._expect_ok(f"setShakeAcceleration{ramp}")
      await self._move_to_home("shakeOff", timeout=ramp + 8)
      logger.info("[BioShake %s] stopped shaking at home", self.port)

  async def shake(self, speed: float, duration: float):
    """Shake at a speed in rpm for a duration in seconds, then stop at home."""
    with event_operation("shaker.shake", **self._event_data(speed_rpm=speed, duration=duration)):
      if not math.isfinite(duration) or duration < 0:
        raise ValueError("Shake duration must be finite and non-negative.")
      await self._start_shaking(speed, acceleration=None)
      try:
        await asyncio.sleep(duration)
      finally:
        await self._stop_shaking(deceleration=None)

  async def start_shaking(self, speed: float, acceleration: Optional[Union[int, float]] = None):
    """Start shaking at a speed in rpm using the minimum ramp time if omitted."""
    with event_operation("shaker.shake", **self._event_data(speed_rpm=speed)):
      await self._start_shaking(speed, acceleration)

  async def stop_shaking(self, deceleration: Optional[Union[int, float]] = None):
    """Stop shaking and wait for home using the minimum ramp time if omitted."""
    with event_operation("shaker.stop_shaking", **self._event_data()):
      await self._stop_shaking(deceleration)

  async def _set_elm_state(self, target: Literal["locked", "unlocked"], command: str) -> None:
    """Move the ELM while homed and confirm its reported position."""
    async with self._motion_lock:
      state = await self.request_elm_state()
      if state == "error":
        raise RuntimeError("BioShake reported an ELM fault.")
      if await self.request_shake_state() != "home":
        raise RuntimeError("The BioShake must be at home before operating the ELM.")
      if state == target:
        return
      await self._expect_ok(command, timeout=4)
      if await self.request_elm_state() != target:
        raise RuntimeError(f"BioShake ELM did not reach the {target} position.")
      logger.info("[BioShake %s] ELM %s", self.port, target)

  async def lock_plate(self):
    """Close the edge lock and confirm the locked position."""
    with event_operation("shaker.lock_plate", **self._event_data()):
      await self._set_elm_state("locked", "setElmLockPos")

  async def unlock_plate(self):
    """Open the edge lock at home and confirm the unlocked position."""
    with event_operation("shaker.unlock_plate", **self._event_data()):
      await self._set_elm_state("unlocked", "setElmUnlockPos")

  async def set_temperature(self, temperature: float):
    if not self.supports_temperature_control:
      raise RuntimeError("This BioShake device does not support temperature control.")
    min_temp = int(await self._request_number("getTempMin"))
    max_temp = int(await self._request_number("getTempMax"))

    if not (min_temp <= temperature <= max_temp):
      raise ValueError(
        f"Temperature {temperature} C is out of range. Allowed range is {min_temp}-{max_temp} C."
      )

    temperature_tenths = temperature * 10

    if isinstance(temperature_tenths, float):
      if not temperature_tenths.is_integer():
        raise ValueError(f"Temperature must be a whole number in 1/10 C, not {temperature_tenths}")
      temperature_tenths = int(temperature_tenths)

    logger.info("[BioShake %s] setting temperature to %.1f C", self.port, temperature)
    await self.send_command(cmd=f"setTempTarget{temperature_tenths}", delay=0.2)
    await self.send_command(cmd="tempOn", delay=0.2)

  async def request_current_temperature(self) -> float:
    if not self.supports_temperature_control:
      raise RuntimeError("This BioShake device does not support temperature control.")
    temp = await self._request_number("getTempActual")
    logger.info("[BioShake %s] read temperature: actual=%.1f C", self.port, temp)
    return temp

  async def deactivate(self):
    logger.info("[BioShake %s] deactivating temperature", self.port)
    await self.send_command(cmd="tempOff", delay=0.2)


# -- Factory functions for specific models --


def BioShake3000(name: str, port: str) -> BioShake:
  """BioShake 3000 - shaking 200-3000 rpm, no ELM, no heating."""
  return BioShake(
    name=name,
    port=port,
    size_x=142,  # from spec
    size_y=99,  # from spec
    size_z=60.67,  # from spec
    child_location=Coordinate(7.12, 6.76, 51.75),  # from spec
    pedestal_size_z=0,
    supports_shaking=True,
    model=BioShake3000.__name__,
  )


def BioShake3000Elm(name: str, port: str) -> BioShake:
  """BioShake 3000 elm - shaking 200-3000 rpm, ELM, no heating."""
  return BioShake(
    name=name,
    port=port,
    size_x=142,  # from spec
    size_y=99,  # from spec
    size_z=55.35,  # from spec
    child_location=Coordinate(7.12, 6.76, 48.20),  # from spec
    pedestal_size_z=0,
    supports_shaking=True,
    supports_locking=True,
    model=BioShake3000Elm.__name__,
  )


def BioShake3000ElmDWP(name: str, port: str) -> BioShake:
  """BioShake 3000 elm DWP - shaking 200-3000 rpm, ELM, no heating."""
  return BioShake(
    name=name,
    port=port,
    size_x=142,  # from spec
    size_y=99,  # from spec
    size_z=55.35,  # from spec
    child_location=Coordinate(7.12, 6.76, 48.20),  # from spec
    pedestal_size_z=0,
    supports_shaking=True,
    supports_locking=True,
    model=BioShake3000ElmDWP.__name__,
  )


def BioShakeD30Elm(name: str, port: str) -> BioShake:
  """BioShake D30 elm - shaking 200-2000 rpm, ELM, no heating."""
  raise NotImplementedError("BioShakeD30Elm is missing resource definition.")


def BioShake5000Elm(name: str, port: str) -> BioShake:
  """BioShake 5000 elm (2016-0022), with plate locking and no heating.

  The plate-seat geometry follows the shared 3000 elm / 5000 elm assembly in the
  QInstruments integration drawing. Dimensions exclude feet and mounting hardware.
  https://www.qinstruments.com/fileadmin/Article/MANUALS/Integration-manual-en.pdf#page=22
  """
  return BioShake(
    name=name,
    port=port,
    size_x=142,  # from spec
    size_y=99,  # from spec
    size_z=55.35,  # from spec, including locking pins
    child_location=Coordinate(7.12, 6.76, 48.20),  # from shared ELM assembly
    pedestal_size_z=0,
    supports_shaking=True,
    supports_locking=True,
    model=BioShake5000Elm.__name__,
  )


def BioShake3000T(name: str, port: str) -> BioShake:
  """BioShake 3000-T - shaking 200-3000 rpm, no ELM, heating."""
  raise NotImplementedError("BioShake3000T is missing resource definition.")


def BioShake3000TElm(name: str, port: str) -> BioShake:
  """BioShake 3000-T elm - shaking 200-3000 rpm, ELM, heating."""
  raise NotImplementedError("BioShake3000TElm is missing resource definition.")


def BioShakeD30TElm(name: str, port: str) -> BioShake:
  """BioShake D30-T elm - shaking 200-2000 rpm, ELM, heating."""
  raise NotImplementedError("BioShakeD30TElm is missing resource definition.")


def BioShakeQ1(name: str, port: str) -> BioShake:
  """BioShake Q1 - shaking 200-3000 rpm, ELM, heating, active cooling.

  Dimensions defined with microplate adapter #2016-1024 (flat bottom standard).
  """
  return BioShake(
    name=name,
    port=port,
    size_x=142,  # from spec
    size_y=99,  # from spec
    size_z=97.30,  # from spec
    child_location=Coordinate(7.12, 6.76, 90.50),  # from spec
    pedestal_size_z=0,
    supports_shaking=True,
    supports_locking=True,
    supports_temperature_control=True,
    supports_active_cooling=True,
    model=BioShakeQ1.__name__,
  )


def BioShakeQ2(name: str, port: str) -> BioShake:
  """BioShake Q2 - shaking 200-3000 rpm, ELM, heating, active cooling."""
  raise NotImplementedError("BioShakeQ2 is missing resource definition.")


def Heatplate(name: str, port: str) -> BioShake:
  """Heatplate - no shaking, heating only."""
  raise NotImplementedError("Heatplate is missing resource definition.")


def ColdPlate(name: str, port: str) -> BioShake:
  """ColdPlate - no shaking, heating, active cooling."""
  raise NotImplementedError("ColdPlate is missing resource definition.")
