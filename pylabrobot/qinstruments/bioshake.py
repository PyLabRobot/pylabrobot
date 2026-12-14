import asyncio
import logging
import math
from typing import Literal, Optional, Union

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

  async def send_command(self, cmd: str, delay: float = 0.5, timeout: float = 2):
    try:
      await self.io.reset_input_buffer()
      await self.io.reset_output_buffer()

      await self.io.write((cmd + "\r").encode("ascii"))
      await asyncio.sleep(delay)

      try:
        response = await asyncio.wait_for(self.io.readline(), timeout=timeout)
      except asyncio.TimeoutError:
        raise RuntimeError(f"Timed out waiting for response to '{cmd}'")

      decoded = response.decode("ascii", errors="ignore").strip()

      if not decoded:
        raise RuntimeError(f"No response for '{cmd}'")

      if decoded.startswith("e"):
        logger.error("[BioShake %s] error for '%s': '%s'", self.port, cmd, decoded)
        raise RuntimeError(f"Device returned error for '{cmd}': '{decoded}'")

      if decoded.startswith("u ->"):
        raise NotImplementedError(f"'{cmd}' not supported: '{decoded}'")

      if decoded.lower().startswith("ok"):
        return None

      return decoded

    except Exception as e:
      raise RuntimeError(f"Unexpected error while sending '{cmd}': {type(e).__name__}: {e}") from e

  async def _request_number(self, command: str) -> float:
    """Read a finite numeric value from the device."""
    response = await self.send_command(command, delay=0.2)
    try:
      value = float(response)
    except (TypeError, ValueError) as exc:
      raise RuntimeError(f"Unexpected BioShake reply to {command}: {response!r}") from exc
    if not math.isfinite(value):
      raise RuntimeError(f"Unexpected BioShake reply to {command}: {response!r}")
    return value

  async def request_shake_state(self) -> ShakeState:
    """Read the shaker's motion and home state."""
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    response = await self.send_command("getShakeState", delay=0.2)
    if response not in _SHAKE_STATES:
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
    if response not in _ELM_STATES:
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

  async def setup(self, skip_home: bool = False):
    """
    Args:
      skip_home: If True, skip the reset and home steps during setup.
    """
    if self.model == "BioShake5000Elm":
      logger.warning("BioShake 5000 elm needs hardware verification; please report a verified run.")
    await self.io.setup()
    if not skip_home and self.supports_shaking:
      await self.reset()
      await asyncio.sleep(4)
      await self.home()
    logger.info("[BioShake %s] connected", self.port)

  async def stop(self):
    await self.io.stop()
    logger.info("[BioShake %s] disconnected", self.port)

  async def reset(self):
    await self.io.reset_input_buffer()
    await self.io.reset_output_buffer()

    await self.io.write(("resetDevice\r").encode("ascii"))

    start = asyncio.get_event_loop().time()
    max_seconds = 30

    while True:
      if asyncio.get_event_loop().time() - start > max_seconds:
        raise TimeoutError("Reset did not complete in time")

      try:
        response = await asyncio.wait_for(self.io.readline(), timeout=2)
        decoded = response.decode("ascii", errors="ignore").strip()
        await asyncio.sleep(0.1)

        if len(decoded) > 0:
          if (
            "Initialization complete" in decoded
            or "Initialization successfully completed" in decoded
          ):
            break

      except asyncio.TimeoutError:
        continue

  async def home(self):
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    await self.send_command(cmd="shakeGoHome", delay=5)

  async def shake(self, speed: float, duration: float):
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    await self.start_shaking(speed=speed)
    await asyncio.sleep(duration)
    await self.stop_shaking()

  async def start_shaking(self, speed: float, acceleration: Union[int, float] = 0):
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

    min_speed = int(float(await self.send_command(cmd="getShakeMinRpm", delay=0.2)))
    max_speed = int(float(await self.send_command(cmd="getShakeMaxRpm", delay=0.2)))

    if not (min_speed <= speed <= max_speed):
      raise ValueError(
        f"Speed {speed} RPM is out of range. Allowed range is {min_speed}-{max_speed} RPM"
      )

    await self.send_command(cmd=f"setShakeTargetSpeed{speed}")

    if isinstance(acceleration, float):
      if not acceleration.is_integer():
        raise ValueError(f"Acceleration must be a whole number, not {acceleration}")
      acceleration = int(acceleration)
    if not isinstance(acceleration, int):
      raise TypeError(
        f"Acceleration must be an integer or a whole number float, not {type(acceleration).__name__}"
      )

    min_accel = int(float(await self.send_command(cmd="getShakeAccelerationMin", delay=0.2)))
    max_accel = int(float(await self.send_command(cmd="getShakeAccelerationMax", delay=0.2)))

    if not (min_accel <= acceleration <= max_accel):
      raise ValueError(
        f"Acceleration {acceleration} seconds is out of range. "
        f"Allowed range is {min_accel}-{max_accel} seconds"
      )

    await self.send_command(cmd=f"setShakeAcceleration{acceleration}", delay=0.2)
    logger.info("[BioShake %s] start shaking: speed=%d, accel=%d", self.port, speed, acceleration)
    await self.send_command(cmd="shakeOn", delay=0.2)

  async def stop_shaking(self, deceleration: Union[int, float] = 0):
    if not self.supports_shaking:
      raise RuntimeError("This BioShake device does not support shaking.")
    if isinstance(deceleration, float):
      if not deceleration.is_integer():
        raise ValueError(f"Deceleration must be a whole number, not {deceleration}")
      deceleration = int(deceleration)
    if not isinstance(deceleration, int):
      raise TypeError(
        f"Deceleration must be an integer or a whole number float, "
        f"not {type(deceleration).__name__}"
      )

    min_decel = int(float(await self.send_command(cmd="getShakeAccelerationMin", delay=0.2)))
    max_decel = int(float(await self.send_command(cmd="getShakeAccelerationMax", delay=0.2)))

    if not (min_decel <= deceleration <= max_decel):
      raise ValueError(
        f"Deceleration {deceleration} seconds is out of range. "
        f"Allowed range is {min_decel}-{max_decel} seconds"
      )

    await self.send_command(cmd=f"setShakeAcceleration{deceleration}", delay=0.2)
    logger.info("[BioShake %s] stop shaking (decel=%d)", self.port, deceleration)
    await self.send_command(cmd="shakeOff", delay=0.2)

    # The firmware needs the motor to fully decelerate before ELM can operate.
    await asyncio.sleep(3)

  async def lock_plate(self):
    if not self.supports_locking:
      raise RuntimeError("This BioShake device does not have an ELM and cannot lock plates.")
    logger.info("[BioShake %s] lock plate", self.port)
    await self.send_command(cmd="setElmLockPos", delay=0.3)

  async def unlock_plate(self):
    if not self.supports_locking:
      raise RuntimeError("This BioShake device does not have an ELM and cannot lock plates.")
    logger.info("[BioShake %s] unlock plate", self.port)
    await self.send_command(cmd="setElmUnlockPos", delay=0.3)

  async def set_temperature(self, temperature: float):
    if not self.supports_temperature_control:
      raise RuntimeError("This BioShake device does not support temperature control.")
    min_temp = int(float(await self.send_command(cmd="getTempMin", delay=0.2)))
    max_temp = int(float(await self.send_command(cmd="getTempMax", delay=0.2)))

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
    response = await self.send_command(cmd="getTempActual", delay=0.2)
    temp = float(response)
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
