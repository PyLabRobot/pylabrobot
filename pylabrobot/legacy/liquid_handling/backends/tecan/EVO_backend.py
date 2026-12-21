import asyncio
import logging
from abc import ABCMeta, abstractmethod
from typing import (
  Any,
  Dict,
  List,
  Literal,
  Optional,
  Protocol,
  Sequence,
  Tuple,
  TypeVar,
  Union,
)

from pylabrobot.io.usb import USB
from pylabrobot.legacy.liquid_handling.backends.backend import (
  LiquidHandlerBackend,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.errors import (
  TecanError,
  error_code_to_exception,
)
from pylabrobot.legacy.liquid_handling.liquid_classes.tecan import (
  TecanLiquidClass,
  get_liquid_class,
)
from pylabrobot.legacy.liquid_handling.standard import (
  Drop,
  DropTipRack,
  MultiHeadAspirationContainer,
  MultiHeadAspirationPlate,
  MultiHeadDispenseContainer,
  MultiHeadDispensePlate,
  Pickup,
  PickupTipRack,
  ResourceDrop,
  ResourceMove,
  ResourcePickup,
  SingleChannelAspiration,
  SingleChannelDispense,
)
from pylabrobot.resources import (
  Coordinate,
  Liquid,
  Resource,
  TecanPlate,
  TecanPlateCarrier,
  TecanTip,
  TecanTipRack,
  Tip,
  TipSpot,
  Trash,
)

T = TypeVar("T")


class TecanLiquidHandler(LiquidHandlerBackend, metaclass=ABCMeta):
  """
  Abstract base class for Tecan liquid handling robot backends.
  """

  @abstractmethod
  def __init__(
    self,
    packet_read_timeout: int = 120,
    read_timeout: int = 300,
    write_timeout: int = 300,
  ):
    """

    Args:
      packet_read_timeout: The timeout for reading packets from the Tecan machine in seconds.
      read_timeout: The timeout for reading from the Tecan machine in seconds.
    """

    super().__init__()
    self.io = USB(
      human_readable_device_name="Tecan EVO",
      packet_read_timeout=packet_read_timeout,
      read_timeout=read_timeout,
      write_timeout=write_timeout,
      id_vendor=0x0C47,
      id_product=0x4000,
    )

    self._cache: Dict[str, List[Optional[int]]] = {}

  def _assemble_command(self, module: str, command: str, params: List[Optional[int]]) -> str:
    """Assemble a firmware command to the Tecan machine.

    Args:
      module: 2 character module identifier (C5 for LiHa, ...)
      command: 3 character command identifier
      params: list of integer parameters

    Returns:
      A string containing the assembled command.
    """

    cmd = module + command + ",".join(str(a) if a is not None else "" for a in params)
    return f"\02{cmd}\00"

  def parse_response(self, resp: bytes) -> Dict[str, Union[str, int, List[Union[int, str]]]]:
    """Parse a machine response string

    Args:
      resp: The response string to parse.

    Returns:
      A dictionary containing the parsed values.
    """

    s = resp.decode("utf-8", "ignore")
    module = s[1:3]
    ret = int(resp[3]) ^ (1 << 7)
    if ret != 0:
      raise error_code_to_exception(module, ret)

    # below line changed to revie int and str.
    data: List[Union[int, str]] = []
    for x in s[3:-1].split(","):
      if len(x) == 0:  # Skip empty values
        continue
      # RoMa(C1) and LiHa(C5) should only have integer values
      # MCA can return both integers and strings
      data.append(int(x) if x.lstrip("-").isdigit() else x)

    return {"module": module, "data": data}

  async def send_command(
    self,
    module: str,
    command: str,
    params: Optional[List[Optional[int]]] = None,
    write_timeout: Optional[int] = None,
    read_timeout: Optional[int] = None,
    wait=True,
  ):
    """Send a firmware command to the Tecan machine. Caches `set` commands and ignores if
    redundant.

    Args:
      module: 2 character module identifier (C5 for LiHa, ...)
      command: 3 character command identifier
      params: list of integer parameters
      write_timeout: write timeout in seconds. If None, `self.write_timeout` is used.
      read_timeout: read timeout in seconds. If None, `self.read_timeout` is used.
      wait: If True, wait for a response. If False, return `None` immediately after sending.

    Returns:
      A dictionary containing the parsed response, or None if no response was read within `timeout`.
    """

    if command[0] == "S" and params is not None:
      k = module + command
      if k in self._cache and self._cache[k] == params:
        return
      self._cache[k] = params

    cmd = self._assemble_command(module, command, [] if params is None else params)

    await self.io.write(cmd.encode(), timeout=write_timeout)
    if not wait:
      return None

    resp = await self.io.read(timeout=read_timeout)
    return self.parse_response(resp)

  async def setup(self):
    await super().setup()
    await self.io.setup()

  async def stop(self):
    await self.io.stop()


class LiHaDriver(Protocol):
  """Structural interface `EVOBackend` needs from whatever drives the LiHa"""

  async def report_number_tips(self) -> int: ...
  async def report_x_param(self, param: int) -> int: ...
  async def report_y_param(self, param: int) -> List[int]: ...
  async def report_z_param(self, param: int) -> List[int]: ...
  async def set_z_travel_height(self, z: List[Optional[int]]) -> None: ...
  async def position_absolute_all_axis(
    self, x: int, y: int, ys: int, z: List[Optional[int]]
  ) -> None: ...
  async def request_initialized(self) -> Optional[bool]: ...
  async def home(self) -> None: ...
  async def park(self) -> None: ...
  async def aspirate(self, ops: List[SingleChannelAspiration], use_channels: List[int]) -> None: ...
  async def dispense(self, ops: List[SingleChannelDispense], use_channels: List[int]) -> None: ...
  async def pick_up_tips(self, ops: List[Pickup], use_channels: List[int]) -> None: ...
  async def drop_tips(self, ops: List[Drop], use_channels: List[int]) -> None: ...


class EVOBackend(TecanLiquidHandler):
  """
  Interface for the Tecan Freedom EVO series
  """

  LIHA = "C5"
  ROMA = "C1"
  MCA = "W1"
  PNP = "W2"

  def __init__(
    self,
    diti_count: int = 0,
    packet_read_timeout: int = 12,
    read_timeout: int = 60,
    write_timeout: int = 60,
    liha: Literal["syringe", "air"] = "syringe",
    roma_park_x_margin: int = 1500,
    roma_park_y: int = 2000,
    roma_park_z: int = 2464,
    roma_park_r: int = 1800,
    mca_park_x_margin: int = 1500,
    mca_park_y: int = 1000,
  ):
    """Create a new EVO interface.

    Args:
      packet_read_timeout: timeout in seconds for reading a single packet.
      read_timeout: timeout in seconds for reading a full response.
      write_timeout: timeout in seconds for writing a command.
      liha: which LiHa driver to use -- `"syringe"` (XP2000/XP6000 dilutor) or
        `"air"` (Air LiHa / ZaapMotion).
      roma_park_x_margin: distance in 1/10 mm to stay short of the RoMa's
        firmware-reported X range when parking.
      roma_park_y: RoMa park Y position in 1/10 mm.
      roma_park_z: RoMa park Z position in 1/10 mm.
      roma_park_r: RoMa park R (rotation) position in 1/10 mm.
      mca_park_x_margin: as `roma_park_x_margin`, for the MCA.
      mca_park_y: MCA park Y position in 1/10 mm.
    """

    super().__init__(
      packet_read_timeout=packet_read_timeout,
      read_timeout=read_timeout,
      write_timeout=write_timeout,
    )

    self._num_channels: Optional[int] = None
    self.diti_count = diti_count
    # channels [num_channels - diti_count, num_channels) configured for disposable tips

    self._liha_connected: Optional[bool] = None
    self._roma_connected: Optional[bool] = None
    self._pnp_connected: Optional[bool] = None
    self._mca_connected: Optional[bool] = None

    self._z_traversal_height = 210  # mm, the default value for SHZ command
    self._z_roma_traversal_height = (
      68.7  # mm, is what was used to develop this but possibly too low
    )

    self._liha_spec = liha
    self.liha: LiHaDriver
    self._roma_park_x_margin = roma_park_x_margin
    self._roma_park_y = roma_park_y
    self._roma_park_z = roma_park_z
    self._roma_park_r = roma_park_r
    self._mca_park_x_margin = mca_park_x_margin
    self._mca_park_y = mca_park_y

  @property
  def num_channels(self) -> int:
    """The number of pipette channels present on the robot."""

    if self._num_channels is None:
      raise RuntimeError("has not loaded num_channels, forgot to call `setup`?")
    return self._num_channels

  @property
  def liha_connected(self) -> bool:
    """Whether LiHa arm is present on the robot."""

    if self._liha_connected is None:
      raise RuntimeError("liha_connected not set, forgot to call `setup`?")
    return self._liha_connected

  @property
  def roma_connected(self) -> bool:
    """Whether RoMa arm is present on the robot."""

    if self._roma_connected is None:
      raise RuntimeError("roma_connected not set, forgot to call `setup`?")
    return self._roma_connected

  @property
  def num_arms(self) -> int:
    """The RoMa, when it is connected."""
    return 1 if self._roma_connected else 0

  @property
  def pnp_connected(self) -> bool:
    """Whether PnP arm is present on the robot."""

    if self._pnp_connected is None:
      raise RuntimeError("pnp_connected not set, forgot to call `setup`?")
    return self._pnp_connected

  @property
  def mca_connected(self) -> bool:
    """Whether MCA arm is present on the robot."""

    if self._mca_connected is None:
      raise RuntimeError("mca_connected not set, forgot to call `setup`?")
    return self._mca_connected

  def serialize(self) -> dict:
    return {**super().serialize(), **self.io.serialize()}

  async def setup(self):
    """Setup

    Creates a USB connection and finds read/write interfaces, then brings up
    the arms; see `_bring_up`.
    """

    await super().setup()

    if self._liha_spec == "syringe":
      self.liha = LiHa(self, EVOBackend.LIHA)
    elif self._liha_spec == "air":
      self.liha = AirLiHa(self, EVOBackend.LIHA)
    else:
      raise ValueError(f"Unknown liha driver {self._liha_spec!r}")
    self.mca = Mca(self, EVOBackend.MCA)
    self.roma = RoMa(self, EVOBackend.ROMA)

    self._liha_connected, self._mca_connected, self._roma_connected = await self._bring_up(
      [self.liha, self.mca, self.roma]
    )

    self._num_channels = await self.liha.report_number_tips()
    self._x_range = await self.liha.report_x_param(5)
    self._y_range = (await self.liha.report_y_param(5))[0]
    self._z_range = (await self.liha.report_z_param(5))[0]

  async def _bring_up(self, arms: Sequence[Union[LiHaDriver, "EVOArm"]]) -> List[bool]:
    """Initialize the arms that are present, unless they all already are.

    The arms share one rail, so they are brought up together: all are homed
    first, and then parked from right to left. An arm parked before its right
    neighbour is homed could drive into it.

    Args:
      arms: the arms, from left to right along the rail.

    Returns:
      Whether each arm is present.
    """
    states = [await arm.request_initialized() for arm in arms]
    present = [arm for arm, initialized in zip(arms, states) if initialized is not None]
    if False in states:
      for arm in present:
        await arm.home()
      for arm in reversed(present):
        await arm.park()
    return [initialized is not None for initialized in states]

  async def _park_liha(self):
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(45, 1031, 90, [self._z_range] * self.num_channels)

  async def _park_roma(self):
    # Park short of the firmware-reported X range: rail travel differs per deck size.
    roma_x_range = await self.roma.report_x_param(5)
    park_x = max(roma_x_range - self._roma_park_x_margin, 0)
    await self.roma.set_vector_coordinate_position(
      1, park_x, self._roma_park_y, self._roma_park_z, self._roma_park_r, None, 1, 0
    )
    await self.roma.action_move_vector_coordinate_position()

  async def _park_mca(self):
    """Moves the MCA arm to a safe park position to prevent collision."""
    # TODO CHANGE TO USE CORRECT FUNCTIONS

    # Ensure MCA is initialized before moving
    await self.send_command(EVO.MCA, command="PIA")
    await asyncio.sleep(0.5)

    # Raise MCA Z-axis first to avoid collision
    await self.send_command(EVO.MCA, command="PAA", params=[None, None, 2000])  # Raise Z-axis
    await asyncio.sleep(1)

    # Park short of the firmware-reported X range: rail travel differs per deck size.
    mca_x_range = await self.mca.report_x_param(5)
    park_x = max(mca_x_range - self._mca_park_x_margin, 0)
    await self.send_command(EVO.MCA, command="PAA", params=[park_x, self._mca_park_y, None])
    await asyncio.sleep(1)

    # Stop movement to prevent drifting
    await self.send_command(EVO.MCA, command="BMA", params=[0, 0, 0])
    await asyncio.sleep(0.5)

  # ============== LiquidHandlerBackend methods ==============

  async def aspirate(self, ops: List[SingleChannelAspiration], use_channels: List[int]):
    """Aspirate liquid from the specified channels.

    Args:
      ops: The aspiration operations to perform.
      use_channels: The channels to use for the operations.
    """
    await self.liha.aspirate(ops, use_channels)

  async def dispense(self, ops: List[SingleChannelDispense], use_channels: List[int]):
    """Dispense liquid from the specified channels.

    Args:
      ops: The dispense operations to perform.
      use_channels: The channels to use for the dispense operations.
    """
    await self.liha.dispense(ops, use_channels)

  async def pick_up_tips(self, ops: List[Pickup], use_channels: List[int]):
    """Pick up tips from a resource.

    Args:
      ops: The pickup operations to perform.
      use_channels: The channels to use for the pickup operations.
    """
    await self.liha.pick_up_tips(ops, use_channels)

  async def drop_tips(self, ops: List[Drop], use_channels: List[int]):
    """Drops tips.

    Args:
      ops: The drop operations to perform.
      use_channels: The channels to use for the drop operations.
    """
    await self.liha.drop_tips(ops, use_channels)

  async def pick_up_tips96(self, pickup: PickupTipRack):
    raise NotImplementedError("MCA not implemented yet")

  async def drop_tips96(self, drop: DropTipRack):
    raise NotImplementedError("MCA not implemented yet")

  async def aspirate96(
    self, aspiration: Union[MultiHeadAspirationPlate, MultiHeadAspirationContainer]
  ):
    raise NotImplementedError("MCA not implemented yet")

  async def dispense96(self, dispense: Union[MultiHeadDispensePlate, MultiHeadDispenseContainer]):
    raise NotImplementedError("MCA not implemented yet")

  async def pick_up_resource(self, pickup: ResourcePickup):
    # TODO: implement PnP for moving tubes
    assert self.roma_connected

    z_range = await self.roma.report_z_param(5)
    x, y, z = self._roma_positions(
      pickup.resource, pickup.resource.get_location_wrt(self.deck), z_range
    )
    h = int(pickup.resource.get_absolute_size_y() * 10)

    # move to resource
    await self.roma.set_smooth_move_x(1)
    await self.roma.set_fast_speed_x(10000)
    await self.roma.set_fast_speed_y(5000, 1500)
    await self.roma.set_fast_speed_z(1300)
    await self.roma.set_fast_speed_r(5000, 1500)
    await self.roma.set_vector_coordinate_position(1, x, y, z["safe"], 900, None, 1, 0)
    await self.roma.action_move_vector_coordinate_position()
    await self.roma.set_smooth_move_x(0)

    # pick up resource
    await self.roma.position_absolute_g(900)  # TODO: verify
    await self.roma.set_target_window_class(1, 0, 0, 0, 135, 0)
    await self.roma.set_vector_coordinate_position(1, x, y, z["travel"], 900, None, 1, 1)
    # TODO verify z param
    await self.roma.set_vector_coordinate_position(1, x, y, z["end"], 900, None, 1, 0)
    await self.roma.action_move_vector_coordinate_position()
    await self.roma.set_fast_speed_y(3500, 1000)
    await self.roma.set_fast_speed_r(2000, 600)
    await self.roma.set_gripper_params(100, 75)
    await self.roma.grip_plate(h - 100)

  async def move_picked_up_resource(self, move: ResourceMove):
    raise NotImplementedError()

  async def drop_resource(self, drop: ResourceDrop):
    """Drop a resource like a plate or a lid using the integrated robotic arm."""

    z_range = await self.roma.report_z_param(5)
    x, y, z = self._roma_positions(
      drop.resource, drop.resource.get_location_wrt(self.deck), z_range
    )
    xt, yt, zt = self._roma_positions(drop.resource, drop.destination, z_range)

    # move to target
    await self.roma.set_target_window_class(1, 0, 0, 0, 135, 0)
    await self.roma.set_target_window_class(2, 0, 0, 0, 53, 0)
    await self.roma.set_target_window_class(3, 0, 0, 0, 55, 0)
    await self.roma.set_target_window_class(4, 45, 0, 0, 0, 0)
    await self.roma.set_vector_coordinate_position(1, x, y, z["end"], 900, None, 1, 1)
    await self.roma.set_vector_coordinate_position(2, x, y, z["travel"], 900, None, 1, 2)
    await self.roma.set_vector_coordinate_position(3, x, y, z["safe"], 900, None, 1, 3)
    await self.roma.set_vector_coordinate_position(4, xt, yt, zt["safe"], 900, None, 1, 4)
    await self.roma.set_vector_coordinate_position(5, xt, yt, zt["travel"], 900, None, 1, 3)
    await self.roma.set_vector_coordinate_position(6, xt, yt, zt["end"], 900, None, 1, 0)
    await self.roma.action_move_vector_coordinate_position()

    # release resource
    await self.roma.position_absolute_g(900)
    await self.roma.set_fast_speed_y(5000, 1500)
    await self.roma.set_fast_speed_r(5000, 1500)
    await self.roma.set_vector_coordinate_position(1, xt, yt, zt["end"], 900, None, 1, 1)
    await self.roma.set_vector_coordinate_position(2, xt, yt, zt["travel"], 900, None, 1, 2)
    await self.roma.set_vector_coordinate_position(3, xt, yt, zt["safe"], 900, None, 1, 0)
    await self.roma.action_move_vector_coordinate_position()
    await self.roma.set_fast_speed_y(3500, 1000)
    await self.roma.set_fast_speed_r(2000, 600)

  def can_pick_up_tip(self, channel_idx: int, tip: Tip) -> bool:
    if not isinstance(tip, TecanTip):
      return False
    return True

  def _first_valid(self, lst: List[Optional[T]]) -> Tuple[Optional[T], int]:
    """Returns first item in list that is not None"""

    for i, v in enumerate(lst):
      if v is not None:
        return v, i
    return None, -1

  def _bin_use_channels(self, use_channels: List[int]) -> int:
    """Converts use_channels to a binary coded tip representation."""

    b = 0
    for channel in use_channels:
      b += 1 << channel
    return b

  def _liha_xy(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense, Pickup, Drop]],
    use_channels: List[int],
  ) -> Tuple[List[Optional[int]], List[Optional[int]]]:
    """Firmware x and y of each channel for LiHa ops, in 1/10 mm."""
    x_positions: List[Optional[int]] = [None] * self.num_channels
    y_positions: List[Optional[int]] = [None] * self.num_channels
    for op, channel in zip(ops, use_channels):
      location = op.resource.get_location_wrt(self.deck) + op.resource.center()
      x_positions[channel] = int((location.x - 100 + op.offset.x) * 10)
      # Firmware y grows towards the front, deck y towards the back.
      y_positions[channel] = int((346.5 - (location.y + op.offset.y)) * 10)
    return x_positions, y_positions

  def _liha_positions(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense, Pickup, Drop]],
    use_channels: List[int],
    tip_z_offset: Optional[int] = None,
  ) -> Tuple[
    List[Optional[int]],
    List[Optional[int]],
    Dict[str, List[Optional[int]]],
  ]:
    """Creates lists of x, y, and z positions used by LiHa ops.

    Args:
      tip_z_offset: z offset in 1/10 mm to use in place of each op's tip offset, for moves made
        with something other than the op's tip on the channel.
    """

    x_positions, y_positions = self._liha_xy(ops, use_channels)
    z_positions: Dict[str, List[Optional[int]]] = {
      "travel": [None] * self.num_channels,
      "start": [None] * self.num_channels,
      "dispense": [None] * self.num_channels,
      "max": [None] * self.num_channels,
    }

    def get_z_position(z, z_off, tip_length):
      # TODO: simplify z units
      return int(self._z_range - z + z_off * 10 + tip_length)  # TODO: verify z formula

    for i, (op, channel) in enumerate(zip(ops, use_channels)):
      par = ops[i].resource.parent
      if not isinstance(par, (TecanPlate, TecanTipRack)):
        raise ValueError(f"Operation is not supported by resource {par}.")
      # TODO: calculate defaults when z-attribs are not specified
      tip_length = int(ops[i].tip.get_size_z() * 10) if tip_z_offset is None else tip_z_offset
      # z travel seems to only be used for aspiration and dispense right now
      if isinstance(op, (SingleChannelAspiration, SingleChannelDispense)):
        z_positions["travel"][channel] = round(self._z_traversal_height * 10)
      z_positions["start"][channel] = get_z_position(
        par.z_start, par.get_location_wrt(self.deck).z + op.offset.z, tip_length
      )
      z_positions["dispense"][channel] = get_z_position(
        par.z_dispense, par.get_location_wrt(self.deck).z + op.offset.z, tip_length
      )
      z_positions["max"][channel] = get_z_position(
        par.z_max, par.get_location_wrt(self.deck).z + op.offset.z, tip_length
      )

    return x_positions, y_positions, z_positions

  def _roma_positions(
    self, resource: Resource, offset: Coordinate, z_range: int
  ) -> Tuple[int, int, Dict[str, int]]:
    """Creates x, y, and z positions used by RoMa ops."""

    parent = resource.parent  # PlateHolder
    if parent is None:
      raise ValueError(f"Operation is not supported by resource {resource}.")
    parent = parent.parent  # PlateCarrier
    # TODO: this is probably the current plate carrier, not the destination.
    # Also, we should just support any coordinate as the destination.
    if not isinstance(parent, TecanPlateCarrier):
      raise ValueError(f"Operation is not supported by resource {parent}.")

    if (
      parent.roma_x is None
      or parent.roma_y is None
      or parent.roma_z_safe is None
      or parent.roma_z_end is None
    ):
      raise ValueError(f"Operation is not supported by resource {parent}.")
    x_position = int((offset.x - 100) * 10 + parent.roma_x)
    y_position = int((347.1 - (offset.y + resource.get_absolute_size_y())) * 10 + parent.roma_y)
    z_positions = {
      "safe": z_range - int(parent.roma_z_safe),
      "travel": int(self._z_roma_traversal_height * 10),
      "end": z_range - int(parent.roma_z_end - offset.z * 10),
    }

    return x_position, y_position, z_positions


class EVOArm:
  """
  Provides firmware commands for EVO arms. Caches arm positions.
  """

  _pos_cache: Dict[str, int] = {}

  def __init__(self, backend: EVOBackend, module: str):
    self.backend = backend
    self.module = module

  async def read_error_register(self) -> str:
    """Read the error register (REE): one character per axis, `@` for no
    error, `A` for initialization failed, `G` for not initialized."""

    resp = await self.backend.send_command(self.module, command="REE", params=[0])
    data = resp["data"] if resp else None
    return str(data[0]) if data else ""

  async def request_initialized(self) -> Optional[bool]:
    """Whether every axis of this arm reports itself initialized, or None if
    the arm is not present."""

    try:
      errors = await self.read_error_register()
    except TecanError as e:
      if e.error_code == 5:  # device not implemented: no such arm
        return None
      raise
    return errors != "" and not any(c in "AG" for c in errors)

  async def position_initialization_x(self):
    """Reinitializes X-axis of the arm."""

    await self.backend.send_command(module=self.module, command="PIX")

  async def home(self) -> None:
    """Initialize all axes (PIA), then BMX."""

    await self.backend.send_command(self.module, command="PIA")
    await self.backend.send_command(self.module, command="BMX", params=[2])

  async def park(self) -> None:
    """Move a homed arm to where it stays until it is used. The arms to its
    right must be parked."""

    raise NotImplementedError

  async def report_x_param(self, param: int) -> int:
    """Report current parameter for x-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPX", params=[param])
    )["data"]
    return resp[0]

  async def report_y_param(self, param: int) -> List[int]:
    """Report current parameters for y-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPY", params=[param])
    )["data"]
    return resp


class LiHa(EVOArm):
  """
  Provides firmware commands for the LiHa
  """

  # Syringe/dilutor plunger conversion factors.
  STEPS_PER_UL = 3.0
  SPEED_FACTOR = 6.0

  async def initialize_plunger(self, tips):
    """Initializes plunger and valve drive

    Args:
      tips: binary coded tip select
    """
    await self.backend.send_command(module=self.module, command="PID", params=[tips])

  async def report_z_param(self, param: int) -> List[int]:
    """Report current parameters for z-axis.

    Param:
    0   Report current position in 1/10 mm.
    1   Report acceleration in 1/10 mm/s².
    2   Report fast speed in 1/10 mm/s.
    3   Report initialization speed in 1/10 mm.
    4   Report initialization offset in 1/10 mm.
    5   Report actual machine range in 1/10 mm.
    6   Report deviation in encoder increments.
    7   Report every time 0.
    8   Report scale adjust factor.
    9   Report slow speed in 1/10 mm/s.
    10  Report axis scale factor.
    11  Report target position in 1/10 mm.
    12  Report travel position in 1/10 mm.
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPZ", params=[param])
    )["data"]
    return resp

  async def report_number_tips(self) -> int:
    """Report number of tips on arm."""

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RNT", params=[1])
    )["data"]
    return resp[0]

  async def position_absolute_all_axis(self, x: int, y: int, ys: int, z: List[Optional[int]]):
    """Position absolute for all LiHa axes.

    Args:
      x: absolute x position in 1/10 mm, must be in allowed machine range
      y: absolute y position in 1/10 mm, must be in allowed machine range
      ys: absolute y spacing in 1/10 mm, must be between 90 and 380
      z: absolute z position in 1/10 mm for each channel, must be in
         allowed machine range

    Raises:
      TecanError: if moving to the target position causes a collision
    """

    cur_x = EVOArm._pos_cache.setdefault(self.module, await self.report_x_param(0))
    for module, pos in EVOArm._pos_cache.items():
      if module == self.module:
        continue
      if cur_x < x and cur_x < pos < x:  # moving right
        raise TecanError("Invalid command (collision)", self.module, 2)
      if cur_x > x and cur_x > pos > x:
        raise TecanError("Invalid command (collision)", self.module, 2)
      if abs(pos - x) < 1500:
        raise TecanError("Invalid command (collision)", self.module, 2)

    await self.backend.send_command(module=self.module, command="PAA", params=list([x, y, ys] + z))

    EVOArm._pos_cache[self.module] = x

  async def position_valve_logical(self, param: List[Optional[int]]):
    """Position valve logical for each channel.

    Args:
      param: 0 - outlet, 1 - inlet, 2 - bypass
    """

    await self.backend.send_command(module=self.module, command="PVL", params=param)

  async def set_end_speed_plunger(self, speed: List[Optional[int]]):
    """Set end speed for plungers.

    Args:
      speed: speed for each plunger in half step per second, must be between
             5 and 6000
    """

    await self.backend.send_command(module=self.module, command="SEP", params=speed)

  async def move_plunger_relative(self, rel: List[Optional[int]]):
    """Move plunger relative upwards (dispense) or downards (aspirate).

    Args:
      rel: relative position for each plunger in full steps, must be between
           -3150 and 3150
    """

    await self.backend.send_command(module=self.module, command="PPR", params=rel)

  async def set_detection_mode(self, proc: int, sense: int):
    """Set liquid detection mode.

    Args:
      proc: detection procedure (7 for double detection sequential with
            retract and extra submerge)
      sense: conductivity (1 for high)
    """

    await self.backend.send_command(module=self.module, command="SDM", params=[proc, sense])

  async def set_search_speed(self, speed: List[Optional[int]]):
    """Set search speed for liquid search commands.

    Args:
      speed: speed for each channel in 1/10 mm/s, must be between 1 and 1500
    """

    await self.backend.send_command(module=self.module, command="SSL", params=speed)

  async def set_search_retract_distance(self, dist: List[Optional[int]]):
    """Set z-axis retract distance for liquid search commands.

    Args:
      dist: retract distance for each channel in 1/10 mm, must be in allowed
            machine range
    """

    await self.backend.send_command(module=self.module, command="SDL", params=dist)

  async def set_search_submerge(self, dist: List[Optional[int]]):
    """Set submerge for liquid search commands.

    Args:
      dist: submerge distance for each channel in 1/10 mm, must be between
            -1000 and max z range
    """

    await self.backend.send_command(module=self.module, command="SBL", params=dist)

  async def set_search_z_start(self, z: List[Optional[int]]):
    """Set z-start for liquid search commands.

    Args:
      z: start height for each channel in 1/10 mm, must be in allowed machine range
    """

    await self.backend.send_command(module=self.module, command="STL", params=z)

  async def set_search_z_max(self, z: List[Optional[int]]):
    """Set z-max for liquid search commands.

    Args:
      z: max for each channel in 1/10 mm, must be in allowed machine range
    """

    await self.backend.send_command(module=self.module, command="SML", params=z)

  async def set_z_travel_height(self, z):
    """Set z-travel height.

    Args:
      z: travel heights in absolute 1/10 mm for each channel, must be in allowed
         machine range + 20
    """
    await self.backend.send_command(module=self.module, command="SHZ", params=z)

  async def move_detect_liquid(self, channels: int, zadd: List[Optional[int]]):
    """Move tip, detect liquid, submerge.

    Args:
      channels: binary coded tip select
      zadd: required distance to travel downwards in 1/10 mm for each channel,
            must be between 0 and z-start - z-max
    """

    await self.backend.send_command(
      module=self.module,
      command="MDT",
      params=[channels] + [None] * 3 + zadd,
    )

  async def set_slow_speed_z(self, speed: List[Optional[int]]):
    """Set slow speed for z.

    Args:
      speed: speed in 1/10 mm/s for each channel, must be between 1 and 4000
    """

    await self.backend.send_command(module=self.module, command="SSZ", params=speed)

  async def set_tracking_distance_z(self, rel: List[Optional[int]]):
    """Set z-axis relative tracking distance used by dispense and aspirate.

    Args:
      rel: relative value in 1/10 mm for each channel, must be between
            -2100 and 2100
    """

    await self.backend.send_command(module=self.module, command="STZ", params=rel)

  async def move_tracking_relative(self, rel: List[Optional[int]]):
    """Move tracking relative. Starts the z-drives and dilutors simultaneously
        to achieve a synchronous tracking movement.

    Args:
      rel: relative position for each plunger in full steps, must be between
           -3150 and 3150
    """

    await self.backend.send_command(module=self.module, command="MTR", params=rel)

  async def move_absolute_z(self, z: List[Optional[int]]):
    """Position absolute with slow speed z-axis

    Args:
      z: absolute position in 1/10 mm for each channel, must be in
         allowed machine range
    """

    await self.backend.send_command(module=self.module, command="MAZ", params=z)

  async def set_stop_speed_plunger(self, speed: List[Optional[int]]):
    """Set stop speed for plungers

    Args:
      speed: speed for each plunger in half step per second, must be between
             50 and 2700
    """

    await self.backend.send_command(module=self.module, command="SPP", params=speed)

  async def get_disposable_tip(self, tips, z_start, z_search):
    """Picks up tips

    Args:
      tips: binary coded tip select
      z_start: position in 1/10 mm where searching begins
      z_search: search distance in 1/10 mm, range within a tip must be found
    """

    await self.backend.send_command(
      module=self.module,
      command="AGT",
      params=[tips, z_start, z_search, 0],
    )

  async def discard_disposable_tip_high(self, tips):
    """Drops tips
    Discards at the Z-axes initialization height
    Args:
      tips: binary coded tip select
    """

    await self.backend.send_command(module=self.module, command="ADT", params=[tips])

  async def _drop_disposable_tip(self, tips, discard_height):
    """Drops tips
    Discards at a variable Z-axis initialization height

    Args:
      tips: binary coded tip select
      discard_height: binary. 0 above tip rack, 1 in tip rack
    """

    await self.backend.send_command(
      module=self.module, command="AST", params=[tips, discard_height]
    )

  # ============== LiHaDriver methods ==============

  async def _prime_plungers(self) -> None:
    """Initialize the plungers. Assumes wash station assigned at rail 1."""
    n = await self.report_number_tips()
    z_range = (await self.report_z_param(5))[0]
    await self.set_z_travel_height([z_range] * n)
    await self.position_absolute_all_axis(45, 1031, 90, [1200] * n)
    await self.initialize_plunger(self.backend._bin_use_channels(list(range(n))))
    await self.position_valve_logical([1] * n)
    await self.move_plunger_relative([100] * n)
    await self.position_valve_logical([0] * n)
    await self.set_end_speed_plunger([1800] * n)
    await self.move_plunger_relative([-100] * n)
    await self.position_absolute_all_axis(45, 1031, 90, [z_range] * n)

  async def park(self) -> None:
    """Prime the plungers over the wash station and stay there, raised."""
    await self.position_initialization_x()
    await self._prime_plungers()

  async def aspirate(
    self, ops: List[SingleChannelAspiration], use_channels: List[int]
  ):  # TODO: pass in operation parameters to override TecanLiquidClass defaults
    """Aspirate liquid from the specified channels.

    Args:
      ops: The aspiration operations to perform.
      use_channels: The channels to use for the operations.
    """
    backend = self.backend

    # Get positions including offsets
    x_positions, y_positions, z_positions = backend._liha_positions(ops, use_channels)

    tecan_liquid_classes = [
      get_liquid_class(
        target_volume=op.volume,
        liquid_class=Liquid.WATER,
        tip_type=op.tip.tip_type,
      )
      if isinstance(op.tip, TecanTip)
      else None
      for op in ops
    ]

    ys = int(ops[0].resource.get_absolute_size_y() * 10)
    zadd: List[Optional[int]] = [0] * backend.num_channels
    for i, channel in enumerate(use_channels):
      par = ops[i].resource.parent
      if par is None:
        continue
      if not isinstance(par, TecanPlate):
        raise ValueError(f"Operation is not supported by resource {par}.")
      # TODO: calculate defaults when area is not specified
      zadd[channel] = round(ops[i].volume / par.area * 10)

    # moves such that first channel is over first location
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [z if z else backend._z_range for z in z_positions["travel"]],
    )
    # TODO check channel positions match resource positions

    # aspirate airgap
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "lag")
    if any(ppr):
      await self.position_valve_logical(pvl)
      await self.set_end_speed_plunger(sep)
      await self.move_plunger_relative(ppr)

    # perform liquid level detection
    # TODO: verify for other liquid detection modes
    if any(tlc.aspirate_lld if tlc is not None else None for tlc in tecan_liquid_classes):
      tlc, _ = backend._first_valid(tecan_liquid_classes)
      assert tlc is not None
      detproc = tlc.lld_mode  # must be same for all channels?
      sense = tlc.lld_conductivity
      await self.set_detection_mode(detproc, sense)
      ssl, sdl, sbl = self._liquid_detection(use_channels, tecan_liquid_classes)
      await self.set_search_speed(ssl)
      await self.set_search_retract_distance(sdl)
      await self.set_search_z_start(z_positions["start"])
      await self.set_search_z_max(list(z if z else backend._z_range for z in z_positions["max"]))
      await self.set_search_submerge(sbl)
      shz = [min(z for z in z_positions["travel"] if z)] * backend.num_channels  # TODO: max?
      await self.set_z_travel_height(shz)
      await self.move_detect_liquid(backend._bin_use_channels(use_channels), zadd)
      await self.set_z_travel_height([backend._z_range] * backend.num_channels)

    # aspirate + retract
    # SSZ: z_add / (vol / asp_speed)
    zadd = [min(z, 32) if z else None for z in zadd]
    ssz, sep, stz, mtr, ssz_r = self._aspirate_action(ops, use_channels, tecan_liquid_classes, zadd)
    await self.set_slow_speed_z(ssz)
    await self.set_end_speed_plunger(sep)
    await self.set_tracking_distance_z(stz)
    await self.move_tracking_relative(mtr)
    await self.set_slow_speed_z(ssz_r)
    await self.move_absolute_z(z_positions["start"])  # TODO: use retract_position and offset

    # aspirate airgap
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "tag")
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    await self.move_plunger_relative(ppr)

  async def dispense(self, ops: List[SingleChannelDispense], use_channels: List[int]):
    """Dispense liquid from the specified channels.

    Args:
      ops: The dispense operations to perform.
      use_channels: The channels to use for the dispense operations.
    """
    backend = self.backend

    x_positions, y_positions, z_positions = backend._liha_positions(ops, use_channels)
    ys = int(ops[0].resource.get_absolute_size_y() * 10)

    tecan_liquid_classes = [
      get_liquid_class(
        target_volume=op.volume,
        liquid_class=Liquid.WATER,
        tip_type=op.tip.tip_type,
      )
      if isinstance(op.tip, TecanTip)
      else None
      for op in ops
    ]

    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([z if z else backend._z_range for z in z_positions["travel"]])
    await self.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [z if z else backend._z_range for z in z_positions["dispense"]],
    )

    sep, spp, stz, mtr = self._dispense_action(ops, use_channels, tecan_liquid_classes)
    await self.set_end_speed_plunger(sep)
    await self.set_stop_speed_plunger(spp)
    await self.set_tracking_distance_z(stz)
    await self.move_tracking_relative(mtr)

  async def pick_up_tips(self, ops: List[Pickup], use_channels: List[int]):
    """Pick up tips from a resource.

    Args:
      ops: The pickup operations to perform.
      use_channels: The channels to use for the pickup operations.
    """
    backend = self.backend

    assert min(use_channels) >= backend.num_channels - backend.diti_count, (
      f"DiTis can only be configured for the last {backend.diti_count} channels"
    )

    # Get positions including offsets
    x_positions, y_positions, z_positions = backend._liha_positions(ops, use_channels)

    # move channels
    ys = int(ops[0].resource.get_absolute_size_y() * 10)
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x, y - yi * ys, ys, [backend._z_range] * backend.num_channels
    )

    # aspirate airgap
    pvl: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    ppr: List[Optional[int]] = [None] * backend.num_channels
    for channel in use_channels:
      pvl[channel] = 0
      sep[channel] = int(70 * self.SPEED_FACTOR)
      ppr[channel] = int(10 * self.STEPS_PER_UL)
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    await self.move_plunger_relative(ppr)

    # get tips
    first_z_start, _ = backend._first_valid(z_positions["start"])
    assert first_z_start is not None, "Could not find a valid z_start position"
    await self.get_disposable_tip(backend._bin_use_channels(use_channels), first_z_start - 227, 210)

  async def drop_tips(self, ops: List[Drop], use_channels: List[int]):
    """Drops tips.

    Args:
      ops: The drop operations to perform.
      use_channels: The channels to use for the drop operations.
    """
    backend = self.backend

    assert min(use_channels) >= backend.num_channels - backend.diti_count, (
      f"DiTis can only be configured for the last {backend.diti_count} channels"
    )
    assert all(isinstance(op.resource, (Trash, TipSpot)) for op in ops), (
      "Must drop in waste container or tip rack"
    )

    # Get positions including offsets
    x_positions, y_positions, _ = backend._liha_positions(ops, use_channels)

    # move channels
    ys = int(ops[0].resource.get_absolute_size_y() * 10)  # was 90
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [backend._z_range] * backend.num_channels,
    )

    # TODO check channel positions match resource positions for z-axis
    await self._drop_disposable_tip(backend._bin_use_channels(use_channels), discard_height=0)

  # ============== Private math helpers ==============

  def _aspirate_airgap(
    self,
    use_channels: List[int],
    tecan_liquid_classes: List[Optional[TecanLiquidClass]],
    airgap: str,
  ) -> Tuple[List[Optional[int]], List[Optional[int]], List[Optional[int]]]:
    """Creates parameters used to aspirate airgaps.

    Args:
      airgap: `lag` for leading airgap, `tag` for trailing airgap.

    Returns:
      pvl: position_valve_logical
      sep: set_end_speed_plunger
      ppr: move_plunger_relative
    """

    pvl: List[Optional[int]] = [None] * self.backend.num_channels
    sep: List[Optional[int]] = [None] * self.backend.num_channels
    ppr: List[Optional[int]] = [None] * self.backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      assert tlc is not None
      pvl[channel] = 0
      if airgap == "lag":
        sep[channel] = int(tlc.aspirate_lag_speed * self.SPEED_FACTOR)
        ppr[channel] = int(tlc.aspirate_lag_volume * self.STEPS_PER_UL)
      elif airgap == "tag":
        sep[channel] = int(tlc.aspirate_tag_speed * self.SPEED_FACTOR)
        ppr[channel] = int(tlc.aspirate_tag_volume * self.STEPS_PER_UL)

    return pvl, sep, ppr

  def _liquid_detection(
    self,
    use_channels: List[int],
    tecan_liquid_classes: List[Optional[TecanLiquidClass]],
  ) -> Tuple[List[Optional[int]], List[Optional[int]], List[Optional[int]]]:
    """Creates parameters use for liquid detection.

    Returns:
      ssl: set_search_speed
      sdl: set_search_retract_distance
      sbl: set_search_submerge
    """

    ssl: List[Optional[int]] = [None] * self.backend.num_channels
    sdl: List[Optional[int]] = [None] * self.backend.num_channels
    sbl: List[Optional[int]] = [None] * self.backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      assert tlc is not None
      ssl[channel] = int(tlc.lld_speed * 10)
      sdl[channel] = int(tlc.lld_distance * 10)
      sbl[channel] = int(tlc.aspirate_lld_offset * 10)

    return ssl, sdl, sbl

  def _aspirate_action(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense]],
    use_channels: List[int],
    tecan_liquid_classes: List[Optional[TecanLiquidClass]],
    zadd: List[Optional[int]],
  ) -> Tuple[
    List[Optional[int]],
    List[Optional[int]],
    List[Optional[int]],
    List[Optional[int]],
    List[Optional[int]],
  ]:
    """Creates parameters used for aspiration action.

    Args:
      zadd: distance moved while aspirating

    Returns:
      ssz: set_slow_speed_z
      sep: set_end_speed_plunger
      stz: set_tracking_distance_z
      mtr: move_tracking_relative
      ssz_r: set_slow_speed_z retract
    """

    ssz: List[Optional[int]] = [None] * self.backend.num_channels
    sep: List[Optional[int]] = [None] * self.backend.num_channels
    stz: List[Optional[int]] = [-z if z else None for z in zadd]  # TODO: verify max cutoff
    mtr: List[Optional[int]] = [None] * self.backend.num_channels
    ssz_r: List[Optional[int]] = [None] * self.backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      z = zadd[channel]
      assert tlc is not None and z is not None
      flow_rate = ops[i].flow_rate or tlc.aspirate_speed
      sep[channel] = int(flow_rate * self.SPEED_FACTOR)
      ssz[channel] = round(z * flow_rate / ops[i].volume)
      volume = tlc.compute_corrected_volume(ops[i].volume)
      mtr[channel] = round(volume * self.STEPS_PER_UL)
      ssz_r[channel] = int(tlc.aspirate_retract_speed * 10)

    return ssz, sep, stz, mtr, ssz_r

  def _dispense_action(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense]],
    use_channels: List[int],
    tecan_liquid_classes: List[Optional[TecanLiquidClass]],
  ) -> Tuple[
    List[Optional[int]],
    List[Optional[int]],
    List[Optional[int]],
    List[Optional[int]],
  ]:
    """Creates parameters used for dispense action.

    Returns:
      sep: set_end_speed_plunger
      spp: set_stop_speed_plunger
      stz: set_tracking_distance_z
      mtr: move_tracking_relative
    """

    sep: List[Optional[int]] = [None] * self.backend.num_channels
    spp: List[Optional[int]] = [None] * self.backend.num_channels
    stz: List[Optional[int]] = [None] * self.backend.num_channels
    mtr: List[Optional[int]] = [None] * self.backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      assert tlc is not None
      flow_rate = ops[i].flow_rate or tlc.dispense_speed
      sep[channel] = int(flow_rate * self.SPEED_FACTOR)
      spp[channel] = int(tlc.dispense_breakoff * self.SPEED_FACTOR)
      stz[channel] = 0
      volume = (
        tlc.compute_corrected_volume(ops[i].volume)
        + tlc.aspirate_lag_volume
        + tlc.aspirate_tag_volume
      )
      mtr[channel] = -round(volume * self.STEPS_PER_UL)

    return sep, spp, stz, mtr


logger = logging.getLogger(__name__)


class ZaapMotion:
  """Commands for the Air LiHa's ZaapMotion BLDC motor controllers, sent via
  the transparent T2x pipeline (one controller per tip, 8 total): boot exit,
  motor configuration, safety module enable and force mode.
  """

  # Motor configuration EVOware sends each controller. Same for all 8 tips.
  CONFIG_COMMANDS = [
    "CFE 255,500",
    "CAD ADCA,0,12.5",
    "CAD ADCB,1,12.5",
    "EDF1",
    "EDF4",
    "CDO 11",
    "EDF5",
    "SIC 10,5",
    "SEA ADD,H,4,STOP,1,0,0",
    "CMTBLDC,1",
    "CETQEP2,256,R",
    "CECPOS,QEP2",
    "CECCUR,QEP2",
    "CEE OFF",
    "STL80",
    "SVL12,8,16",
    "SVL24,20,28",
    "SCL1,900,3.5",
    "SCE HOLD,500",
    "SCE MOVE,500",
    "CIR0",
    "PIDHOLD,D,1.2,1,-1,0.003,0,0,OFF",
    "PIDMOVE,D,0.8,1,-1,0.004,0,0,OFF",
    "PIDHOLD,Q,1.2,1,-1,0.003,0,0,OFF",
    "PIDMOVE,Q,0.8,1,-1,0.004,0,0,OFF",
    "PIDHOLD,POS,0.2,1,-1,0.02,4,0,OFF",
    "PIDMOVE,POS,0.35,1,-1,0.1,3,0,OFF",
    "PIDSPDELAY,0",
    "SFF 0.045,0.4,0.041",
    "SES 0",
    "SPO0",
    "SIA 0.01, 0.28, 0.0",
    "WRP",
  ]

  SFR_ACTIVE = 133120  # high force ramp during plunger movement
  SFR_IDLE = 3752  # low force ramp at rest
  SDP_DEFAULT = 1400  # default dispense parameter

  def __init__(self, backend: EVOBackend, module: str = EVOBackend.LIHA):
    """Create the controllers of the LiHa at `module`."""
    self.backend = backend
    self.module = module

  async def _send(self, tip: int, command: str) -> Any:
    """Send a command to one controller, 0-indexed from the back."""
    return await self.backend.send_command(self.module, command=f"T2{tip}{command}")

  async def exit_boot_mode(self, tip: int) -> None:
    """Leave the bootloader for the application firmware (X)."""
    await self._send(tip, "X")

  async def read_firmware_version(self, tip: int) -> str:
    """Read the firmware version (RFV); it contains `BOOT` in the bootloader."""
    resp = await self._send(tip, "RFV")
    return str(resp["data"][0]) if resp and resp.get("data") else ""

  async def read_config_status(self, tip: int) -> None:
    """Check the configuration (RCS); raises if the controller has none."""
    await self._send(tip, "RCS")

  async def set_force_ramp(self, tip: int, value: int) -> None:
    """Set the force ramp (SFR)."""
    await self._send(tip, f"SFR{value}")

  async def set_force_mode(self, tip: int) -> None:
    """Turn force mode on (SFP)."""
    await self._send(tip, "SFP1")

  async def set_default_position(self, tip: int, value: int) -> None:
    """Set the default dispense parameter (SDP)."""
    await self._send(tip, f"SDP{value}")

  async def configure_motor(self, tip: int, command: str) -> None:
    """Send one of `CONFIG_COMMANDS`."""
    await self._send(tip, command)

  async def set_sdo(self, param: str) -> None:
    """Write a service data object (SDO)."""
    await self.backend.send_command(self.module, command=f"T23SDO{param}")

  async def configure(self) -> None:
    """Exit boot mode and configure all 8 motor controllers.

    Each controller boots into bootloader mode (XP2-BOOT) after power cycle.
    This sends the 'X' command to jump to application firmware, then sends
    the config sequence (PID gains, current limits, encoder config).
    Already-configured tips (RCS returns OK) are skipped.
    """
    all_failed_tips = []
    for tip in range(8):
      try:
        firmware = await self.read_firmware_version(tip)
      except TecanError:
        firmware = ""

      if "BOOT" in str(firmware):
        logger.info("ZaapMotion tip %d in boot mode, sending exit command", tip + 1)
        await self.exit_boot_mode(tip)
        await asyncio.sleep(1)

        try:
          firmware = await self.read_firmware_version(tip)
        except TecanError:
          firmware = ""

        if "BOOT" in str(firmware):
          raise TecanError(f"ZaapMotion tip {tip + 1} failed to exit boot mode", "C5", 1)

      try:
        await self.read_config_status(tip)
        logger.info("ZaapMotion tip %d already configured, skipping", tip + 1)
        continue
      except TecanError:
        pass  # not configured, proceed with config

      logger.info("Configuring ZaapMotion tip %d (%d commands)", tip + 1, len(self.CONFIG_COMMANDS))
      failures = 0
      for cmd in self.CONFIG_COMMANDS:
        try:
          await self.configure_motor(tip, cmd)
        except TecanError as e:
          failures += 1
          logger.warning("ZaapMotion tip %d config command '%s' failed: %s", tip + 1, cmd, e)

      if failures == len(self.CONFIG_COMMANDS):
        all_failed_tips.append(tip + 1)

    if all_failed_tips:
      raise TecanError(
        f"ZaapMotion controllers not responding (tips {all_failed_tips}). "
        "Power cycle the EVO and try again.",
        "C5",
        5,
      )

  async def enable_safety_module(self) -> None:
    """Send safety module commands to enable motor power."""
    try:
      await self.backend.send_command("O1", command="SPN")
      await self.backend.send_command("O1", command="SPS3")
    except TecanError as e:
      logger.warning("Safety module command failed: %s", e)

  async def pre_init(self) -> None:
    """Exit boot mode, configure motor controllers, and enable safety module
    power. Must complete before PIX -- the controllers reject axis init
    while still in bootloader mode.
    """
    await self.configure()
    await self.enable_safety_module()
    try:
      await self.set_sdo("11,1")
    except TecanError:
      pass  # rejected when already in app mode

  async def force_on(self) -> None:
    """Enable ZaapMotion force mode before plunger operations."""
    for tip in range(8):
      await self.set_force_ramp(tip, self.SFR_ACTIVE)
    for tip in range(8):
      await self.set_force_mode(tip)

  async def force_off(self) -> None:
    """Restore ZaapMotion to idle after plunger operations."""
    for tip in range(8):
      await self.set_force_ramp(tip, self.SFR_IDLE)
    for tip in range(8):
      await self.set_default_position(tip, self.SDP_DEFAULT)


class AirLiHa(EVOArm):
  """Air LiHa driver: air displacement pipetting via ZaapMotion BLDC motor
  controllers, where `LiHa` drives XP2000/XP6000 syringe dilutors.

  Use via `EVOBackend(liha="air")`.
  """

  # Air LiHa plunger conversion factors.
  STEPS_PER_UL = 106.4
  SPEED_FACTOR = 213.0

  # Z of the bare tip cone (Tecan's "DiTi adapter") relative to the reference tip that
  # resource z heights and DiTi offsets are given for, in 1/10 mm: -50.0 mm in the Instrument
  # Software Manual (doc 392888, Air LiHa tip types, Tab. 8-23).
  CONE_Z_OFFSET = -500

  def __init__(self, backend: EVOBackend, module: str = EVOBackend.LIHA):
    """Create the driver and that of its motor controllers."""
    super().__init__(backend, module)
    self.zaapmotion = ZaapMotion(backend, module)

  # ============== Firmware command wrappers ==============

  async def report_z_param(self, param: int) -> List[int]:
    """Report the z parameters of all channels (RPZ): 0 for the positions, 5 for the ranges."""
    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPZ", params=[param])
    )["data"]
    return resp

  async def report_number_tips(self) -> int:
    """Report the number of channels (RNT)."""
    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RNT", params=[1])
    )["data"]
    return resp[0]

  async def position_absolute_all_axis(self, x: int, y: int, ys: int, z: List[Optional[int]]):
    """Move to x, y with channel spacing ys, then lower to z (PAA), in 1/10 mm."""
    cur_x = EVOArm._pos_cache.setdefault(self.module, await self.report_x_param(0))
    for module, pos in EVOArm._pos_cache.items():
      if module == self.module:
        continue
      if cur_x < x and cur_x < pos < x:  # moving right
        raise TecanError("Invalid command (collision)", self.module, 2)
      if cur_x > x and cur_x > pos > x:
        raise TecanError("Invalid command (collision)", self.module, 2)
      if abs(pos - x) < 1500:
        raise TecanError("Invalid command (collision)", self.module, 2)

    await self.backend.send_command(module=self.module, command="PAA", params=list([x, y, ys] + z))

    EVOArm._pos_cache[self.module] = x

  async def position_valve_logical(self, param: List[Optional[int]]):
    """Set the valve positions (PVL)."""
    await self.backend.send_command(module=self.module, command="PVL", params=param)

  async def set_end_speed_plunger(self, speed: List[Optional[int]]):
    """Set the plunger end speeds (SEP), in half steps/s."""
    await self.backend.send_command(module=self.module, command="SEP", params=speed)

  async def move_plunger_relative(self, rel: List[Optional[int]]):
    """Move the plungers relative to where they are (PPR), in full steps."""
    await self.backend.send_command(module=self.module, command="PPR", params=rel)

  async def set_detection_mode(self, proc: int, sense: int):
    """Set the liquid detection procedure and sensitivity (SDM)."""
    await self.backend.send_command(module=self.module, command="SDM", params=[proc, sense])

  async def set_search_speed(self, speed: List[Optional[int]]):
    """Set the liquid search speeds (SSL), in 1/10 mm/s."""
    await self.backend.send_command(module=self.module, command="SSL", params=speed)

  async def set_search_retract_distance(self, dist: List[Optional[int]]):
    """Set how far to retract after detection (SDL), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="SDL", params=dist)

  async def set_search_submerge(self, dist: List[Optional[int]]):
    """Set how far to submerge after detection (SBL), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="SBL", params=dist)

  async def set_search_z_start(self, z: List[Optional[int]]):
    """Set where the liquid search starts (STL), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="STL", params=z)

  async def set_search_z_max(self, z: List[Optional[int]]):
    """Set the lowest z of the liquid search (SML), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="SML", params=z)

  async def set_z_travel_height(self, z: List[Optional[int]]):
    """Set the z at which the channels travel (SHZ), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="SHZ", params=z)

  async def move_detect_liquid(self, channels: int, zadd: List[Optional[int]]):
    """Search for liquid with the selected channels (MDT)."""
    await self.backend.send_command(
      module=self.module,
      command="MDT",
      params=[channels] + [None] * 3 + zadd,
    )

  async def set_slow_speed_z(self, speed: List[Optional[int]]):
    """Set the slow z speeds (SSZ), in 1/10 mm/s."""
    await self.backend.send_command(module=self.module, command="SSZ", params=speed)

  async def set_tracking_distance_z(self, rel: List[Optional[int]]):
    """Set how far z follows the liquid during a plunger move (STZ), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="STZ", params=rel)

  async def move_tracking_relative(self, rel: List[Optional[int]]):
    """Move the plungers while z follows the liquid (MTR), in full steps."""
    await self.backend.send_command(module=self.module, command="MTR", params=rel)

  async def move_absolute_z(self, z: List[Optional[int]]):
    """Move the channels to z at the slow speeds (MAZ), in 1/10 mm."""
    await self.backend.send_command(module=self.module, command="MAZ", params=z)

  async def set_stop_speed_plunger(self, speed: List[Optional[int]]):
    """Set the plunger stop speeds (SPP), in half steps/s."""
    await self.backend.send_command(module=self.module, command="SPP", params=speed)

  async def get_disposable_tip(self, tips, z_start, z_search):
    """Pick up tips with the selected channels (AGT), searching down from z_start."""
    await self.backend.send_command(
      module=self.module,
      command="AGT",
      params=[tips, z_start, z_search, 0],
    )

  async def _drop_disposable_tip(self, tips, discard_height):
    """Drop the tips of the selected channels where they are (AST)."""
    await self.backend.send_command(
      module=self.module, command="AST", params=[tips, discard_height]
    )

  async def discard_disposable_tip_high(self, tips):
    """Drops tips at the Z-axes initialization height (ADT).

    Args:
      tips: binary coded tip select
    """
    await self.backend.send_command(module=self.module, command="ADT", params=[tips])

  # ============== Setup ==============

  async def _prime_plungers(self) -> None:
    """Initialize the plungers. Assumes wash station assigned at rail 1."""
    n = await self.report_number_tips()
    z_range = (await self.report_z_param(5))[0]
    await self.set_z_travel_height([z_range] * n)
    await self.position_absolute_all_axis(45, 1031, 90, [1200] * n)
    await self.backend.send_command(
      module=self.module,
      command="PID",
      params=[self.backend._bin_use_channels(list(range(n)))],
    )
    await self.position_valve_logical([1] * n)
    await self.move_plunger_relative([100] * n)
    await self.position_valve_logical([0] * n)
    await self.set_end_speed_plunger([1800] * n)
    await self.move_plunger_relative([-100] * n)
    await self.position_absolute_all_axis(45, 1031, 90, [z_range] * n)

  async def home(self) -> None:
    """Bring the ZaapMotion controllers out of boot mode before PIA: they
    reject axis init while in the bootloader."""
    await self.zaapmotion.pre_init()
    await super().home()

  async def park(self) -> None:
    """Prime the plungers over the wash station and stay there, raised."""
    await self.position_initialization_x()
    await self._prime_plungers()

  async def position_plunger_absolute(self, positions: List[Optional[int]]) -> None:
    """Move plunger to absolute position (PPA).

    Args:
      positions: absolute plunger position in full steps per channel (0-3150).
                 0 = fully dispensed, 3150 = fully aspirated.
    """
    await self.backend.send_command(module=self.module, command="PPA", params=positions)

  async def set_disposable_tip_params(self, mode: int, z_discard: int, z_retract: int) -> None:
    """Set disposable tip discard parameters (SDT).

    Args:
      mode: 0 = discard above rack, 1 = discard in rack
      z_discard: Z discard distance in 1/10 mm
      z_retract: Z retract distance in 1/10 mm
    """
    await self.backend.send_command(
      module=self.module, command="SDT", params=[mode, z_discard, z_retract]
    )

  async def _perform_mix(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense]],
    use_channels: List[int],
  ) -> None:
    """Perform mix cycles at the current tip position, using each channel's
    own Mix parameters (volume, repetitions, flow_rate).
    """
    backend = self.backend
    pvl: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    steps: List[Optional[int]] = [None] * backend.num_channels
    repetitions: List[int] = [0] * backend.num_channels
    has_mix = False

    for i, channel in enumerate(use_channels):
      mix = ops[i].mix
      if mix is None:
        continue
      has_mix = True
      pvl[channel] = 0  # outlet
      sep[channel] = int(mix.flow_rate * self.SPEED_FACTOR)
      steps[channel] = int(mix.volume * self.STEPS_PER_UL)
      repetitions[channel] = mix.repetitions

    if not has_mix:
      return

    await self.zaapmotion.force_on()
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    for rep in range(max(repetitions)):
      ppr_asp = [steps[ch] if repetitions[ch] > rep else None for ch in range(backend.num_channels)]
      ppr_disp = [-p if p is not None else None for p in ppr_asp]
      await self.move_plunger_relative(ppr_asp)
      await self.move_plunger_relative(ppr_disp)
    await self.zaapmotion.force_off()

  async def _perform_blow_out(
    self, ops: List[SingleChannelDispense], use_channels: List[int]
  ) -> None:
    """Push extra air volume after dispense to expel remaining liquid."""
    backend = self.backend
    pvl: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    ppr: List[Optional[int]] = [None] * backend.num_channels
    has_blowout = False

    for i, channel in enumerate(use_channels):
      bov = ops[i].blow_out_air_volume
      if bov is not None and bov > 0:
        has_blowout = True
        pvl[channel] = 0
        sep[channel] = int(100 * self.SPEED_FACTOR)
        ppr[channel] = -int(bov * self.STEPS_PER_UL)

    if not has_blowout:
      return

    await self.zaapmotion.force_on()
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    await self.move_plunger_relative(ppr)
    await self.zaapmotion.force_off()

  def _channel_spacing(
    self, ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense]]
  ) -> int:
    """Y spacing of the channels in 1/10 mm: the plate's row pitch, or the well size for a
    plate with a single row."""
    plate = ops[0].resource.parent
    if isinstance(plate, TecanPlate) and plate.num_items_y > 1:
      return int(plate.item_dy * 10)
    return int(ops[0].resource.get_absolute_size_y() * 10)

  async def aspirate(self, ops: List[SingleChannelAspiration], use_channels: List[int]):
    """Aspirate with the given channels: see `EVOBackend.aspirate`."""
    backend = self.backend
    x_positions, y_positions, z_positions = backend._liha_positions(ops, use_channels)

    tecan_liquid_classes = [
      get_liquid_class(
        target_volume=op.volume,
        liquid_class=Liquid.WATER,
        tip_type=op.tip.tip_type,
      )
      if isinstance(op.tip, TecanTip)
      else None
      for op in ops
    ]

    ys = self._channel_spacing(ops)
    zadd: List[Optional[int]] = [0] * backend.num_channels
    for i, channel in enumerate(use_channels):
      par = ops[i].resource.parent
      if par is None:
        continue
      if not isinstance(par, TecanPlate):
        raise ValueError(f"Operation is not supported by resource {par}.")
      zadd[channel] = round(ops[i].volume / par.area * 10)  # type: ignore[call-overload]

    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None

    z_travel: List[Optional[int]] = [backend._z_range] * backend.num_channels
    z_aspirate = z_positions["start"]
    z_asp_max = z_positions["max"]

    await self.set_z_travel_height(z_travel)
    await self.position_absolute_all_axis(x, y - yi * ys, ys, z_travel)

    # Aspirate leading airgap (with force mode)
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "lag")
    if any(ppr):
      await self.zaapmotion.force_on()
      await self.position_valve_logical(pvl)
      await self.set_end_speed_plunger(sep)
      await self.move_plunger_relative(ppr)
      await self.zaapmotion.force_off()

    # Liquid level detection
    if any(tlc.aspirate_lld if tlc is not None else None for tlc in tecan_liquid_classes):
      tlc, _ = backend._first_valid(tecan_liquid_classes)
      assert tlc is not None
      detproc = tlc.lld_mode
      sense = tlc.lld_conductivity
      await self.set_detection_mode(detproc, sense)
      ssl, sdl, sbl = self._liquid_detection(use_channels, tecan_liquid_classes)
      await self.set_search_speed(ssl)
      await self.set_search_retract_distance(sdl)
      await self.set_search_z_start([z if z is not None else backend._z_range for z in z_aspirate])
      await self.set_search_z_max([z if z is not None else backend._z_range for z in z_asp_max])
      await self.set_search_submerge(sbl)
      shz: List[Optional[int]] = [min(z for z in z_travel if z)] * backend.num_channels
      await self.set_z_travel_height(shz)
      await self.move_detect_liquid(backend._bin_use_channels(use_channels), zadd)
      await self.set_z_travel_height([backend._z_range] * backend.num_channels)

    # Aspirate + retract (with force mode)
    zadd = [min(z, 32) if z else None for z in zadd]
    ssz, sep, stz, mtr, ssz_r = self._aspirate_action(ops, use_channels, tecan_liquid_classes, zadd)
    await self.set_slow_speed_z(ssz)
    await self.zaapmotion.force_on()
    await self.set_end_speed_plunger(sep)
    await self.set_tracking_distance_z(stz)
    await self.move_tracking_relative(mtr)
    await self.zaapmotion.force_off()
    await self.set_slow_speed_z(ssz_r)
    await self.move_absolute_z(z_aspirate)  # retract to aspirate start height

    # Aspirate trailing airgap (with force mode)
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "tag")
    await self.zaapmotion.force_on()
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    await self.move_plunger_relative(ppr)
    await self.zaapmotion.force_off()

    # Post-aspirate mix
    await self._perform_mix(ops, use_channels)

  async def dispense(self, ops: List[SingleChannelDispense], use_channels: List[int]):
    """Dispense with the given channels: see `EVOBackend.dispense`."""
    backend = self.backend
    x_positions, y_positions, z_positions = backend._liha_positions(ops, use_channels)
    ys = self._channel_spacing(ops)

    tecan_liquid_classes = [
      get_liquid_class(
        target_volume=op.volume,
        liquid_class=Liquid.WATER,
        tip_type=op.tip.tip_type,
      )
      if isinstance(op.tip, TecanTip)
      else None
      for op in ops
    ]

    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None

    z_disp: List[Optional[int]] = [z if z else backend._z_range for z in z_positions["dispense"]]

    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(x, y - yi * ys, ys, z_disp)

    sep, spp, stz, mtr = self._dispense_action(ops, use_channels, tecan_liquid_classes)
    await self.zaapmotion.force_on()
    await self.set_end_speed_plunger(sep)
    await self.set_stop_speed_plunger(spp)
    await self.set_tracking_distance_z(stz)
    await self.move_tracking_relative(mtr)
    await self.zaapmotion.force_off()

    # Blow-out
    await self._perform_blow_out(ops, use_channels)

    # Post-dispense mix
    await self._perform_mix(ops, use_channels)

  async def pick_up_tips(self, ops: List[Pickup], use_channels: List[int]):
    """Pick up tips with the given channels: see `EVOBackend.pick_up_tips`."""
    backend = self.backend
    assert min(use_channels) >= backend.num_channels - backend.diti_count, (
      f"DiTis can only be configured for the last {backend.diti_count} channels"
    )

    # No tip is mounted yet: the rack's z heights are reached by the bare cone.
    x_positions, y_positions, z_positions = backend._liha_positions(
      ops, use_channels, tip_z_offset=self.CONE_Z_OFFSET
    )

    ys = int(ops[0].resource.get_absolute_size_y() * 10)
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x, y - yi * ys, ys, [backend._z_range] * backend.num_channels
    )

    # AGT searches downwards from wherever the arm is, so descend to z_start
    # first rather than firing it from the travel height.
    first_z_start, _ = backend._first_valid(z_positions["start"])
    first_z_max, _ = backend._first_valid(z_positions["max"])
    assert first_z_start is not None and first_z_max is not None
    agt_z_start = first_z_start
    agt_z_search = min(first_z_start - first_z_max, first_z_start)
    await self.move_absolute_z([agt_z_start] * backend.num_channels)
    logger.info("AGT z_start=%d, z_search=%d", agt_z_start, agt_z_search)
    await self.get_disposable_tip(
      backend._bin_use_channels(use_channels), agt_z_start, agt_z_search
    )

    # Aspirate a small air gap once the tip is mounted.
    pvl: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    ppr: List[Optional[int]] = [None] * backend.num_channels
    for channel in use_channels:
      pvl[channel] = 0
      sep[channel] = int(70 * self.SPEED_FACTOR)
      ppr[channel] = int(10 * self.STEPS_PER_UL)
    await self.zaapmotion.force_on()
    await self.position_valve_logical(pvl)
    await self.set_end_speed_plunger(sep)
    await self.move_plunger_relative(ppr)
    await self.zaapmotion.force_off()

  async def _empty_plungers(self) -> None:
    """Move every plunger to 0 (PPA0), pushing out any air left in the tips."""
    backend = self.backend
    await self.position_valve_logical([0] * backend.num_channels)
    await self.zaapmotion.force_on()
    sep_vals: List[Optional[int]] = [int(600 * self.SPEED_FACTOR)] * backend.num_channels
    await self.set_end_speed_plunger(sep_vals)
    await self.position_plunger_absolute([0] * backend.num_channels)
    await self.zaapmotion.force_off()

  async def _discard_tips_in_trash(self, ops: List[Drop], use_channels: List[int]) -> None:
    """Move over the trash at travel height and eject at the Z-axes initialization height (ADT)."""
    backend = self.backend
    x_positions, y_positions = backend._liha_xy(ops, use_channels)
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    ys = 90
    if len(use_channels) > 1:
      first, last = min(use_channels), max(use_channels)
      y_first, y_last = y_positions[first], y_positions[last]
      assert y_first is not None and y_last is not None
      ys = max(90, min(380, round((y_last - y_first) / (last - first))))
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x, y - yi * ys, ys, [backend._z_range] * backend.num_channels
    )
    await self._empty_plungers()
    await self.discard_disposable_tip_high(backend._bin_use_channels(use_channels))

  async def drop_tips(self, ops: List[Drop], use_channels: List[int]):
    """Drop tips into a rack or a trash: see `EVOBackend.drop_tips`."""
    backend = self.backend
    assert min(use_channels) >= backend.num_channels - backend.diti_count, (
      f"DiTis can only be configured for the last {backend.diti_count} channels"
    )
    if all(isinstance(op.resource, Trash) for op in ops):
      await self._discard_tips_in_trash(ops, use_channels)
      return
    assert all(isinstance(op.resource, TipSpot) for op in ops), (
      "Must drop all tips in a waste container or all in a tip rack"
    )

    # The cone returns to where it picked the tips up.
    x_positions, y_positions, z_positions = backend._liha_positions(
      ops, use_channels, tip_z_offset=self.CONE_Z_OFFSET
    )

    ys = int(ops[0].resource.get_absolute_size_y() * 10)
    x, _ = backend._first_valid(x_positions)
    y, yi = backend._first_valid(y_positions)
    assert x is not None and y is not None
    await self.set_z_travel_height([backend._z_range] * backend.num_channels)
    await self.position_absolute_all_axis(
      x, y - yi * ys, ys, [backend._z_range] * backend.num_channels
    )
    await self._empty_plungers()

    # Eject with mode=0 (above rack) at the current Z. Mode=1 (in rack) pushes
    # a further z_discard down, which crashes on taller tip racks.
    first_z_start, _ = backend._first_valid(z_positions["start"])
    assert first_z_start is not None
    await self.move_absolute_z([first_z_start] * backend.num_channels)
    await self.set_disposable_tip_params(mode=0, z_discard=50, z_retract=200)
    await self._drop_disposable_tip(backend._bin_use_channels(use_channels), discard_height=0)

  # ============== Private math helpers ==============

  def _aspirate_airgap(self, use_channels, tecan_liquid_classes, airgap: str):
    """Aspirate the leading (`lag`) or trailing (`tag`) airgap of the liquid classes."""
    backend = self.backend
    pvl: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    ppr: List[Optional[int]] = [None] * backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc: TecanLiquidClass = tecan_liquid_classes[i]
      assert tlc is not None
      pvl[channel] = 0
      if airgap == "lag":
        sep[channel] = int(tlc.aspirate_lag_speed * self.SPEED_FACTOR)
        ppr[channel] = int(tlc.aspirate_lag_volume * self.STEPS_PER_UL)
      elif airgap == "tag":
        sep[channel] = int(tlc.aspirate_tag_speed * self.SPEED_FACTOR)
        ppr[channel] = int(tlc.aspirate_tag_volume * self.STEPS_PER_UL)

    return pvl, sep, ppr

  def _liquid_detection(self, use_channels, tecan_liquid_classes):
    """Search for the liquid with the settings of the liquid classes."""
    backend = self.backend
    ssl: List[Optional[int]] = [None] * backend.num_channels
    sdl: List[Optional[int]] = [None] * backend.num_channels
    sbl: List[Optional[int]] = [None] * backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc: TecanLiquidClass = tecan_liquid_classes[i]
      assert tlc is not None
      ssl[channel] = int(tlc.lld_speed * 10)
      sdl[channel] = int(tlc.lld_distance * 10)
      sbl[channel] = int(tlc.aspirate_lld_offset * 10)

    return ssl, sdl, sbl

  def _aspirate_action(self, ops, use_channels, tecan_liquid_classes, zadd):
    """Aspirate while z follows the falling liquid level."""
    backend = self.backend
    ssz: List[Optional[int]] = [None] * backend.num_channels
    sep: List[Optional[int]] = [None] * backend.num_channels
    stz: List[Optional[int]] = [-z if z else None for z in zadd]
    mtr: List[Optional[int]] = [None] * backend.num_channels
    ssz_r: List[Optional[int]] = [None] * backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc: TecanLiquidClass = tecan_liquid_classes[i]
      z = zadd[channel]
      assert tlc is not None and z is not None
      flow_rate = ops[i].flow_rate or tlc.aspirate_speed
      sep[channel] = int(flow_rate * self.SPEED_FACTOR)
      ssz[channel] = round(z * flow_rate / ops[i].volume)
      volume = tlc.compute_corrected_volume(ops[i].volume)
      mtr[channel] = round(volume * self.STEPS_PER_UL)
      ssz_r[channel] = int(tlc.aspirate_retract_speed * 10)

    return ssz, sep, stz, mtr, ssz_r

  def _dispense_action(self, ops, use_channels, tecan_liquid_classes):
    """Dispense with the speeds of the liquid classes."""
    backend = self.backend
    sep: List[Optional[int]] = [None] * backend.num_channels
    spp: List[Optional[int]] = [None] * backend.num_channels
    stz: List[Optional[int]] = [None] * backend.num_channels
    mtr: List[Optional[int]] = [None] * backend.num_channels

    for i, channel in enumerate(use_channels):
      tlc: TecanLiquidClass = tecan_liquid_classes[i]
      assert tlc is not None
      flow_rate = ops[i].flow_rate or tlc.dispense_speed
      sep[channel] = int(flow_rate * self.SPEED_FACTOR)
      spp[channel] = int(tlc.dispense_breakoff * self.SPEED_FACTOR)
      stz[channel] = 0
      volume = (
        tlc.compute_corrected_volume(ops[i].volume)
        + tlc.aspirate_lag_volume
        + tlc.aspirate_tag_volume
      )
      mtr[channel] = -round(volume * self.STEPS_PER_UL)

    return sep, spp, stz, mtr


class Mca(EVOArm):
  async def home(self) -> None:
    """The MCA takes a bus init (PIB) before PIA and no BMX after, so it
    replaces `EVOArm.home` rather than composing around it."""

    await self.backend.send_command(self.module, command="PIB")
    await self.backend.send_command(self.module, command="PIA")

  async def park(self) -> None:
    """Move to the MCA's park position."""

    await self.backend._park_mca()


class RoMa(EVOArm):
  """
  Provides firmware commands for the RoMa plate robot
  """

  async def park(self) -> None:
    """Move to the RoMa's park position."""

    await self.position_initialization_x()
    await self.backend._park_roma()

  async def report_z_param(self, param: int) -> int:
    """Report current parameter for z-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPZ", params=[param])
    )["data"]
    return resp[0]

  async def report_r_param(self, param: int) -> int:
    """Report current parameter for r-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPR", params=[param])
    )["data"]
    return resp[0]

  async def report_g_param(self, param: int) -> int:
    """Report current parameter for g-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """

    resp: List[int] = (
      await self.backend.send_command(module=self.module, command="RPG", params=[param])
    )["data"]
    return resp[0]

  async def set_smooth_move_x(self, mode: int):
    """Sets X-axis smooth move.

    Args:
      mode: 0 - active, 1 - normal acceleration and speed used
    """

    await self.backend.send_command(module=self.module, command="SSM", params=[mode])

  async def set_fast_speed_x(self, speed: Optional[int], accel: Optional[int] = None):
    """Set fast speed and acceleration for X-axis.

    Args:
      speed: fast speed in 1/10 mm/s
      accel: acceleration in 1/10 mm/s^2
    """

    await self.backend.send_command(module=self.module, command="SFX", params=[speed, accel])

  async def set_fast_speed_y(self, speed: Optional[int], accel: Optional[int] = None):
    """Set fast speed and acceleration for Y-axis.

    Args:
      speed: fast speed in 1/10 mm/s
      accel: acceleration in 1/10 mm/s^2
    """

    await self.backend.send_command(module=self.module, command="SFY", params=[speed, accel])

  async def set_fast_speed_z(self, speed: Optional[int], accel: Optional[int] = None):
    """Set fast speed and acceleration for Z-axis.

    Args:
      speed: fast speed in 1/10 mm/s
      accel: acceleration in 1/10 mm/s^2
    """

    await self.backend.send_command(module=self.module, command="SFZ", params=[speed, accel])

  async def set_fast_speed_r(self, speed: Optional[int], accel: Optional[int] = None):
    """Set fast speed and acceleration for R-axis.

    Args:
      speed: fast speed in 1/10 dg/s
      accel: acceleration in 1/10 dg/s^2
    """

    await self.backend.send_command(module=self.module, command="SFR", params=[speed, accel])

  async def set_vector_coordinate_position(
    self,
    v: int,
    x: int,
    y: int,
    z: int,
    r: int,
    g: Optional[int],
    speed: int,
    tw: int = 0,
  ):
    """Sets vector coordinate positions into table.

    Args:
      v: vector to be defined, must be between 1 and 100
      x: absolute x position in 1/10 mm
      y: absolute y position in 1/10 mm
      z: absolute z position in 1/10 mm
      r: absolute r position in 1/10 mm
      g: absolute g position in 1/10 mm
      speed: speed select, 0 - slow, 1 - fast
      tw: target window class, set with STW

    Raises:
      TecanError: if moving to the target position causes a collision
    """

    cur_x = EVOArm._pos_cache.setdefault(self.module, await self.report_x_param(0))
    for module, pos in EVOArm._pos_cache.items():
      if module == self.module:
        continue
      if cur_x < x and cur_x < pos < x:  # moving right
        raise TecanError("Invalid command (collision)", self.module, 2)
      if cur_x > x and cur_x > pos > x:  # moving left
        raise TecanError("Invalid command (collision)", self.module, 2)
      if abs(pos - x) < 1500:
        raise TecanError("Invalid command (collision)", self.module, 2)

    await self.backend.send_command(
      module=self.module,
      command="SAA",
      params=[v, x, y, z, r, g, speed, 0, tw],
    )

  async def action_move_vector_coordinate_position(self):
    """Starts coordinate movement, built by vector coordinate table."""

    await self.backend.send_command(module=self.module, command="AAC")

    EVOArm._pos_cache[self.module] = await self.report_x_param(0)

  async def position_absolute_g(self, g: int):
    """Position absolute for G-axis

    Args:
      g: absolute position in 1/10 mm
    """

    await self.backend.send_command(module=self.module, command="PAG", params=[g])

  async def set_gripper_params(self, speed: int, pwm: int, cur: Optional[int] = None):
    """Set gripper parameters

    Args:
      speed: gripper search speed in 1/10 mm/s
      pwm: pulse width modification limit
      cur: maximal allowed current
    """

    await self.backend.send_command(module=self.module, command="SGG", params=[speed, pwm, cur])

  async def grip_plate(self, pos: int):
    """Grips plate at current X/Y/Z/R-position

    Args:
      pos: target position, plate must be fetched within current and target position
    """

    await self.backend.send_command(module=self.module, command="AGR", params=[pos])

  async def set_target_window_class(self, wc: int, x: int, y: int, z: int, r: int, g: int):
    """Sets drive parameters for the AAC command.

    Args:
      wc: window class, must be between 1 and 100
      x: target window for x-axis in 1/10 mm
      y: target window for y-axis in 1/10 mm
      z: target window for z-axis in 1/10 mm
      r: target window for r-axis in 1/10 deg
      g: target window for g-axis in 1/10 mm
    """

    await self.backend.send_command(module=self.module, command="STW", params=[wc, x, y, z, r, g])


# Deprecated alias with warning # TODO: remove mid May 2025 (giving people 1 month to update)
# https://github.com/PyLabRobot/pylabrobot/issues/466


class EVO(EVOBackend):
  def __init__(self, *args, **kwargs):
    raise RuntimeError(
      "`EVO` is deprecated. Please use `EVOBackend` instead.",
    )
