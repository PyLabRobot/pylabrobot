"""The connection to an EVO, what it is fitted with, and how it is brought up."""

import asyncio
import logging
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from pylabrobot.io.io import IOBase
from pylabrobot.io.usb import USB
from pylabrobot.resources.tecan.tecan_decks import (
  EVO100_SIZE_X,
  EVO150_SIZE_X,
  EVO200_SIZE_X,
  TecanDeck,
)
from pylabrobot.tecan.evo.driver.configuration import (
  LiHaConfiguration,
  LiHaSettings,
  MCA96Configuration,
  MCA96Settings,
  RoMaConfiguration,
  arm_kind_from_firmware,
  increments_to_mm,
)
from pylabrobot.tecan.evo.driver.errors import EVOError, EVONotFittedError
from pylabrobot.tecan.evo.driver.features.arm import Arm
from pylabrobot.tecan.evo.driver.features.doors import Doors
from pylabrobot.tecan.evo.driver.features.liha import LiHa
from pylabrobot.tecan.evo.driver.features.mca96 import MCA96
from pylabrobot.tecan.evo.driver.features.roma import RoMa, RoMaPosition
from pylabrobot.tecan.evo.driver.protocol import Value, assemble_command, parse_reply
from pylabrobot.tecan.evo.driver.x_axis import XAxis

logger = logging.getLogger(__name__)

ID_VENDOR = 0x0C47
ID_PRODUCT = 0x4000

# Where arms answer. Each also answers at the next even address, which is not looked at.
_ARM_MODULES = ("C5", "C7", "W1", "W3", "C1", "C3")
# Addresses that are taken as empty whatever error they answer with.
_SECONDARY_MODULES = ("W3", "C3")

# How much shorter a RoMa's range is than the deck, and how far off it may be, in mm.
_ROMA_RANGE_SHORT_OF_DECK = 186.5
_ROMA_RANGE_TOLERANCE = 20.0


class EVODriver:
  """Drives a Tecan Freedom EVO over USB.

  Which arms are fitted is read from the device at `setup`; those that are not stay None. Syringe
  LiHas, the MCA96 and the RoMa are supported.
  """

  def __init__(
    self,
    serial_number: Optional[str] = None,
    device_address: Optional[int] = None,
    deck: Optional[TecanDeck] = None,
    liha: Optional[LiHaSettings] = None,
    liha2: Optional[LiHaSettings] = None,
    mca96: Optional[MCA96Settings] = None,
    x_separations: Optional[Mapping[Tuple[str, str], float]] = None,
    x_speed: Optional[float] = None,
    read_timeout: float = 120,
    initialization_timeout: float = 300,
    io: Optional[IOBase] = None,
  ):
    """
    Args:
      serial_number: USB serial number, to choose between several EVOs on one computer.
      device_address: USB address, for the same.
      deck: the deck the device carries. Without one the arms still move, but not to resources.
      liha: what the left LiHa does not report about itself. Initializing one needs it.
      liha2: the same for a second LiHa, right of it.
      mca96: what the MCA96 does not report about itself. Moving it to resources needs it.
      x_separations: the closest two neighbouring arms may come on this device, in mm between their
        reported positions, by their modules from left to right, such as `("C5", "W1")`. A pair not
        given keeps 60 mm more than the distance at which they touch.
      x_speed: how fast the arms may travel along the rail, in mm/s. None leaves the speeds the
        device has. What it had is put back by `stop`.
      read_timeout: how long a command may take, in s.
      initialization_timeout: how long initializing an arm may take, in s.
      io: an already-built transport to use instead of USB.
    """
    self.io: IOBase = io or USB(
      human_readable_device_name="Tecan EVO",
      id_vendor=ID_VENDOR,
      id_product=ID_PRODUCT,
      serial_number=serial_number,
      device_address=device_address,
      packet_read_timeout=12,
      read_timeout=int(read_timeout),
      write_timeout=60,
    )
    self.deck = deck
    self.x_speed = x_speed
    self.read_timeout = read_timeout
    self.initialization_timeout = initialization_timeout
    self._liha_settings = (liha, liha2)
    self._mca96_settings = mca96
    self._x_separations = dict(x_separations or {})
    self._link = asyncio.Lock()
    self._connected = False
    self._link_fault: Optional[str] = None

    self.doors = Doors(self)
    self.liha: Optional[LiHa] = None
    self.liha2: Optional[LiHa] = None
    self.mca96: Optional[MCA96] = None
    self.roma: Optional[RoMa] = None
    self._x_axis: Optional[XAxis] = None

  # -- the link -----------------------------------------------------------------------------

  async def _exchange(self, module: str, command: bytes, timeout: float) -> bytes:
    """Write a command and read its reply."""
    await self.io.write(command)
    return await self.io.read(timeout=int(timeout))

  async def send_command(
    self,
    module: str,
    command: str,
    params: Sequence[Optional[int]] = (),
    read_timeout: Optional[float] = None,
  ) -> List[Value]:
    """Send a firmware command and wait for its reply, which comes once it is done.

    Args:
      module: two-character address of the module.
      command: three-character firmware command.
      params: its parameters. None leaves one unchanged.
      read_timeout: how long it may take, in s. `read_timeout` of the driver when None.

    Returns:
      The values in the reply.

    Raises:
      EVOError: If the module reports an error.
      RuntimeError: If an earlier command got no reply: a late one would be taken for this one's.
    """
    async with self._link:
      if self._link_fault is not None:
        raise RuntimeError(f"the link is out of step after {self._link_fault}; set up again")
      try:
        reply = await self._exchange(
          module,
          assemble_command(module, command, params),
          self.read_timeout if read_timeout is None else read_timeout,
        )
      except BaseException as error:
        self._link_fault = f"{module}{command} ({type(error).__name__})"
        raise
      answered, values = parse_reply(reply)
      if answered != module:
        self._link_fault = f"{module}{command} ({answered} answered)"
        raise RuntimeError(f"expected a reply from {module}, got one from {answered}")
      return values

  # -- what is fitted -----------------------------------------------------------------------

  @property
  def arms(self) -> List[Arm]:
    """The fitted arms, LiHas first and the RoMa last."""
    return [arm for arm in (self.liha, self.liha2, self.mca96, self.roma) if arm is not None]

  @property
  def x_axis(self) -> XAxis:
    """The rail the arms share.

    Raises:
      RuntimeError: If the device has not been discovered.
    """
    if self._x_axis is None:
      raise RuntimeError("the device has not been discovered; call setup first")
    return self._x_axis

  def require_deck(self) -> TecanDeck:
    """The deck, for a command that is placed from it.

    Raises:
      RuntimeError: If the driver was given none.
    """
    if self.deck is None:
      raise RuntimeError("this command is placed from the deck; the driver was given none")
    return self.deck

  async def _request_range(self, module: str, command: str, count: int = 1) -> List[float]:
    """The ranges a report command gives for its axes, in mm."""
    values = await self.send_command(module, command, [5])
    numbers = [increments_to_mm(value) for value in values if isinstance(value, int)]
    if len(numbers) < count:
      raise ValueError(f"unexpected reply to {module}{command}5: {values}")
    return numbers

  async def _discover_firmware(self) -> Dict[str, str]:
    """What is fitted at each arm address, by its firmware identification."""
    found: Dict[str, str] = {}
    for module in _ARM_MODULES:
      try:
        values = await self.send_command(module, "RFV", [0])
      except EVONotFittedError:
        continue
      except EVOError as error:
        if module not in _SECONDARY_MODULES:
          raise
        logger.debug("taking %s as empty: %s", module, error)
        continue
      firmware = next((value for value in values if isinstance(value, str)), "")
      if firmware or module not in _SECONDARY_MODULES:
        found[module] = firmware
    return found

  async def discover(self) -> None:
    """Read which arms are fitted and how far they reach. Nothing moves.

    Raises:
      ValueError: If an arm is fitted that this driver does not support, since the others could then
        run into it.
    """
    firmware = await self._discover_firmware()
    kinds = {module: arm_kind_from_firmware(text) for module, text in firmware.items()}
    self.liha = self.liha2 = self.mca96 = self.roma = None
    self._x_axis = None
    supported = {"C5": "liha", "C7": "liha", "W1": "mca96", "C1": "roma"}
    for module, kind in kinds.items():
      if supported.get(module) != kind:
        raise ValueError(f"the arm at {module} is not supported: {firmware[module]!r} ({kind})")

    lihas: List[LiHa] = []
    for module, settings in zip(("C5", "C7"), self._liha_settings):
      if module not in kinds:
        continue
      channels = (await self.send_command(module, "RNT", [1]))[0]
      if not isinstance(channels, int):
        raise ValueError(f"unexpected reply to {module}RNT1: {channels!r}")
      x_max = (await self._request_range(module, "RPX"))[0]
      y_max = (await self._request_range(module, "RPY"))[0]
      z_max = min(await self._request_range(module, "RPZ", count=channels))
      lihas.append(
        LiHa(
          self,
          LiHaConfiguration(module, firmware[module], channels, x_max, y_max, z_max),
          settings,
        )
      )
    if "W1" in kinds:
      ranges = await self._request_range("W1", "RPA", count=3)
      gripper = ranges[3] if len(ranges) > 3 else None
      self.mca96 = MCA96(
        self,
        MCA96Configuration("W1", firmware["W1"], ranges[0], ranges[1], ranges[2], gripper),
        self._mca96_settings,
      )
    if "C1" in kinds:
      reach = [
        (await self._request_range("C1", command))[0]
        for command in ("RPX", "RPY", "RPZ", "RPR", "RPG")
      ]
      self.roma = RoMa(self, RoMaConfiguration("C1", firmware["C1"], *reach))
    for liha in lihas:
      if liha.module == "C5":
        self.liha = liha
      else:
        self.liha2 = liha
    self._x_axis = XAxis(self.arms, self._x_separations)
    self._check_deck()

  def _check_deck(self) -> None:
    """Refuse a deck of another EVO size than the RoMa's range tells."""
    if self.deck is None or self.roma is None:
      return
    width = self.roma.configuration.x_max + _ROMA_RANGE_SHORT_OF_DECK
    for size_x in (EVO100_SIZE_X, EVO150_SIZE_X, EVO200_SIZE_X):
      if abs(width - size_x) <= _ROMA_RANGE_TOLERANCE and self.deck.get_size_x() != size_x:
        raise ValueError(
          f"the deck is {self.deck.get_size_x()} mm wide, the device's is {size_x} mm"
        )

  async def request_initialized(self) -> bool:
    """Whether every fitted arm is initialized."""
    return all([await arm.request_initialized() for arm in self.arms])

  # -- lifecycle ----------------------------------------------------------------------------

  async def _close(self) -> None:
    """Close the link."""
    self._connected = False
    self._link_fault = None
    await self.io.stop()

  async def stop(self) -> None:
    """Put back the speeds `setup` changed and close the link. The arms stay where they are."""
    if not self._connected:
      return
    try:
      if self._link_fault is None:
        for arm in self.arms:
          await arm.restore_x_speed()
    except Exception as error:
      logger.warning("the speed along the rail was not put back: %s", error)
    finally:
      await self._close()

  async def _limit_x_speeds(self, speed: float) -> None:
    """Hold every arm to a speed along the rail."""
    for arm in self.arms:
      await arm.limit_x_speed(speed)

  async def initialize(self) -> None:
    """Initialize every arm, park them, and flush the LiHas over their wash stations.

    The arms go together: one that homes alone may meet another that is not parked. They home from
    left to right and park from right to left. The rail, the deck above the labware and the wash
    stations must be clear, and no arm may carry tips or a plate.

    Raises:
      ValueError: If a LiHa's settings are missing, or the parked arms would be too close. Nothing
        has moved.
      EVOError: If an arm fails. The arms stay where they are.
    """
    lihas = [arm for arm in (self.liha, self.liha2) if arm is not None]
    parks = self.x_axis.park_positions()
    self.x_axis.check_positions(
      {**parks, **{arm.module: arm.check_settings().flush_position[0] for arm in lihas}}
    )
    timeout = self.initialization_timeout

    for arm in self.arms:
      if arm is self.mca96:
        await self.send_command(arm.module, "PIB")
      await self.send_command(arm.module, "PIA", read_timeout=timeout)
      if arm is not self.mca96:
        await self.send_command(arm.module, "BMX", [2])
    self.x_axis.acknowledge_fault()
    if self.x_speed is not None:
      await self._limit_x_speeds(self.x_speed)

    if self.roma is not None:
      await self.send_command(self.roma.module, "PIX", read_timeout=timeout)
      await self.roma.move_to(
        RoMaPosition(
          parks[self.roma.module], self.roma.park_y, self.roma.safe_z, self.roma.park_rotation
        )
      )
    if self.mca96 is not None:
      await self.send_command(self.mca96.module, "PIA", read_timeout=timeout)
      await self.mca96.move_to(parks[self.mca96.module], self.mca96.park_y)
      await self.send_command(self.mca96.module, "BMA", [0, 0, 0])
      await self.mca96.initialize_plunger()
    for liha in reversed(lihas):
      await self.send_command(liha.module, "PIX", read_timeout=timeout)
    for liha in reversed(lihas):
      await liha.initialize_plungers()

  async def setup(self, skip_initialization: bool = False) -> None:
    """Connect, find out what is fitted, and initialize the arms unless they all are already.

    Initializing moves every arm along the whole rail and flushes the LiHas: see `initialize`.

    Args:
      skip_initialization: move nothing, whatever state the arms are in.
    """
    if self._link_fault is not None:
      await self._close()
    if not self._connected:
      await self.io.setup()
      self._connected = True
    try:
      await self.discover()
      if skip_initialization or await self.request_initialized():
        if self.x_speed is not None and not skip_initialization:
          await self._limit_x_speeds(self.x_speed)
      else:
        await self.initialize()
    except BaseException:
      await self.stop()
      raise
    if self.roma is not None:
      logger.warning("moving plates with the EVO's RoMa has not been tested on hardware")
    if self.mca96 is not None:
      logger.warning("mixing with the EVO's MCA96 has not been tested on hardware")
    logger.info("connected to an EVO with %s", ", ".join(arm.module for arm in self.arms))
