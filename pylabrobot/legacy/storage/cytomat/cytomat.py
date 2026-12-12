import asyncio
import logging
import math
import string
import time
import warnings
from typing import Dict, List, Literal, Optional, Union, cast

try:
  import serial

  HAS_SERIAL = True
except ImportError as e:
  HAS_SERIAL = False
  _SERIAL_IMPORT_ERROR = e

from pylabrobot.io.serial import Serial
from pylabrobot.legacy.storage.backend import IncubatorBackend
from pylabrobot.legacy.storage.cytomat.constants import (
  ActionRegister,
  ActionType,
  C10ErrorRegister,
  C10WarningRegister,
  CytomatActionResponse,
  CytomatIncupationResponse,
  CytomatType,
  ErrorRegister,
  LoadStatusAtProcessor,
  LoadStatusFrontOfGate,
  SensorRegister,
  SwapStationPosition,
  WarningRegister,
)
from pylabrobot.legacy.storage.cytomat.errors import (
  CytomatBusyError,
  CytomatCommandUnknownError,
  CytomatTelegramStructureError,
  c10_error_map,
  c10_error_register_map,
  error_map,
  error_register_map,
)
from pylabrobot.legacy.storage.cytomat.schemas import (
  ActionRegisterState,
  C10SensorStates,
  OverviewRegisterState,
  SensorStates,
  SwapStationState,
)
from pylabrobot.legacy.storage.cytomat.utils import (
  hex_to_base_twelve,
  hex_to_binary,
  validate_storage_location_number,
)
from pylabrobot.resources import Coordinate, Plate, PlateCarrier, PlateHolder

logger = logging.getLogger(__name__)

# Fields of the incubator state reply (`?:2000`), in order, with their lengths in hex digits.
_INCUBATOR_STATE_FIELDS = (
  ("system", 8),
  ("temperature", 4),
  ("co2", 4),
  ("o2", 4),
  ("humidity", 4),
  ("reference_temperature", 4),
)


def _incubator_checksum(frame: str) -> int:
  """The checksum of an incubator frame: 0xFF XORed with every character up to the last colon."""
  checksum = 0xFF
  for byte in frame.encode("ascii"):
    checksum ^= byte
  return checksum


class CytomatBackend(IncubatorBackend):
  """Backend for Thermo Fisher Cytomat incubators.

  The Cytomat 10, Cytomat 2 C425-LiN and Cytomat 2 C450-LiN speak the protocol of Thermo's software
  manual 50132654 (rev. E): four-digit storage locations, their own register tables, and one reply
  per command, terminated by CR. On these models, and on the Cytomat 2 C425, a command is sent
  once: a rejection is raised without retrying the command or resetting the error register, and an
  exchange that does not complete (timeout, transport error or cancellation) blocks further
  commands until :meth:`connect` opens a fresh connection, so that a late reply is never taken as
  the answer to a later command.
  """

  default_baud = 9600
  serial_message_encoding = "utf-8"

  def __init__(self, model: Union[CytomatType, str], port: str):
    if not HAS_SERIAL:
      raise RuntimeError(
        "pyserial is not installed. Install with: pip install pylabrobot[serial]. "
        f"Import error: {_SERIAL_IMPORT_ERROR}"
      )
    super().__init__()

    supported_models = [
      CytomatType.C6000,
      CytomatType.C6002,
      CytomatType.C2C_425,
      CytomatType.C2C_450_SHAKE,
      CytomatType.C5C,
      CytomatType.C10,
      CytomatType.C2C_425_LIN,
      CytomatType.C2C_450_LIN,
    ]
    if isinstance(model, str):
      try:
        model = CytomatType(model)
      except ValueError:
        raise ValueError(f"Unsupported Cytomat model: '{model}'")
    if model not in supported_models:
      raise NotImplementedError(
        f"Only the following Cytomats are supported: {supported_models}, but got '{model}'"
      )
    self.model = model
    self._racks: List[PlateCarrier] = []
    self._exchange_incomplete = False

    self.io = Serial(
      port=port,
      baudrate=self.default_baud,
      bytesize=serial.EIGHTBITS,
      parity=serial.PARITY_NONE,
      stopbits=serial.STOPBITS_ONE,
      write_timeout=1,
      timeout=1,
      human_readable_device_name="Cytomat",
    )

  @property
  def _uses_pss_protocol(self) -> bool:
    """Whether the model speaks the protocol of Thermo's software manual 50132654."""
    return self.model in (CytomatType.C10, CytomatType.C2C_425_LIN, CytomatType.C2C_450_LIN)

  @property
  def _two_lin(self) -> bool:
    """Whether the model is a Cytomat 2-LiN, which has at most two stackers."""
    return self.model in (CytomatType.C2C_425_LIN, CytomatType.C2C_450_LIN)

  @property
  def _sends_once(self) -> bool:
    """Whether a command is sent once and read back as one CR-terminated reply."""
    return self._uses_pss_protocol or self.model == CytomatType.C2C_425

  def _require_tower_shaker(self) -> None:
    """Raise NotImplementedError unless the model has the 2-LiN tower shaker commands."""
    if self.model != CytomatType.C2C_450_LIN:
      raise NotImplementedError(f"Tower shaking is not implemented for {self.model.value}")

  async def connect(self):
    """Open the serial connection without initializing the machine.

    After an incomplete exchange, the old connection is closed first, so a late reply to it is
    discarded.
    """
    if self._exchange_incomplete:
      await self.io.stop()
    await self.io.setup()
    self._exchange_incomplete = False

  async def setup(self):
    await self.connect()
    await self.initialize()

  def _check_pss_rack(self, rack: PlateCarrier):
    """Check that a rack has a uniform pitch and leaves 5 mm handling clearance above each site.

    Raises:
      ValueError: If the rack has fewer than two positioned sites, a non-uniform pitch, or a site
        taller than the pitch minus 5 mm.
    """
    sites = list(rack.sites.values())
    if len(sites) < 2 or any(site.location is None for site in sites):
      raise ValueError(f"{self.model.value} rack {rack.name!r} needs at least two positioned sites")
    heights = [cast(Coordinate, site.location).z for site in sites]
    pitch = heights[1] - heights[0]
    if (
      not math.isfinite(pitch)
      or pitch <= 5
      or any(not math.isclose(b - a, pitch) for a, b in zip(heights, heights[1:]))
    ):
      raise ValueError(
        f"{self.model.value} rack {rack.name!r} needs a uniform pitch greater than 5 mm"
      )
    for site in sites:
      height = site.get_size_z()
      if (
        not math.isfinite(height)
        or height <= 0
        or (height > pitch - 5 and not math.isclose(height, pitch - 5, abs_tol=1e-9))
      ):
        raise ValueError(
          f"{self.model.value} rack {rack.name!r}, site {site.name!r}: plate height {height} mm "
          f"must be positive and at most {pitch - 5:g} mm for {pitch:g} mm pitch; "
          "use a cytomat_c10_rack_* factory or leave 5 mm clearance in the custom rack"
        )

  async def set_racks(self, racks: List[PlateCarrier]):
    """Set the racks, in the order the firmware numbers their storage locations.

    On the Cytomat 10 and 2-LiN models, every site must leave 5 mm handling clearance below the
    next one; the racks are checked before any is set.
    """
    if self._uses_pss_protocol:
      for rack in racks:
        self._check_pss_rack(rack)
    await super().set_racks(racks)
    warnings.warn("Cytomat racks need to be configured with the exe software")

  async def stop(self):
    await self.io.stop()

  def _assemble_command(self, command_type: str, command: str, params: str):
    carriage_return = "\r" if self._sends_once else "\r\n"
    command = f"{command_type}:{command} {params}".strip() + carriage_return
    return command

  async def _read_response(self) -> str:
    """Read one CR-terminated reply, without reading past it.

    Raises:
      TimeoutError: If the reply ends before its CR.
      ValueError: If the reply is empty or longer than 512 bytes.
    """
    response = bytearray()
    for _ in range(512):
      byte = await self.io.read(1)
      if not byte:
        raise TimeoutError(f"Incomplete Cytomat response: {bytes(response)!r}")
      if byte == b"\r":
        if not response:
          raise ValueError("Empty Cytomat response")
        return response.decode("ascii")
      response.extend(byte)
    raise ValueError("Cytomat response exceeds 512 bytes")

  async def _send_once(self, command_type: str, command: str, params: str) -> str:
    """Send a command once and return the value of its reply.

    Raises:
      RuntimeError: If an earlier exchange did not complete and no fresh connection was opened.
      TimeoutError: If no complete reply arrives within 2 seconds.
      ValueError: If the reply is malformed.
    """
    if self._exchange_incomplete:
      raise RuntimeError("Cytomat exchange incomplete; reconnect before sending another command")
    frame = self._assemble_command(command_type, command, params)
    logger.debug("Cytomat sending %r", frame)
    # A timeout, transport error or cancellation leaves this set, so a late reply cannot be taken
    # as the answer to a later command. Only a fresh connection clears it.
    self._exchange_incomplete = True
    await self.io.write(frame.encode("ascii"))
    response = await asyncio.wait_for(self._read_response(), timeout=2)
    self._exchange_incomplete = False
    logger.debug("Cytomat received %r", response)
    key, *values = response.split()
    value = " ".join(values)
    if key == CytomatActionResponse.OK.value:
      if len(value) != 2 or not all(c in string.hexdigits for c in value):
        raise ValueError(f"Invalid Cytomat acknowledgement: {response!r}")
      return value
    if key == command:
      return value
    if key != CytomatActionResponse.ERROR.value:
      raise ValueError(f"Unknown Cytomat response: {response!r}")
    try:
      code = int(value, 16)
    except ValueError as exc:
      raise Exception(f"Invalid Cytomat command rejection: {value}") from exc
    rejection_map = c10_error_map if self._uses_pss_protocol else error_map
    if code in rejection_map:
      raise rejection_map[code]
    raise Exception(f"Unknown Cytomat command rejection: {value}")

  async def send_command(self, command_type: str, command: str, params: str) -> str:
    if self._sends_once:
      return await self._send_once(command_type, command, params)

    async def _send_command(command_str) -> str:
      logger.debug(command_str.encode(self.serial_message_encoding))
      await self.io.write(command_str.encode(self.serial_message_encoding))
      resp = (await self.io.read(128)).decode(self.serial_message_encoding)
      if len(resp) == 0:
        raise RuntimeError("Cytomat did not respond to command, is it turned on?")
      key, *values = resp.split()
      value = " ".join(values)

      if key == CytomatActionResponse.OK.value or key == command:
        # actions return an OK response, while checks return the command at the start of the response
        return value
      if key == CytomatActionResponse.ERROR.value:
        logger.error("Command %s failed with: '%s'", command_str, resp)
        if value == "03":
          error_register = await self.get_error_register()
          await self.reset_error_register()
          raise CytomatTelegramStructureError(f"Telegram structure error: {error_register}")
        if int(value, base=16) in error_map:
          await self.reset_error_register()
          raise error_map[int(value, base=16)]
        await self.reset_error_register()
        raise Exception(f"Unknown cytomat error code in response: {resp}")

      logger.error("Command %s received an unknown response: '%s'", command_str, resp)
      await self.reset_error_register()
      raise Exception(f"Unknown response from cytomat: {resp}")

    # Cytomats sometimes return a busy or command not recognized error even when the overview
    # register says the machine is not busy, or if the command is known. We will retry a few times,
    # which costs 1s if there is a true error, but is necessary to avoid false negatives.
    command_str = self._assemble_command(command_type=command_type, command=command, params=params)
    n_retries = 10
    exc: Optional[BaseException] = None
    for _ in range(n_retries):
      try:
        return await _send_command(command_str)
      except (CytomatCommandUnknownError, CytomatBusyError) as e:
        exc = e
        await asyncio.sleep(0.1)
        continue
    assert exc is not None
    await self.reset_error_register()
    raise exc

  async def send_action(
    self, command_type: str, command: str, params: str, timeout: Optional[int] = 60
  ) -> OverviewRegisterState:
    """Calls send_command, but has a timeout handler and returns the overview register state.
    Args:
      timeout: The maximum time to wait for the command to complete. If None, the command will not
        wait for completion.
    """
    await self.send_command(command_type, command, params)
    if timeout is not None:
      overview_register = await self.wait_for_task_completion(timeout=timeout)
    return overview_register

  def _site_to_firmware_string(self, site: PlateHolder) -> str:
    rack = cast(PlateCarrier, site.parent)
    rack_idx = [rack.name for rack in self._racks].index(
      rack.name
    )  # autoreload resistant, should work
    site_idx = next(idx for idx, s in rack.sites.items() if s == site)

    # Storage locations are numbered consecutively from 1 across all racks.
    if self._uses_pss_protocol:
      maximum = 2 if self._two_lin else 10
      if not 1 <= len(self._racks) <= maximum:
        raise ValueError(f"{self.model.value} requires one to {maximum} configured racks")
      site_idx = list(rack.sites.values()).index(site)
    absolute_slot = sum(r.capacity for r in self._racks[:rack_idx]) + site_idx + 1
    if self._uses_pss_protocol and absolute_slot >= 10000:
      raise ValueError(f"Cytomat storage location {absolute_slot} exceeds four digits")
    width = 4 if self._uses_pss_protocol else 3
    return f"{absolute_slot:0{width}}"

  async def get_overview_register(self) -> OverviewRegisterState:
    # Sometimes this command is not recognized and it is not known why. We will retry a few times
    # We don't care if the cytomat is still busy, that is actually what we are often checking for.
    # We are just gathering state, so just try a little bit later.
    num_tries = 1 if self._sends_once else 10
    for _ in range(num_tries):
      try:
        resp = await self.send_command("ch", "bs", "")
      except (CytomatCommandUnknownError, CytomatBusyError):
        if num_tries == 1:
          raise
        await asyncio.sleep(0.1)
        continue
      return OverviewRegisterState.from_resp(resp)
    await self.reset_error_register()
    raise CytomatCommandUnknownError("Could not get overview register")

  async def get_warning_register(self) -> Union[WarningRegister, C10WarningRegister]:
    hex_value = await self.send_command("ch", "bw", "")
    for member in C10WarningRegister if self._uses_pss_protocol else WarningRegister:
      if hex_value == member.value:
        return member

    if not self._sends_once:
      await self.reset_error_register()
    raise Exception(f"Unknown warning register value: {hex_value}")

  async def get_error_register(self) -> Union[ErrorRegister, C10ErrorRegister]:
    hex_value = await self.send_command("ch", "be", "")
    for member in C10ErrorRegister if self._uses_pss_protocol else ErrorRegister:
      if hex_value == member.value:
        return member

    if not self._sends_once:
      await self.reset_error_register()
    raise Exception(f"Unknown error register value: {hex_value}")

  async def reset_error_register(self) -> None:
    await self.send_command("rs", "be", "")

  async def get_incubator_state(self) -> Dict[str, int]:
    """Read the incubator's system and control-loop state registers (`?:2000`).

    These alarms are separate from the plate handler's error register, and reading them resets
    nothing. Each register is a bitmask; 0 means no state is active. Their meanings are in Thermo's
    software manual 50132654 rev. E, tables 92 and 93.

    Returns:
      The registers "system", "temperature", "co2", "o2", "humidity" and "reference_temperature".

    Raises:
      NotImplementedError: If the model does not speak the protocol of manual 50132654.
      RuntimeError: If an earlier exchange did not complete and no fresh connection was opened.
      ValueError: If the reply is malformed or its checksum is wrong.
    """
    if not self._uses_pss_protocol:
      raise NotImplementedError(f"Incubator state is not implemented for {self.model.value}")
    if self._exchange_incomplete:
      raise RuntimeError("Cytomat exchange incomplete; reconnect before sending another command")
    self._exchange_incomplete = True
    await self.io.write(b"?:2000:00::c2\r")
    response = await asyncio.wait_for(self._read_response(), timeout=2)
    parts = response.split(":")
    if (
      len(parts) != 5
      or parts[0] != "!"
      or parts[1] != "2000"
      or int(parts[2], 16) != len(parts[3])
      or int(parts[4], 16) != _incubator_checksum(response.rsplit(":", 1)[0] + ":")
    ):
      raise ValueError(f"Invalid Cytomat incubator response: {response!r}")
    self._exchange_incomplete = False
    values = parts[3].split(";")
    if [len(value) for value in values] != [length for _, length in _INCUBATOR_STATE_FIELDS]:
      raise ValueError(f"Invalid Cytomat incubator state: {response!r}")
    return {name: int(value, 16) for (name, _), value in zip(_INCUBATOR_STATE_FIELDS, values)}

  async def get_installed_shakers(self) -> int:
    """Read how many tower shakers the configuration installs (`ch:pb 01`), on the C450-LiN."""
    self._require_tower_shaker()
    return int(await self.send_command("ch", "pb", "01"))

  async def initialize(self) -> None:
    await self.send_action("ll", "in", "", timeout=300)  # this command sometimes times out
    # A C450-LiN (firmware 50168497) leaves its tower shakers uninitialized after ll:in, though its
    # options register asks ll:in to initialize them; ll:va then fails with 0x64.
    if self.model == CytomatType.C2C_450_LIN and await self.get_installed_shakers():
      await self.init_shakers()

  async def open_door(self):
    return await self.send_action("ll", "gp", "002")

  async def close_door(self):
    return await self.send_action("ll", "gp", "001")

  async def shovel_in(self):
    return await self.send_action("ll", "sp", "001")

  async def shovel_out(self):
    return await self.send_action("ll", "sp", "002")

  async def get_action_register(self) -> ActionRegisterState:
    if self._uses_pss_protocol:
      raise NotImplementedError(f"Action register is not implemented for {self.model.value}")
    hex_value = await self.send_command("ch", "ba", "")
    binary_repr = hex_to_binary(hex_value)
    target, action = binary_repr[:3], binary_repr[3:]

    target_enum = None
    for action_type_member in ActionType:
      if int(target, 2) == int(action_type_member.value, 16):
        target_enum = action_type_member
        break
    assert target_enum is not None, f"Unknown target value: {target}"

    action_enum = None
    for action_register_member in ActionRegister:
      if int(action, base=2) == int(action_register_member.value, base=16):
        action_enum = action_register_member
        break
    assert action_enum is not None, f"Unknown value: {action}"

    return ActionRegisterState(target=target_enum, action=action_enum)

  async def get_swap_register(self) -> SwapStationState:
    if self._uses_pss_protocol:
      raise NotImplementedError(f"Swap station is not implemented for {self.model.value}")
    value = await self.send_command("ch", "sw", "")
    return SwapStationState(
      position=SwapStationPosition(int(value[0])),
      load_status_front_of_gate=LoadStatusFrontOfGate(int(value[1])),
      load_status_at_processor=LoadStatusAtProcessor(int(value[2])),
    )

  async def get_sensor_register(self) -> Union[SensorStates, C10SensorStates]:
    hex_value = await self.send_command("ch", "ts", "")
    if self._uses_pss_protocol:
      return C10SensorStates.from_resp(hex_value)
    binary_values = hex_to_base_twelve(hex_value)
    return SensorStates(
      **{member.name: bool(int(binary_values[member.value])) for member in SensorRegister}
    )

  async def action_transfer_to_storage(  # used by insert_plate
    self, site: PlateHolder
  ) -> OverviewRegisterState:
    """Open lift door, retrieve from transfer, close door, place at storage"""
    return await self.send_action("mv", "ts", self._site_to_firmware_string(site), timeout=120)

  async def action_storage_to_transfer(  # used by retrieve_plate
    self, site: PlateHolder
  ) -> OverviewRegisterState:
    """Retrieve from storage, open door, move to transfer, close door"""
    return await self.send_action("mv", "st", self._site_to_firmware_string(site))

  async def action_storage_to_wait(self, site: PlateHolder) -> OverviewRegisterState:
    """Retrieve from storage, move to wait position"""
    return await self.send_action("mv", "sw", self._site_to_firmware_string(site))

  async def action_wait_to_storage(self, site: PlateHolder) -> OverviewRegisterState:
    """Move from wait to storage, unload, return to wait"""
    return await self.send_action("mv", "ws", self._site_to_firmware_string(site))

  async def action_wait_to_transfer(self) -> OverviewRegisterState:
    """Open door, place on transfer, return to wait, close door"""
    return await self.send_action("mv", "wt", "")

  async def action_transfer_to_wait(self) -> OverviewRegisterState:
    """Open door, retrieve from transfer, return to wait, close door"""
    return await self.send_action("mv", "tw", "")

  async def action_wait_to_exposed(self) -> OverviewRegisterState:
    """Move from wait to exposed position outside device"""
    return await self.send_action("mv", "wh", "")

  async def action_exposed_to_wait(self) -> OverviewRegisterState:
    """Return to wait from exposed, close door"""
    return await self.send_action("mv", "hw", "")

  async def action_exposed_to_storage(self, site: PlateHolder) -> OverviewRegisterState:
    """Return with MTP from exposed to storage, move to wait, close door"""
    return await self.send_action("mv", "hs", self._site_to_firmware_string(site))

  async def action_storage_to_exposed(self, site: PlateHolder) -> OverviewRegisterState:
    """Move from wait to storage, load MTP, transport to exposed"""
    return await self.send_action("mv", "sh", self._site_to_firmware_string(site))

  async def action_read_barcode(
    self,
    site_number_a: str,
    site_number_b: str,
  ) -> OverviewRegisterState:
    # Read barcode of storage locations
    width = 4 if self._uses_pss_protocol else 3
    validate_storage_location_number(site_number_a, width=width)
    validate_storage_location_number(site_number_b, width=width)
    resp = await self.send_command("mv", "sn", f"{site_number_a} {site_number_b}")
    return OverviewRegisterState.from_resp(resp)

  async def wait_for_transfer_station(self, occupied: bool = False):
    """Wait for the transfer station to be occupied, or unoccupied."""
    while (await self.get_overview_register()).transfer_station_occupied != occupied:
      await asyncio.sleep(1)

  async def wait_for_task_completion(self, timeout=60) -> OverviewRegisterState:
    """
    Wait for the cytomat to finish the current task. This is done by checking the overview register
    until the busy bit is not set. If the cytomat is busy for too long, a TimeoutError is raised.
    If the error bit is set in the overview register, the error register is read and the corresponding
    error is raised.

    On the Cytomat 10 and 2-LiN models, the task is complete only once the ready bit is also set, and
    the error register is left as it is. On the Cytomat 2 C425, the error register is left as it is.
    """
    start = time.time()
    while True:
      overview_register = await self.get_overview_register()
      if not overview_register.busy_bit_set:
        # only check for errors once the cytomat is done, so that the user has the chance to
        # handle the error and proceed if desired.
        if overview_register.error_register_set:
          error = await self.get_error_register()
          if isinstance(error, C10ErrorRegister):
            if error in c10_error_register_map:
              raise c10_error_register_map[error]
            raise Exception(f"Cytomat error register 0x{error.value}: {error.name}")
          if not self._sends_once:
            await self.reset_error_register()
          raise error_register_map[error]
        if not self._uses_pss_protocol or overview_register.ready_bit_set:
          return overview_register
      await asyncio.sleep(0.1 if self._uses_pss_protocol else 1)
      if time.time() - start > timeout:
        raise TimeoutError("Cytomat did not complete task in time")

  async def init_shakers(self):
    """Initialize the tower shakers; on the C450-LiN, wait until the firmware has done so."""
    if self.model == CytomatType.C2C_450_LIN:
      return await self.send_action("ll", "vi", "")
    if self._uses_pss_protocol:
      raise NotImplementedError(f"Tower shaking is not implemented for {self.model.value}")
    return hex_to_binary(await self.send_command("ll", "vi", ""))

  async def get_active_shakers(self) -> List[int]:
    """Read which tower shakers, 1 or 2, the configuration activates (`ch:pb 30`/`31`).

    Only on the C450-LiN.
    """
    self._require_tower_shaker()
    return [idx for idx in (1, 2) if int(await self.send_command("ch", "pb", f"3{idx - 1}")) == 1]

  async def set_shaking_frequency(
    self, frequency: int, shakers: Optional[List[int]] = None
  ) -> List[str]:
    """Set the shaking frequency of the given tower shakers.

    Args:
      frequency: The frequency as the firmware takes it, four digits (rpm on the C450-LiN).
      shakers: The tower shakers, 1 or 2. If None, both; on the C450-LiN, the active ones.
    """
    if self.model == CytomatType.C2C_450_LIN:
      if not 1 <= frequency <= 9999:
        raise ValueError("Tower shaker frequency must be between 1 and 9999 rpm")
      shakers = shakers or await self.get_active_shakers()
      if not shakers:
        raise RuntimeError("No tower shaker is active in the Cytomat's configuration")
    elif self._uses_pss_protocol:
      raise NotImplementedError(f"Tower shaking is not implemented for {self.model.value}")
    shakers = shakers or [1, 2]
    assert all(shaker in [1, 2] for shaker in shakers), "Shaker index must be 1 or 2"
    return [await self.send_command("se", f"pb 2{idx - 1}", f"{frequency:04}") for idx in shakers]

  async def start_shaking(
    self, frequency: Optional[float] = None, shakers: Optional[List[int]] = None
  ):
    """Start the tower shakers, first setting their frequency if one is given.

    On the C450-LiN, the configured frequency is kept when none is given, and this returns once the
    firmware reports the shakers running, which takes several seconds.

    Args:
      frequency: The frequency as the firmware takes it (rpm on the C450-LiN). Required on models
        other than the C450-LiN.
      shakers: The tower shakers, 1 or 2, to set the frequency of. If None, see
        :meth:`set_shaking_frequency`.
    """
    if self.model == CytomatType.C2C_450_LIN:
      if frequency is not None:
        await self.set_shaking_frequency(frequency=int(frequency), shakers=shakers)
      return await self.send_action("ll", "va", "")
    if self._uses_pss_protocol:
      raise NotImplementedError(f"Tower shaking is not implemented for {self.model.value}")
    if self.model == CytomatType.C5C:
      raise NotImplementedError("Shaking is not supported on this model")
    if frequency is None:
      raise ValueError(f"{self.model.value} needs a shaking frequency")
    await self.set_shaking_frequency(frequency=int(frequency), shakers=shakers)
    return hex_to_binary(await self.send_command("ll", "va", ""))

  async def stop_shaking(self):
    """Stop the tower shakers; on the C450-LiN, wait until the firmware has stopped them."""
    if self.model == CytomatType.C2C_450_LIN:
      return await self.send_action("ll", "vd", "")
    if self._uses_pss_protocol:
      raise NotImplementedError(f"Tower shaking is not implemented for {self.model.value}")
    if self.model == CytomatType.C5C:
      raise NotImplementedError("Shaking is not supported on this model")
    return hex_to_binary(await self.send_command("ll", "vd", ""))

  async def get_shaking_frequency(self, shaker: int) -> int:
    """Read the configured frequency of tower shaker 1 or 2 (`ch:pb 20`/`21`), on the C450-LiN."""
    self._require_tower_shaker()
    if shaker not in (1, 2):
      raise ValueError("Shaker index must be 1 or 2")
    return int(await self.send_command("ch", "pb", f"2{shaker - 1}"))

  async def get_shaking(self) -> List[int]:
    """Read which tower shakers, 1 or 2, are shaking (`ch:as`), on the C450-LiN."""
    self._require_tower_shaker()
    value = int(await self.send_command("ch", "as", ""))
    if not 0 <= value <= 3:
      raise ValueError(f"Invalid Cytomat shaking status: {value}")
    return [idx for idx in (1, 2) if value & idx]

  async def get_incubation_query(
    self, query: Literal["ic", "ih", "io", "it"]
  ) -> CytomatIncupationResponse:
    resp = await self.send_command("ch", query, "")
    nominal, actual = resp.split()
    return CytomatIncupationResponse(
      nominal_value=float(nominal.lstrip("+")), actual_value=float(actual.lstrip("+"))
    )

  async def get_co2(self) -> CytomatIncupationResponse:
    return await self.get_incubation_query("ic")

  async def get_humidity(self) -> CytomatIncupationResponse:
    return await self.get_incubation_query("ih")

  async def get_o2(self) -> CytomatIncupationResponse:
    return await self.get_incubation_query("io")

  async def get_temperature(self) -> float:
    return (await self.get_incubation_query("it")).actual_value

  async def fetch_plate_to_loading_tray(self, plate: Plate, **backend_kwargs):
    site = plate.parent
    assert isinstance(site, PlateHolder)
    await self.action_storage_to_transfer(site)

  async def take_in_plate(self, plate: Plate, site: PlateHolder, **backend_kwargs):
    await self.action_transfer_to_storage(site)

  async def _set_incubation_value(
    self, command: Literal["ic", "ih", "io", "it"], value: float
  ) -> None:
    """Set a climate target; the firmware checks the installed options and their limits.

    Raises:
      NotImplementedError: If the model has no climate setters.
      ValueError: If the value is not finite, or a percentage is outside 0 to 100.
    """
    c2c_425_temperature = self.model == CytomatType.C2C_425 and command == "it"
    if not self._uses_pss_protocol and not c2c_425_temperature:
      raise NotImplementedError(f"Climate setters are not implemented for {self.model.value}")
    if not math.isfinite(value) or (command != "it" and not 0 <= value <= 100):
      raise ValueError("Incubation target must be finite; percentages must be between 0 and 100")
    await self.send_command("ll", command, f"{value:04.1f}")

  async def set_temperature(self, temperature: float) -> None:
    """Set the target temperature in °C, without waiting for the chamber to reach it."""
    if self.model in (CytomatType.C2C_425, CytomatType.C2C_425_LIN) and not 4 <= temperature <= 25:
      raise ValueError("Cytomat 2 C425 temperature must be between 4 and 25 °C")
    await self._set_incubation_value("it", temperature)

  async def set_co2(self, co2: float) -> None:
    """Set the target CO2 in percent, on models whose incubation system controls it."""
    await self._set_incubation_value("ic", co2)

  async def set_humidity(self, humidity: float) -> None:
    """Set the target relative humidity in percent, on models whose incubation system controls it."""
    await self._set_incubation_value("ih", humidity)

  async def set_o2(self, o2: float) -> None:
    """Set the target O2 in percent, when the O2 control option is installed."""
    await self._set_incubation_value("io", o2)

  def serialize(self) -> dict:
    return {
      **IncubatorBackend.serialize(self),
      "model": self.model.value,
      "port": self.io.port,
    }


class CytomatChatterbox(CytomatBackend):
  async def setup(self):
    await self.wait_for_task_completion()

  async def stop(self):
    print("closing connection to cytomat")

  async def send_command(self, command_type, command, params):
    print(
      "cytomat", self._assemble_command(command_type=command_type, command=command, params=params)
    )
    if command_type == "ch":
      if self._uses_pss_protocol and command == "bs":
        return "02"  # ready
      return "0"
    return "0" * 8

  async def wait_for_transfer_station(self, occupied: bool = False):
    # send the command, but don't wait when we are in chatting mode.
    _ = await self.get_overview_register()


# Deprecated alias with warning # TODO: remove mid May 2025 (giving people 1 month to update)
# https://github.com/PyLabRobot/pylabrobot/issues/466


class Cytomat:
  def __init__(self, *args, **kwargs):
    raise RuntimeError("`Cytomat` is deprecated. Please use `CytomatBackend` instead. ")
