"""A simulated Mantis: the driver with no device behind it, answering from its configuration."""

import asyncio
import dataclasses
import logging
from typing import Dict, List, Literal, Optional, Set, Tuple

from pylabrobot.io.ftdi import FTDI
from pylabrobot.resources.formulatrix.mantis_chips import MantisChip

from .arm_kinematics import compute_device_position, compute_device_rate
from .configuration import (
  RECORDING_MANTIS_V3,
  RECORDING_MANTIS_V4,
  DeviceConfiguration,
  compute_generation,
  configuration_from_json,
  read_configuration,
)
from .errors import MantisConfigurationError, MantisMotionError, MantisTimeoutError
from .features.arm import (
  ARM_MOTORS,
  MOTOR_HOMED,
  Z_HOMING_ACCELERATION,
  Z_HOMING_SPEED,
  Z_MOTOR,
  Arm,
  MantisArmConfiguration,
)
from .features.carousel import MantisCarousel
from .features.drop_sensor import DropSensor
from .features.led_bar import LedBar
from .features.plate_clamp import CLAMPING_DONE, UNCLAMPING_DONE, PlateClamp
from .features.pump import PressureController, Pump
from .features.rfid import Rfid
from .framing import ABSOLUTE_POSITION_SENSOR_BOARD, LC3_BOARD, MOTION_BOARD, PRESSURE_BOARD
from .master import ABSOLUTE_ENCODER_MOTORS, MOTORS, SEQUENCER_QUEUE_SIZE, MantisDriver

logger = logging.getLogger(__name__)


class MantisSimulationPlateClamp(PlateClamp):
  """A plate clamp with no device behind it: each command sets the state it ends in, at once; a
  valve on a pressure-board output switches at once."""

  def __init__(
    self,
    *,
    driver: "MantisSimulationDriver",
    levels: Optional[Dict[int, Tuple[float, int]]] = None,
    auxiliary_output: Optional[int] = None,
    pump: Optional[Pump] = None,
  ):
    """
    Args:
      driver: the simulated driver.
      levels: the declared lock levels, as for ``PlateClamp``.
      auxiliary_output: the declared valve output, as for ``PlateClamp``.
      pump: the simulated pump, with ``auxiliary_output`` only.
    """
    super().__init__(driver=driver, levels=levels, auxiliary_output=auxiliary_output, pump=pump)
    self._state = 0  # idle, as after power-on
    self._locked = False  # the valve off

  async def _unchecked_fw_do_plate_unclamping(self) -> None:
    """Set the state to unclamping done."""
    self._state = UNCLAMPING_DONE

  async def _unchecked_fw_do_plate_clamping(self, *, pwm: float, timeout_ms: int) -> None:
    """Set the state to clamping done."""
    self._state = CLAMPING_DONE

  async def request_state(self, *, attempts: int = 3) -> int:
    """The simulated state; refused for a valve on a pressure-board output, as for ``PlateClamp``."""
    if self.auxiliary_output is not None:
      return await super().request_state(attempts=attempts)
    return self._state

  async def _unchecked_fw_set_auxiliary_output(self, *, on: bool) -> None:
    """Switch the simulated valve."""
    self._locked = on

  async def _request_auxiliary_output(self, *, attempts: int = 3) -> bool:
    """Whether the simulated valve is switched on."""
    return self._locked


class MantisSimulationPump(Pump):
  """A pump with no device behind it, answering from the declared configuration.

  Off, its controllers disabled, every line at 0, with the recorded sensor calibration; a controller
  enabled reads settled at once.
  """

  def __init__(self, *, driver: "MantisSimulationDriver"):
    """Start with the simulated air pump off."""
    super().__init__(driver=driver)
    self._on = False
    self._enabled: Dict[PressureController, bool] = {}

  async def _unchecked_fw_set_pump_on(self, *, on: bool) -> None:
    """Set the simulated pump's control state at once."""
    self._on = on

  async def _unchecked_fw_set_controller_enabled(
    self, *, controller: PressureController, enabled: bool
  ) -> None:
    """Set the simulated controller's state at once."""
    self._get_controller_index(controller=controller)
    self._enabled[controller] = enabled

  async def _unchecked_fw_set_target_pressure(
    self, *, controller: PressureController, pressure: float
  ) -> None:
    """Set nothing: no line holds pressure."""
    self._get_controller_index(controller=controller)

  async def _unchecked_fw_set_proportional_valve(
    self, *, controller: PressureController, value: int
  ) -> None:
    """Set nothing: no line holds pressure."""
    self._get_controller_index(controller=controller)

  async def _unchecked_fw_set_solenoid_valve(
    self, *, controller: PressureController, value: int
  ) -> None:
    """Set nothing: no line holds pressure."""
    self._get_controller_index(controller=controller)

  async def _unchecked_fw_set_feedback_sensor_parameters(
    self, *, controller: PressureController, scale: float, offset: float
  ) -> None:
    """Store nothing: the simulated calibration is the one in the configuration."""
    self._get_controller_index(controller=controller)

  async def _sleep(self, *, seconds: float) -> None:
    """Return at once."""

  async def measure_pressure(self, *, controller: PressureController) -> float:
    """0: no line holds pressure."""
    self._get_controller_index(controller=controller)
    return 0.0

  async def request_feedback_sensor_parameters(
    self, *, controller: PressureController
  ) -> Tuple[float, float]:
    """The recorded calibration, as setup read it.

    Raises:
      MantisConfigurationError: if the generation's recording holds none for ``controller``.
    """
    self._get_controller_index(controller=controller)
    parameters = self._driver.configuration.feedback_sensor_parameters.get(controller)
    if parameters is None:
      raise MantisConfigurationError(
        f"{self._driver.name}: no feedback_sensor_parameters recorded for the {controller} "
        "controller"
      )
    return parameters

  async def request_controller_status(self, *, controller: PressureController) -> int:
    """1, settled, if the simulated controller is enabled; else 0, off."""
    self._get_controller_index(controller=controller)
    return 1 if self._enabled.get(controller, False) else 0

  async def request_controller_enabled(self, *, controller: PressureController) -> bool:
    """The simulated controller's state, as last set; disabled until then."""
    self._get_controller_index(controller=controller)
    return self._enabled.get(controller, False)

  async def request_pump_on(self) -> bool:
    """The simulated pump's control state."""
    return self._on

  async def _request_calibration(self) -> Dict[PressureController, Tuple[float, float]]:
    """The generation's recording's calibration; none recorded is none."""
    generation = self._driver.configuration.generation
    path = RECORDING_MANTIS_V4 if generation == "v4" else RECORDING_MANTIS_V3
    recorded = read_configuration(path=path)["device"].get("feedback_sensor_parameters", {})
    return {
      controller: (float(scale), float(offset)) for controller, (scale, offset) in recorded.items()
    }


class MantisSimulationRfid(Rfid):
  """An RFID reader with no device behind it: every slot reads empty."""

  async def _unchecked_fw_write_ppi(self, *, start_address: int, values: List[int]) -> None:
    """Select nothing: there is no multiplexer."""

  async def _read_tag(self) -> Optional[bytes]:
    """No tag: every slot is empty."""
    return None


class MantisSimulationLedBar(LedBar):
  """An LED bar with no device behind it: every command is taken, and no hold is waited."""

  async def _unchecked_fw_stop_animator(self) -> None:
    """Send nothing."""

  async def _unchecked_fw_start_animator(self, *, lowest_index: int, highest_index: int) -> None:
    """Send nothing."""

  async def _unchecked_fw_set_rgb_led(self, *, colors: List[int]) -> None:
    """Send nothing."""

  async def _sleep(self, *, seconds: float) -> None:
    """Return at once: a simulated bar has nothing to show."""


class MantisSimulationDropSensor(DropSensor):
  """A drop sensor with no device behind it: enabling sends nothing, and each read of the count
  finds one drop more, so a simulated drop-detection prime sees a drop every cycle."""

  async def _unchecked_fw_enable_drop_detection(self) -> None:
    """Send nothing."""

  def _get_drop_count(self) -> int:
    """One drop more than at the last read."""
    self._drop_count += 1
    return self._drop_count


class MantisSimulationArm(Arm):
  """An arm with no device behind it: each command sets where its motors are, at once.

  It stands at idle, as a parked arm does, and its absolute encoders read where it stands, so it
  needs no encoder correction. Until declared, the controller holds every motor at 0, as after
  power-on. Without a declared ``arm`` block its offsets are 0. A v3 arm's retract seats it
  against its stop: it reads a following error until its faults are cleared.
  """

  def __init__(self, *, driver: "MantisSimulationDriver", configuration: MantisArmConfiguration):
    """
    Args:
      driver: the simulated driver.
      configuration: as for ``Arm``; without offsets each takes 0.
    """
    if configuration.offsets is None:
      configuration = dataclasses.replace(
        configuration, offsets={motor: 0.0 for motor in ARM_MOTORS}
      )
    super().__init__(driver=driver, configuration=configuration)
    self._positions: Dict[int, float] = {0: 0.0, 1: 0.0, Z_MOTOR: 0.0}
    self._absolute_positions: Dict[int, float] = self._get_idle_targets()
    self._statuses: Dict[int, int] = {0: 0, 1: 0, Z_MOTOR: 0}
    self._homed: Set[int] = set()
    # Each motor's following-error check (enabled, maximum) once set; power-on's until then.
    self._following_errors: Dict[int, Tuple[bool, float]] = {}

  def _check_calibrated(self) -> None:
    """Pass: a simulated arm needs only its offsets, which it always has."""

  async def _check_chip_slot_tag(
    self,
    *,
    slot: int,
    action: Literal["pick_up_chip", "place_chip"],
    carousel: Optional[MantisCarousel] = None,
  ) -> None:
    """Check a chip slot against the device's chip spots instead of its tag: a pick-up needs a
    ``MantisChip`` there, a placement none. The chip on the head counts as out of its spot.

    Without chip spots (a driver used without its device), nothing is checked. An LC3 is not
    simulated, so ``carousel`` is always None.
    """
    if self._chip_spots is None:
      logger.info(
        "[%s] simulated: no chip spots, so chip slot %d is not checked for %s",
        self._driver.name,
        slot,
        action,
      )
      return
    chip_spot = self._chip_spots.get(slot)
    chip = chip_spot.resource if chip_spot is not None else None
    held = isinstance(chip, MantisChip) and self._current_chip != slot
    if action == "pick_up_chip" and not held:
      raise MantisMotionError(
        f"{self._driver.name}: chip slot {slot} holds no chip in the model; nothing moves"
      )
    if action == "place_chip" and held:
      raise MantisMotionError(
        f"{self._driver.name}: chip slot {slot} already holds chip "
        f"{chip.name if chip is not None else ''} in the model; nothing moves"
      )

  def _set_position(self, *, motor: int, position: float) -> None:
    """Move a motor: the controller holds it there, and an arm motor's encoder reads it."""
    self._positions[motor] = position
    if motor in ARM_MOTORS:
      self._absolute_positions[motor] = position

  def _play_move(self, *, targets: List[Tuple[float, float, float]]) -> None:
    """Play a queued move: each motor with a speed moves to its position."""
    for motor, (position, speed, _) in enumerate(targets):
      if speed != 0:
        self._set_position(motor=motor, position=position)

  async def _unchecked_fw_clear_motor_faults(self, *, motor: int) -> None:
    """Clear the motor's following error, keeping its homed bit."""
    self._statuses[motor] = MOTOR_HOMED if motor in self._homed else 0

  async def _unchecked_fw_set_motor_open_loop(self, *, motor: int, open_loop: bool) -> None:
    """Change nothing: a simulated motor holds either way."""

  async def _unchecked_fw_home(
    self,
    *,
    motor: int,
    method: int,
    positive_edge: bool,
    positive_direction: bool,
    slow_speed: float,
    fast_speed: float,
    acceleration: float,
  ) -> None:
    """Put the motor on its flag, at 0, homed."""
    self._set_position(motor=motor, position=0.0)
    self._homed.add(motor)
    self._statuses[motor] = MOTOR_HOMED

  async def _unchecked_fw_move_absolute(
    self, *, motor: int, position: float, speed: float, acceleration: float
  ) -> int:
    """Move the motor there at once; answer no error. A v3 arm's retract seats it: a following
    error while moving."""
    self._set_position(motor=motor, position=position)
    v3_arm_configuration = self.configuration.v3_arm_configuration
    if (
      motor in ARM_MOTORS
      and v3_arm_configuration is not None
      and position == compute_device_position(motor=motor, position=v3_arm_configuration.retract)
    ):
      self._statuses[motor] |= 0x100
    return 0

  async def _unchecked_fw_stop(self, *, motor: int, deceleration: float) -> None:
    """Stop nothing: a simulated motor is never moving."""

  async def _unchecked_fw_set_motor_position(self, *, motor: int, position: float) -> None:
    """Hold the motor there; it does not move."""
    self._positions[motor] = position

  async def _unchecked_fw_set_following_error_configuration(
    self, *, motor: int, enabled: bool, maximum: float
  ) -> None:
    """Hold the check as set; a simulated motor never slips."""
    self._following_errors[motor] = (enabled, maximum)

  async def _unchecked_fw_set_encoder_position(self, *, motor: int, position: float) -> None:
    """Set nothing: the controller's position is the one simulated."""

  async def _request_absolute_device_position(self, *, motor: int) -> float:
    """Where the simulated arm motor stands, in device units; refused on a v3, as for ``Arm``."""
    if self._get_generation() == "v4":
      return self._absolute_positions[motor]
    return await super()._request_absolute_device_position(motor=motor)

  async def _home_z(
    self, *, speed: float = Z_HOMING_SPEED, acceleration: float = Z_HOMING_ACCELERATION
  ) -> None:
    """Home Z at once: no motor slips, and no event is waited for.

    Args:
      speed: the fast search, mm/s, as for ``Arm``.
      acceleration: mm/s², as for ``Arm``.
    """
    fast_speed = compute_device_rate(motor=Z_MOTOR, rate=speed)
    await self._unchecked_fw_home(
      motor=Z_MOTOR,
      method=0,
      positive_edge=True,
      positive_direction=False,
      slow_speed=fast_speed / 10,
      fast_speed=fast_speed,
      acceleration=compute_device_rate(motor=Z_MOTOR, rate=acceleration),
    )


class MantisSimulationDriver(MantisDriver):
  """A Mantis driver with no device behind it.

  Nothing reaches a wire. The configuration comes from ``declared_configuration_json``, and the
  reads answer from it; a board it leaves ``None`` does not answer. The plate clamp's state changes
  at once, every RFID slot reads empty, the LED bar takes every command and holds nothing, and the
  drop sensor sees a drop at every read. The motors read idle at 0, as after power-on, and every
  awaited event comes at once. The device name and the motor reads the configuration does not hold
  are not simulated.

  The sequencer holds ``SEQUENCER_QUEUE_SIZE`` items, stopped and empty after setup; started, it
  plays each item at once. Stop and abort keep what is queued, as on a v4; only a clear drops it.
  The arm (``MantisSimulationArm``) moves at once; its motors read where it stands.
  """

  def __init__(
    self,
    declared_configuration_json: str,
    name: str = "Mantis",
    *,
    oem_config_directory: Optional[str] = None,
    show_actions: bool = True,
  ):
    """
    Args:
      declared_configuration_json: a file ``save_configuration`` wrote; the simulated device's
        configuration.
      name: the device name, heading its log messages.
      oem_config_directory: a unit's vendor ``Data/Device/Configs`` folder, as for a device.
      show_actions: whether the LED bar shows each action, as for a device.
    """
    super().__init__(
      name=name,
      declared_configuration_json=declared_configuration_json,
      oem_config_directory=oem_config_directory,
      show_actions=show_actions,
    )
    self._queued_items: List[int] = []
    self._simulated_motor_limits: Dict[int, Tuple[float, float]] = {}
    self._queued_moves: Dict[int, List[Tuple[float, float, float]]] = {}
    self._sequencer_started = False

  def _build_io(self, *, device_id: Optional[str], ftdi_library: Optional[str]) -> FTDI:
    """Build no link."""
    return None  # type: ignore[return-value]  # no link: nothing reaches a wire

  def _build_rfid_io(
    self, *, device_id: Optional[str], ftdi_library: Optional[str]
  ) -> Optional[FTDI]:
    """Build no link."""
    return None

  async def _send_command(
    self,
    *,
    board: int,
    command: int,
    payload: bytes = b"",
    timeout: Optional[float] = None,
    attempts: int = 1,
  ) -> bytes:
    """Raise: a simulated Mantis sends nothing."""
    raise NotImplementedError(f"{self.name}: a simulated Mantis sends nothing")

  async def request_firmware_version(self, *, board: int = MOTION_BOARD) -> str:
    """The declared firmware version of a board.

    Raises:
      MantisTimeoutError: if the configuration leaves the board ``None``.
    """
    self._check_index(
      name="board",
      value=board,
      allowed=(MOTION_BOARD, PRESSURE_BOARD, ABSOLUTE_POSITION_SENSOR_BOARD, LC3_BOARD),
    )
    version = self.configuration.firmware_versions.get(board)
    if version is None:
      raise MantisTimeoutError(f"{self.name}: board {board} does not answer")
    return version

  async def request_name(self) -> str:
    """Raise: the name is not part of the configuration."""
    raise NotImplementedError(f"{self.name}: the device name is not simulated")

  async def request_motor_limits(self, *, motor: int) -> Tuple[float, float]:
    """A motor's (lower, upper) limit as its generation's recording holds it."""
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    if motor not in self._simulated_motor_limits:
      raise MantisTimeoutError(f"{self.name}: no motor {motor} limits are recorded to answer with")
    return self._simulated_motor_limits[motor]

  async def request_motor_currents(self, *, motor: int) -> Tuple[float, float, float]:
    """Raise: the currents are not part of the configuration."""
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    raise NotImplementedError(f"{self.name}: the motor currents are not simulated")

  async def request_motor_configuration(
    self, *, motor: int
  ) -> Tuple[int, float, float, float, int, int]:
    """Raise: a motor's configuration is not part of the device configuration."""
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    raise NotImplementedError(f"{self.name}: the motor configuration is not simulated")

  async def request_motor_status(self, *, motor: int) -> int:
    """The simulated arm's status word for the motor; 0, idle, without one."""
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    if isinstance(self.arm, MantisSimulationArm):
      return self.arm._statuses[motor]
    return 0

  async def request_motor_position(self, *, motor: int) -> float:
    """Where the simulated arm's controller holds the motor; 0 without one, as after power-on."""
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    if isinstance(self.arm, MantisSimulationArm):
      return self.arm._positions[motor]
    return 0.0

  async def request_following_error_configuration(self, *, motor: int) -> Tuple[bool, float]:
    """The simulated arm's following-error check for the motor, as last set or at power-on.

    Raises:
      NotImplementedError: without a simulated arm.
    """
    self._check_index(name="motor", value=motor, allowed=MOTORS)
    if not isinstance(self.arm, MantisSimulationArm):
      raise NotImplementedError(f"{self.name}: the following-error check is not simulated")
    if motor in self.arm._following_errors:
      return self.arm._following_errors[motor]
    # As captured at power-on: at most 4.0, but 100.0 for a v4's Z.
    if motor == Z_MOTOR and self.arm._get_generation() == "v4":
      return True, 100.0
    return True, 4.0

  async def request_encoder_position(self, *, motor: int) -> float:
    """Where the simulated arm's motor is: where its controller holds it; 0 without one, as after
    power-on."""
    return await self.request_motor_position(motor=motor)

  async def request_absolute_encoder_position(self, *, motor: int) -> float:
    """Raise: a raw reading means nothing without the unit's encoder correction."""
    self._check_index(name="motor", value=motor, allowed=ABSOLUTE_ENCODER_MOTORS)
    raise NotImplementedError(f"{self.name}: the absolute encoders are not simulated")

  async def _wait_for_event(self, *, waiter: "asyncio.Future[bytes]", timeout: float) -> bytes:
    """Return at once, with no payload: a simulated command is done when it returns.

    Args:
      waiter: as ``_expect_event`` registered it; it is dropped.
      timeout: unused.
    """
    self._event_waiters = [entry for entry in self._event_waiters if entry[3] is not waiter]
    waiter.cancel()
    return b""

  def _play_queued_items(self) -> None:
    """Play every queued item at once, if the sequencer is started; a move moves the arm."""
    if self._sequencer_started and self._queued_items:
      for item in self._queued_items:
        targets = self._queued_moves.pop(item, None)
        if targets is not None and isinstance(self.arm, MantisSimulationArm):
          self.arm._play_move(targets=targets)
      self._sequence_progress = self._last_drained_item = self._queued_items[-1]
      self._queued_items = []

  async def _unchecked_fw_clear_sequencer(self) -> int:
    """Empty the queue."""
    self._queued_items, self._queued_moves = [], {}
    return 0

  async def _unchecked_fw_start_sequencer(self) -> int:
    """Start the sequencer; it plays what is queued."""
    self._sequencer_started = True
    self._play_queued_items()
    return 0

  async def _unchecked_fw_stop_sequencer(self) -> int:
    """Stop the sequencer; what is queued stays."""
    self._sequencer_started = False
    return 0

  async def _unchecked_fw_abort_sequencer(self) -> int:
    """Stop the sequencer; what is queued stays."""
    self._sequencer_started = False
    return 0

  async def _unchecked_fw_queue_write_ppi(
    self, *, item: int, duration: int, start_address: int, values: List[int]
  ) -> Tuple[int, int]:
    """Queue the item unless the queue is full; started, play it. Writes nothing."""
    if len(self._queued_items) >= SEQUENCER_QUEUE_SIZE:
      return -1, 0
    self._queued_items.append(item)
    free = SEQUENCER_QUEUE_SIZE - len(self._queued_items)
    self._play_queued_items()
    return free, 0

  async def _unchecked_fw_queue_move_item(
    self, *, item: int, relative: bool, wait: bool, targets: List[Tuple[float, float, float]]
  ) -> Tuple[int, int]:
    """Queue the move unless the queue is full; started, play it."""
    if len(self._queued_items) >= SEQUENCER_QUEUE_SIZE:
      return -1, 0
    self._queued_items.append(item)
    self._queued_moves[item] = targets
    free = SEQUENCER_QUEUE_SIZE - len(self._queued_items)
    self._play_queued_items()
    return free, 0

  async def _wait_for_queue_item(self, *, item: int, timeout: float) -> None:
    """Return if ``item`` was the last played, with none left queued.

    Raises:
      MantisTimeoutError: at once otherwise: the sequencer is stopped or played a later item.
    """
    if self._last_drained_item != item:
      raise MantisTimeoutError(f"{self.name}: queue item {item} is not reported played last")

  async def _request_configuration(self) -> DeviceConfiguration:
    """The declared configuration's ``device`` block, a field it lacks filled as for the unit
    blocks; the generation from its boards, as a device's is."""
    declared = configuration_from_json(
      fields=read_configuration(path=self.declared_configuration_json or "")["device"]
    )
    generation = compute_generation(firmware_versions=declared.firmware_versions)
    values, _ = self._load_unit_values(generation=generation)
    configuration = configuration_from_json(fields=values["device"])
    configuration.generation = generation
    recording = RECORDING_MANTIS_V4 if generation == "v4" else RECORDING_MANTIS_V3
    # The declared file's limits, else the generation's recording's: the v3 recording holds none.
    limits = values["device"].get("motor_limits") or read_configuration(path=recording)[
      "device"
    ].get("motor_limits", {})
    self._simulated_motor_limits = {
      int(motor): (float(lower), float(upper)) for motor, (lower, upper) in limits.items()
    }
    return configuration

  def _discover_features(self, *, motor_limits: Dict[int, Tuple[float, float]]) -> None:
    """Build the features as a device would, simulated, and the RFID reader.

    Args:
      motor_limits: as for ``MantisDriver``.

    Raises:
      MantisConfigurationError: if a declared block is malformed.
    """
    super()._discover_features(motor_limits=motor_limits)
    if self.pump is not None and not isinstance(self.pump, MantisSimulationPump):
      self.pump = MantisSimulationPump(driver=self)
    if self.plate_clamp is not None and not isinstance(
      self.plate_clamp, MantisSimulationPlateClamp
    ):
      self.plate_clamp = MantisSimulationPlateClamp(
        driver=self,
        levels=self.plate_clamp.levels,
        auxiliary_output=self.plate_clamp.auxiliary_output,
        pump=self.pump if self.plate_clamp.auxiliary_output is not None else None,
      )
    if self.led_bar is not None and not isinstance(self.led_bar, MantisSimulationLedBar):
      self.led_bar = MantisSimulationLedBar(
        driver=self,
        number_of_leds=self.led_bar.number_of_leds,
        show_actions=self.led_bar.show_actions,
      )
    if self.drop_sensor is not None and not isinstance(
      self.drop_sensor, MantisSimulationDropSensor
    ):
      self.drop_sensor = MantisSimulationDropSensor(driver=self)
    if self.arm is not None and not isinstance(self.arm, MantisSimulationArm):
      self.arm = MantisSimulationArm(driver=self, configuration=self.arm.configuration)
    if self.rfid is None:
      rfid_block = self._unit_blocks.get("rfid")
      slot_to_antenna: Optional[Dict[int, int]] = None
      multiplexer_delay_raw = 0.0  # unused while slot_to_antenna is None: every read refuses
      if rfid_block is not None:
        try:
          slot_to_antenna = {
            int(slot): int(antenna) for slot, antenna in rfid_block["slot_to_antenna"].items()
          }
          multiplexer_delay_raw = float(rfid_block["multiplexer_delay_raw"])
        except (KeyError, TypeError, ValueError) as error:
          raise MantisConfigurationError(f"malformed rfid block: {error!r}") from error
      self.rfid = MantisSimulationRfid(
        driver=self, slot_to_antenna=slot_to_antenna, multiplexer_delay_raw=multiplexer_delay_raw
      )

  async def _discover_carousel(
    self, *, name: Literal["left_carousel", "right_carousel"]
  ) -> Optional[MantisCarousel]:
    """None: an LC3 is not simulated, so a declared carousel is logged and left out."""
    if name in self._unit_blocks:
      logger.info("[%s] simulated: the %s block is not simulated", self.name, name)
    return None

  async def _open(self) -> None:
    """Open nothing: there is no link. The sequencer is stopped and empty."""
    logger.info("[%s] simulated, from %s", self.name, self.declared_configuration_json)
    self._next_item, self._last_drained_item, self._sequence_progress = 1, None, None
    self._queued_items, self._queued_moves, self._sequencer_started = [], {}, False

  async def _close(self) -> None:
    """Close nothing: there is no link."""
