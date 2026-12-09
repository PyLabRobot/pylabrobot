import asyncio
import logging
from abc import ABCMeta, abstractmethod
from typing import (
  Dict,
  List,
  Mapping,
  Optional,
  Sequence,
  Tuple,
  TypeVar,
  Union,
  cast,
)

from pylabrobot.io.usb import USB
from pylabrobot.legacy.liquid_handling.backends.backend import (
  LiquidHandlerBackend,
)
from pylabrobot.legacy.liquid_handling.backends.tecan import mca
from pylabrobot.legacy.liquid_handling.backends.tecan.deck_geometry import (
  DeckGeometry,
  LabwareCorrection,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.errors import (
  TecanError,
  TecanTipsNotFetchedError,
  error_code_to_exception,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import LiquidClass
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_liquid_classes import (
  LiquidClassLibrary,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.labware_records import ArmOffsets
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
  TipRack,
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
    mca_offsets: Tuple[int, int, int] = (498, 305, 2105),
    labware_corrections: Optional[
      Mapping[str, Union[LabwareCorrection, Sequence[LabwareCorrection]]]
    ] = None,
  ):
    """Create a new EVO interface.

    Args:
      packet_read_timeout: timeout in seconds for reading a single packet.
      read_timeout: timeout in seconds for reading a full response.
      write_timeout: timeout in seconds for writing a command.
      mca_offsets: MCA96 arm offsets in firmware units (EVOware's XOfs, YOfs and ZTransform),
        added to the worktable positions of the labware.
      labware_corrections: this instrument's calibration of specific labware, by resource name
        or model (a name entry wins over a model entry): one ``LabwareCorrection`` or one per arm.
    """

    super().__init__(
      packet_read_timeout=packet_read_timeout,
      read_timeout=read_timeout,
      write_timeout=write_timeout,
    )

    self._num_channels: Optional[int] = None
    self.diti_count = diti_count
    self.mca_offsets = ArmOffsets(*mca_offsets)
    self.labware_corrections = {
      key: (value,) if isinstance(value, LabwareCorrection) else tuple(value)
      for key, value in (labware_corrections or {}).items()
    }
    self.liquid_classes = LiquidClassLibrary.defaults()
    """EVOware liquid classes by name, Tecan's defaults built in; add your own with
    ``liquid_classes.add(LiquidClass(...))``. ``liquid_class=`` takes a name or a class."""
    # channels [num_channels - diti_count, num_channels) configured for disposable tips

    self._liha_connected: Optional[bool] = None
    self._roma_connected: Optional[bool] = None
    self._pnp_connected: Optional[bool] = None
    self._mca_connected: Optional[bool] = None

    self._z_traversal_height = 210  # mm, the default value for SHZ command
    self._z_roma_traversal_height = (
      68.7  # mm, is what was used to develop this but possibly too low
    )

  def x_coordinator(self, **kwargs):
    """The backend's X collision-avoidance coordinator (created on first use).

    Keyword arguments are passed to ``EvoXCoordinator`` on first creation only. The default
    planner covers the installed arms with the layout of ``x_layout``, measured on one EVO 200
    with LiHa, MCA96 and RoMa; pass ``planner=x_layout.evo_planner(specs=..., separations=...)``
    for other instruments.
    Use ``await backend.x_coordinator().move_x("mca", 9100)``.
    """
    from .x_coordinator import EvoXCoordinator
    from .x_layout import EVO_Z_TRAVEL, evo_planner, installed_layout

    if getattr(self, "_x_coordinator", None) is None:
      planner = kwargs.pop("planner", None)
      if planner is None:
        # Arms known to be absent are left out; before setup all are assumed present.
        present = [
          name
          for name, connected in (
            ("liha", self._liha_connected),
            ("mca", self._mca_connected),
            ("roma", self._roma_connected),
          )
          if connected is not False
        ]
        specs, separations = installed_layout(present)
        planner = evo_planner(specs=specs, separations=separations)
      kwargs.setdefault(
        "z_travel", {k: v for k, v in EVO_Z_TRAVEL.items() if k in [a.name for a in planner.arms]}
      )
      self._x_coordinator = EvoXCoordinator(self, planner, **kwargs)
    elif kwargs:
      raise ValueError("x_coordinator already created; settings cannot be changed")
    return self._x_coordinator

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

  async def door_lock(self):
    """Request both locks; a successful response does not verify physical engagement.

    Failure stops the sequence and can leave the door only partially locked.
    """
    for lock in (1, 2):
      try:
        await self.send_command("O1", "ALO", [lock, 1])
      except TecanError as exc:
        if exc.module == "O1" and exc.error_code == 18:
          logging.getLogger(__name__).warning(
            "Door lock rejected (O1 error 18): door may be open; close the door and "
            "check both locks. The lock state may be partial or unknown."
          )
        raise

  async def door_unlock(self):
    """Request both locks release, not physical opening; failures may leave partial state."""
    await self.send_command("O1", "ALO", [1, 0])
    await self.send_command("O1", "ALO", [2, 0])

  def serialize(self) -> dict:
    return {**super().serialize(), **self.io.serialize()}

  async def setup(self):
    """Setup

    Creates a USB connection and finds read/write interfaces.
    """

    await super().setup()

    self._liha_connected = await self.setup_arm(EVOBackend.LIHA)
    self._mca_connected = await self.setup_arm(EVOBackend.MCA)
    self._roma_connected = await self.setup_arm(EVOBackend.ROMA)

    if self.roma_connected:  # position_initialization_x in reverse order from setup_arm
      self.roma = RoMa(self, EVOBackend.ROMA)
      await self.roma.position_initialization_x()
      # move to home position (TBD) after initialization
      await self._park_roma()

    self._head96_installed = self.mca_connected
    if self.mca_connected:
      self.mca = Mca(self, EVOBackend.MCA)
      # move to home position (TBD) after initialization
      await self._park_mca()
      # PIA does not initialize the plunger (MCA manual p.34); EVOware runs PID here.
      await self.mca_initialize_head_drive()

    if self.liha_connected:
      self.liha = LiHa(self, EVOBackend.LIHA)
      await self.liha.position_initialization_x()

    self._num_channels = await self.liha.report_number_tips()
    self._x_range = await self.liha.report_x_param(5)
    self._y_range = (await self.liha.report_y_param(5))[0]
    self._z_range = (await self.liha.report_z_param(5))[0]

    # Initialize plungers. Assumes wash station assigned at rail 1.
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(45, 1031, 90, [1200] * self.num_channels)
    await self.liha.initialize_plunger(self._bin_use_channels(list(range(self.num_channels))))
    await self.liha.position_valve_logical([1] * self.num_channels)
    await self.liha.move_plunger_relative([100] * self.num_channels)
    await self.liha.position_valve_logical([0] * self.num_channels)
    await self.liha.set_end_speed_plunger([1800] * self.num_channels)
    await self.liha.move_plunger_relative([-100] * self.num_channels)
    await self.liha.position_absolute_all_axis(45, 1031, 90, [self._z_range] * self.num_channels)

  async def setup_arm(self, module):
    try:
      if module == EVO.MCA:
        await self.send_command(module, command="PIB")

      await self.send_command(module, command="PIA")
    except TecanError as e:
      if e.error_code == 5:
        return False
      raise e

    if module != EVO.MCA:
      await self.send_command(module, command="BMX", params=[2])

    return True

  async def _park_liha(self):
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(45, 1031, 90, [self._z_range] * self.num_channels)

  async def _park_roma(self):
    await self.roma.set_vector_coordinate_position(1, 9000, 2000, 2464, 1800, None, 1, 0)
    await self.roma.action_move_vector_coordinate_position()

  async def _park_mca(self):
    """Initialize the MCA axes (PIA leaves the head at Z travel height) and move it to X 6000,
    Y 1000."""
    await self.send_command(EVO.MCA, command="PIA")
    await self.send_command(EVO.MCA, command="PAA", params=[6000, 1000, None])
    await self.send_command(EVO.MCA, command="BMA", params=[0, 0, 0])

  # ============== LiquidHandlerBackend methods ==============

  async def aspirate(
    self, ops: List[SingleChannelAspiration], use_channels: List[int]
  ):  # TODO: pass in operation parameters to override TecanLiquidClass defaults
    """Aspirate liquid from the specified channels.

    Args:
      ops: The aspiration operations to perform.
      use_channels: The channels to use for the operations.
    """

    # Get positions including offsets
    x_positions, y_positions, z_positions = self._liha_positions(ops, use_channels)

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
    zadd: List[Optional[int]] = [0] * self.num_channels
    for i, channel in enumerate(use_channels):
      par = ops[i].resource.parent
      if par is None:
        continue
      if not isinstance(par, TecanPlate):
        raise ValueError(f"Operation is not supported by resource {par}.")
      # TODO: calculate defaults when area is not specified
      zadd[channel] = round(ops[i].volume / par.area * 10)

    # moves such that first channel is over first location
    x, _ = self._first_valid(x_positions)
    y, yi = self._first_valid(y_positions)
    assert x is not None and y is not None
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [z if z else self._z_range for z in z_positions["travel"]],
    )
    # TODO check channel positions match resource positions

    # aspirate airgap
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "lag")
    if any(ppr):
      await self.liha.position_valve_logical(pvl)
      await self.liha.set_end_speed_plunger(sep)
      await self.liha.move_plunger_relative(ppr)

    # perform liquid level detection
    # TODO: verify for other liquid detection modes
    if any(tlc.aspirate_lld if tlc is not None else None for tlc in tecan_liquid_classes):
      tlc, _ = self._first_valid(tecan_liquid_classes)
      assert tlc is not None
      detproc = tlc.lld_mode  # must be same for all channels?
      sense = tlc.lld_conductivity
      await self.liha.set_detection_mode(detproc, sense)
      ssl, sdl, sbl = self._liquid_detection(use_channels, tecan_liquid_classes)
      await self.liha.set_search_speed(ssl)
      await self.liha.set_search_retract_distance(sdl)
      await self.liha.set_search_z_start(z_positions["start"])
      await self.liha.set_search_z_max(list(z if z else self._z_range for z in z_positions["max"]))
      await self.liha.set_search_submerge(sbl)
      shz = [min(z for z in z_positions["travel"] if z)] * self.num_channels  # TODO: max?
      await self.liha.set_z_travel_height(shz)
      await self.liha.move_detect_liquid(self._bin_use_channels(use_channels), zadd)
      await self.liha.set_z_travel_height([self._z_range] * self.num_channels)

    # aspirate + retract
    # SSZ: z_add / (vol / asp_speed)
    zadd = [min(z, 32) if z else None for z in zadd]
    ssz, sep, stz, mtr, ssz_r = self._aspirate_action(ops, use_channels, tecan_liquid_classes, zadd)
    await self.liha.set_slow_speed_z(ssz)
    await self.liha.set_end_speed_plunger(sep)
    await self.liha.set_tracking_distance_z(stz)
    await self.liha.move_tracking_relative(mtr)
    await self.liha.set_slow_speed_z(ssz_r)
    await self.liha.move_absolute_z(z_positions["start"])  # TODO: use retract_position and offset

    # aspirate airgap
    pvl, sep, ppr = self._aspirate_airgap(use_channels, tecan_liquid_classes, "tag")
    await self.liha.position_valve_logical(pvl)
    await self.liha.set_end_speed_plunger(sep)
    await self.liha.move_plunger_relative(ppr)

  async def dispense(self, ops: List[SingleChannelDispense], use_channels: List[int]):
    """Dispense liquid from the specified channels.

    Args:
      ops: The dispense operations to perform.
      use_channels: The channels to use for the dispense operations.
    """

    x_positions, y_positions, z_positions = self._liha_positions(ops, use_channels)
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

    x, _ = self._first_valid(x_positions)
    y, yi = self._first_valid(y_positions)
    assert x is not None and y is not None
    await self.liha.set_z_travel_height([z if z else self._z_range for z in z_positions["travel"]])
    await self.liha.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [z if z else self._z_range for z in z_positions["dispense"]],
    )

    sep, spp, stz, mtr = self._dispense_action(ops, use_channels, tecan_liquid_classes)
    await self.liha.set_end_speed_plunger(sep)
    await self.liha.set_stop_speed_plunger(spp)
    await self.liha.set_tracking_distance_z(stz)
    await self.liha.move_tracking_relative(mtr)

  async def pick_up_tips(self, ops: List[Pickup], use_channels: List[int]):
    """Pick up tips from a resource.

    Args:
      ops: The pickup operations to perform.
      use_channels: The channels to use for the pickup operations.
    """

    assert min(use_channels) >= self.num_channels - self.diti_count, (
      f"DiTis can only be configured for the last {self.diti_count} channels"
    )

    # Get positions including offsets
    x_positions, y_positions, z_positions = self._liha_positions(ops, use_channels)

    # move channels
    ys = int(ops[0].resource.get_absolute_size_y() * 10)
    x, _ = self._first_valid(x_positions)
    y, yi = self._first_valid(y_positions)
    assert x is not None and y is not None
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(
      x, y - yi * ys, ys, [self._z_range] * self.num_channels
    )

    # aspirate airgap
    pvl: List[Optional[int]] = [None] * self.num_channels
    sep: List[Optional[int]] = [None] * self.num_channels
    ppr: List[Optional[int]] = [None] * self.num_channels
    for channel in use_channels:
      pvl[channel] = 0
      sep[channel] = 70 * 6  # ? 12, always 70?
      ppr[channel] = 10 * 3  # ? 6
    await self.liha.position_valve_logical(pvl)
    await self.liha.set_end_speed_plunger(sep)
    await self.liha.move_plunger_relative(ppr)

    # get tips
    first_z_start, _ = self._first_valid(z_positions["start"])
    assert first_z_start is not None, "Could not find a valid z_start position"
    await self.liha.get_disposable_tip(
      self._bin_use_channels(use_channels), first_z_start - 227, 210
    )

  def labware_correction(self, labware: Resource, arm: str) -> Coordinate:
    """This instrument's correction (mm, PLR axes) for ``arm`` ("liha" or "mca") on ``labware``,
    from ``labware_corrections``: the entry for its name, else for its model."""
    for key in (labware.name, getattr(labware, "model", None)):
      for c in self.labware_corrections.get(key or "", ()):
        if c.arm in (None, arm):
          return Coordinate(c.dx, c.dy, c.dz)
      if key in self.labware_corrections:
        break  # a name entry without a correction for this arm still wins over the model
    return Coordinate.zero()

  async def drop_tips(self, ops: List[Drop], use_channels: List[int]):
    """Drops tips.

    Args:
      ops: The drop operations to perform.
      use_channels: The channels to use for the drop operations.
    """

    assert min(use_channels) >= self.num_channels - self.diti_count, (
      f"DiTis can only be configured for the last {self.diti_count} channels"
    )
    assert all(isinstance(op.resource, (Trash, TipSpot)) for op in ops), (
      "Must drop in waste container or tip rack"
    )

    # Get positions including offsets
    x_positions, y_positions, _ = self._liha_positions(ops, use_channels)

    # move channels
    ys = int(ops[0].resource.get_absolute_size_y() * 10)  # was 90
    x, _ = self._first_valid(x_positions)
    y, yi = self._first_valid(y_positions)
    assert x is not None and y is not None
    await self.liha.set_z_travel_height([self._z_range] * self.num_channels)
    await self.liha.position_absolute_all_axis(
      x,
      y - yi * ys,
      ys,
      [self._z_range] * self.num_channels,
    )

    # TODO check channel positions match resource positions for z-axis
    await self.liha._drop_disposable_tip(self._bin_use_channels(use_channels), discard_height=0)

  # ============== MCA 96-channel head ==============
  #
  # Command sequences come from ``mca.py`` (reproducing EVOware captures). Every
  # XY move is preceded by ``x_coordinator().clear_path("mca", x)`` so LiHa and
  # RoMa are pushed aside first, and Z is at travel height before any XY move.
  # The backend tracks the plunger; on any error its state becomes unknown and
  # the next liquid operation is refused until tips are picked up again.

  def _mca_correction(self, labware: Resource) -> Coordinate:
    return self.labware_correction(labware, "mca")

  @property
  def deck_geometry(self) -> DeckGeometry:
    """EVOware positions of the labware on the deck, computed from the PLR resources."""
    geo: Optional[DeckGeometry] = getattr(self, "_deck_geometry_obj", None)
    if geo is None or geo.deck is not self.deck:
      geo = DeckGeometry(self.deck, {"MCA": self.mca_offsets})
      self._deck_geometry_obj = geo
    return geo

  @property
  def mca_geometry(self) -> "mca.McaGeometry":
    """MCA positions of the labware on the deck."""
    geo: Optional[mca.McaGeometry] = getattr(self, "_mca_geometry_obj", None)
    if geo is None or geo.config is not self.deck_geometry:
      geo = mca.McaGeometry(self.deck_geometry, correction=self._mca_correction)
      self._mca_geometry_obj = geo
    return geo

  def _mca_liquid_class(self, tip_model: str, volume: float, name):
    return self.liquid_classes.mca(name or mca.DEFAULT_CLASS[mca.tip_rack_name(tip_model)], volume)

  def _mca_plunger(self) -> "mca.PlungerState":
    if getattr(self, "_mca_plunger_state", None) is None:
      self._mca_plunger_state = mca.PlungerState()
    return self._mca_plunger_state

  async def _mca_send(self, command: str, params=None):
    # EVOware re-sends S-commands (SLP, SSM, SPA) every time; bypass the set-command cache.
    self._cache.pop(EVOBackend.MCA + command, None)
    return await self.send_command(EVOBackend.MCA, command=command, params=params)

  async def mca_position(self) -> Tuple[int, int, int, int]:
    """Current MCA X, Y, Z, G (firmware units, RPA 0)."""
    data = (await self._mca_send("RPA", [0]))["data"]
    if len(data) < 4 or any(type(v) is not int for v in data[:4]):
      raise TecanError(f"unexpected MCA RPA response {data!r}", EVOBackend.MCA, 0)
    return (data[0], data[1], data[2], data[3])

  async def _mca_execute(self, plan: "mca.Plan"):
    """Send a plan in order; verify plunger checks; clear X before XY moves."""
    plunger = self._mca_plunger()
    try:
      for index, (command, params) in enumerate(plan.commands):
        if command == "WAIT":
          await asyncio.sleep(cast(int, params[0]) / 1000)
          continue
        if command == "PAA" and params and params[0] is not None:
          await self.x_coordinator().clear_path("mca", int(params[0]))
        resp = await self._mca_send(command, params)
        if index in plan.checks:
          got = (resp or {}).get("data", [None])[0]
          if type(got) is not int or abs(got - plan.checks[index]) > mca.PLUNGER_TOLERANCE:
            raise TecanError(
              f"MCA plunger at {got}, expected {plan.checks[index]}; stopping", EVOBackend.MCA, 0
            )
    except BaseException:
      plunger.reset(None)
      raise

  async def _mca_z_speed(self) -> int:
    return int((await self._mca_send("RPA", [2]))["data"][2])

  @staticmethod
  def _mca_tip_model(tips) -> str:
    models = {getattr(t, "model", None) for t in tips if t is not None}
    if len(models) != 1 or None in models:
      raise ValueError(f"MCA needs one known tip type on all channels, got {models}")
    return cast(str, models.pop())

  def _mca_head_tip_model(self) -> str:
    head = self.head96 or {}
    return self._mca_tip_model([t.get_tip() for t in head.values() if t.has_tip])

  @staticmethod
  def _mix_spec(mix) -> Optional["mca.MixSpec"]:
    if mix is None:
      return None
    return mca.MixSpec(mix.volume, mix.repetitions, mix.flow_rate)

  async def pick_up_tips96(self, pickup: PickupTipRack):
    here = await self.mca_position()
    plan = mca.plan_pick_up(
      self.mca_geometry, pickup.resource, pickup.offset, here[:3], self._mca_plunger()
    )
    try:
      await self._mca_execute(plan)
    except TecanTipsNotFetchedError:
      # ATF leaves the head at Zend; raise it before reporting (as EVOware does)
      await self._mca_send("PAA", [None, None, mca.Z_TRAVEL])
      raise

  async def drop_tips96(self, drop: DropTipRack, allow_liquid: bool = False):
    """Return tips into a tip rack. Refused while the tips hold liquid (ATD would
    push it into the rack) unless ``allow_liquid``."""
    if not isinstance(drop.resource, TipRack):
      raise NotImplementedError("MCA tip drop is supported into a tip rack (return) only")
    here = await self.mca_position()
    plan = mca.plan_drop(
      self.mca_geometry,
      drop.resource,
      drop.offset,
      here[:3],
      self._mca_plunger(),
      allow_liquid=allow_liquid,
    )
    await self._mca_execute(plan)

  @staticmethod
  def _mca_liquid_resource(op) -> Resource:
    if isinstance(op, (MultiHeadAspirationPlate, MultiHeadDispensePlate)):
      plate = op.wells[0].parent
      if plate is None:
        raise ValueError("MCA wells must belong to a plate")
      return plate
    return cast(Resource, op.container)

  async def aspirate96(
    self,
    aspiration: Union[MultiHeadAspirationPlate, MultiHeadAspirationContainer],
    liquid_class: Optional[Union[str, LiquidClass]] = None,
    multi_dispense: bool = False,
  ):
    """Aspirate with all 96 channels using an EVOware liquid class.

    Args:
      liquid_class: EVOware liquid class name (default: "Water free dispense" for
        200 uL MCA96 tips, "Water wet contact" for 50 uL).
      multi_dispense: use the class's multi-pipetting parameters (excess volume) so
        the liquid can be dispensed in several portions; empty the excess with
        ``mca_empty_tips``.
    ``aspiration.mix`` mixes in the source before aspirating (EVOware "mix before aspirate").
    Further aspirations into tips that already hold liquid are allowed.
    """
    tip = self._mca_tip_model(aspiration.tips)
    lc = self._mca_liquid_class(tip, aspiration.volume, liquid_class)
    target = mca.LiquidTarget(
      self.mca_geometry,
      self._mca_liquid_resource(aspiration),
      aspiration.offset,
      tip,
      aspiration.liquid_height,
    )
    here = await self.mca_position()
    z_speed = await self._mca_z_speed()
    plan = mca.plan_aspirate(
      target,
      aspiration.volume,
      lc,
      here[:3],
      self._mca_plunger(),
      flow_rate=aspiration.flow_rate,
      blow_out_air_volume=aspiration.blow_out_air_volume,
      current_z_speed=z_speed,
      mix=self._mix_spec(aspiration.mix),
      multi=multi_dispense,
    )
    await self._mca_execute(plan)

  async def dispense96(self, dispense: Union[MultiHeadDispensePlate, MultiHeadDispenseContainer]):
    """Dispense with all 96 channels using the liquid class of the aspiration.

    Partial volumes are allowed. Dispensing everything in single mode empties the
    tips completely, as EVOware does. ``dispense.mix`` mixes after a full dispense.
    """
    tip = self._mca_tip_model(dispense.tips)
    target = mca.LiquidTarget(
      self.mca_geometry,
      self._mca_liquid_resource(dispense),
      dispense.offset,
      tip,
      dispense.liquid_height,
    )
    here = await self.mca_position()
    z_speed = await self._mca_z_speed()
    plan = mca.plan_dispense(
      target,
      dispense.volume,
      here[:3],
      self._mca_plunger(),
      flow_rate=dispense.flow_rate,
      current_z_speed=z_speed,
      mix=self._mix_spec(dispense.mix),
    )
    await self._mca_execute(plan)

  async def mca_empty_tips(self, resource: Resource, offset: Coordinate = Coordinate.zero()):
    """Expel everything left in the tips (e.g. multi-pipetting excess) into ``resource``."""
    tip = self._mca_head_tip_model()
    target = mca.LiquidTarget(self.mca_geometry, resource, offset, tip)
    here = await self.mca_position()
    await self._mca_execute(mca.plan_empty(target, here[:3], self._mca_plunger()))

  async def mix96(
    self,
    resource: Resource,
    volume: float,
    repetitions: int,
    flow_rate: Optional[float] = None,
    offset: Coordinate = Coordinate.zero(),
    liquid_height: Optional[float] = None,
    liquid_class: Optional[Union[str, LiquidClass]] = None,
  ):
    """EVOware MCAMix: air gap, immerse, ``repetitions`` cycles of ``volume`` uL
    without leaving the liquid, then raise to travel height.

    ``resource`` is a plate or trough. ``flow_rate`` (uL/s) sets both strokes;
    None keeps the liquid class speeds (EVOware: 50 uL/s in, 400 uL/s out).
    """
    tip = self._mca_head_tip_model()
    lc = self._mca_liquid_class(tip, volume, liquid_class)
    target = mca.LiquidTarget(self.mca_geometry, resource, offset, tip, liquid_height)
    here = await self.mca_position()
    plan = mca.plan_mix(
      target, volume, repetitions, lc, here[:3], self._mca_plunger(), flow_rate=flow_rate
    )
    await self._mca_execute(plan)

  # MCA96 plate gripper (optional hardware; not tested on hardware).
  async def mca_pick_up_plate(
    self, resource: Resource, z_grip: int, grip_width: int, open_width: int
  ):
    """Grip ``resource`` with the MCA96 gripper (firmware units: Z, G widths in 1/10 mm).
    Fails with TecanError 9 "Plate not fetched" if no plate is gripped."""
    here = await self.mca_position()
    await self._mca_execute(
      mca.plan_grip(self.mca_geometry, resource, here[:3], z_grip, grip_width, open_width)
    )

  async def mca_drop_plate(self, destination: Resource, z_release: int, open_width: int):
    """Put a gripped plate down over ``destination`` and open the gripper."""
    here = await self.mca_position()
    await self._mca_execute(
      mca.plan_release(self.mca_geometry, destination, here[:3], z_release, open_width)
    )

  async def mca_initialize_head_drive(self):
    """Initialize the MCA plunger (EVOware sequence: G open, PID, ASH0 x2, PPA ready).

    Needed once after power-on: PLR ``setup()`` sends ``PIA``, which does not
    initialize the plunger. Requires the head at travel height and no tips.
    """
    here = await self.mca_position()
    if here[2] != mca.Z_TRAVEL:
      raise RuntimeError(
        f"MCA must be at travel height Z {mca.Z_TRAVEL} for head drive init (Z={here[2]})"
      )
    if self.head96 and any(t.has_tip for t in self.head96.values()):
      raise RuntimeError("remove MCA tips before initializing the head drive")
    await self._mca_execute(mca.plan_initialize_head_drive(self._mca_plunger()))

  async def mca_move_xyz(
    self, x: Optional[int] = None, y: Optional[int] = None, z: Optional[int] = None
  ):
    """Move the MCA in firmware units. XY moves happen at Z travel height."""
    here = await self.mca_position()
    plan = mca.Plan()
    if x is not None or y is not None:
      mca.plan_move_xy(plan, here[0] if x is None else x, here[1] if y is None else y, here[:3])
    if z is not None:
      plan.add("PAA", None, None, z)
    await self._mca_execute(plan)

  async def mca_move_to(
    self, resource: Resource, offset: Coordinate = Coordinate.zero(), z: Optional[int] = None
  ):
    """Move the MCA (channel A1) over ``resource``; Z stays at travel height unless given."""
    x, y = self.mca_geometry.xy(resource, offset)
    await self.mca_move_xyz(x, y, z)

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

  def _liha_positions(
    self,
    ops: Sequence[Union[SingleChannelAspiration, SingleChannelDispense, Pickup, Drop]],
    use_channels: List[int],
  ) -> Tuple[
    List[Optional[int]],
    List[Optional[int]],
    Dict[str, List[Optional[int]]],
  ]:
    """Creates lists of x, y, and z positions used by LiHa ops."""

    x_positions: List[Optional[int]] = [None] * self.num_channels
    y_positions: List[Optional[int]] = [None] * self.num_channels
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
      location = ops[i].resource.get_location_wrt(self.deck) + op.resource.center()
      x_positions[channel] = int((location.x - 100 + op.offset.x) * 10)
      y_positions[channel] = int((346.5 - location.y + op.offset.y) * 10)  # TODO: verify

      par = ops[i].resource.parent
      if not isinstance(par, (TecanPlate, TecanTipRack)):
        raise ValueError(f"Operation is not supported by resource {par}.")
      # TODO: calculate defaults when z-attribs are not specified
      tip_length = int(ops[i].tip.get_size_z() * 10)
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

    pvl: List[Optional[int]] = [None] * self.num_channels
    sep: List[Optional[int]] = [None] * self.num_channels
    ppr: List[Optional[int]] = [None] * self.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      assert tlc is not None
      pvl[channel] = 0
      if airgap == "lag":
        sep[channel] = int(
          tlc.aspirate_lag_speed * 6
        )  # 6? TODO: verify step unit (half step per second)
        ppr[channel] = int(tlc.aspirate_lag_volume * 3)  # 3? (Relative position in full steps)
      elif airgap == "tag":
        sep[channel] = int(tlc.aspirate_tag_speed * 6)  # 6?
        ppr[channel] = int(tlc.aspirate_tag_volume * 3)  # 3?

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

    ssl: List[Optional[int]] = [None] * self.num_channels
    sdl: List[Optional[int]] = [None] * self.num_channels
    sbl: List[Optional[int]] = [None] * self.num_channels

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

    ssz: List[Optional[int]] = [None] * self.num_channels
    sep: List[Optional[int]] = [None] * self.num_channels
    stz: List[Optional[int]] = [-z if z else None for z in zadd]  # TODO: verify max cutoff
    mtr: List[Optional[int]] = [None] * self.num_channels
    ssz_r: List[Optional[int]] = [None] * self.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      z = zadd[channel]
      assert tlc is not None and z is not None
      flow_rate = ops[i].flow_rate or tlc.aspirate_speed
      sep[channel] = int(flow_rate * 6)  # 6?
      ssz[channel] = round(z * flow_rate / ops[i].volume)
      volume = tlc.compute_corrected_volume(ops[i].volume)
      mtr[channel] = round(volume * 3)  # 3?  # Relative position in full steps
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

    sep: List[Optional[int]] = [None] * self.num_channels
    spp: List[Optional[int]] = [None] * self.num_channels
    stz: List[Optional[int]] = [None] * self.num_channels
    mtr: List[Optional[int]] = [None] * self.num_channels

    for i, channel in enumerate(use_channels):
      tlc = tecan_liquid_classes[i]
      assert tlc is not None
      flow_rate = ops[i].flow_rate or tlc.dispense_speed
      sep[channel] = int(flow_rate * 6)  # 6?
      spp[channel] = int(tlc.dispense_breakoff * 6)  # 6? half step per second
      stz[channel] = 0
      volume = (
        tlc.compute_corrected_volume(ops[i].volume)
        + tlc.aspirate_lag_volume
        + tlc.aspirate_tag_volume
      )
      mtr[channel] = -round(volume * 3)  # 3?

    return sep, spp, stz, mtr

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

  async def position_initialization_x(self):
    """Reinitializes X-axis of the arm."""

    await self.backend.send_command(module=self.module, command="PIX")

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

  async def position_absolute_all_axis(self, x: int, y: int, ys: int, z: List[int]):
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


class Mca(EVOArm):
  """Provides firmware commands for the MCA 96-channel arm."""

  async def report_axis_parameter(self, selector: int) -> List[int]:
    """Report axis parameter for all axes (X, Y, Z, G).

    Args:
      selector: Parameter selector:
        0 - current position in 0.1 mm
        1 - acceleration in 0.1 mm/s^2
        2 - fast speed in 0.1 mm/s
        3 - initialization speed in 0.1 mm/s
        4 - initialization offset in 0.1 mm
        5 - upper limit (range) in 0.1 mm
        6 - initialization deviation in encoder increments
        7 - displacement offset in 0.1 mm
        8 - scale adjust factor
        10 - lower limit in 0.1 mm
        11 - target position in 0.1 mm
        12 - scale factor

    Returns:
      List of [X, Y, Z, G] values for the selected parameter.
    """
    resp = await self.backend.send_command(module=self.module, command="RPA", params=[selector])
    data = resp["data"]
    # MCA RPA returns list of ints for X, Y, Z, G
    data_int = [int(v) for v in data]  # type: ignore[return-value]
    if len(data_int) < 4:
      raise ValueError(f"Unexpected RPA response length: {len(data_int)}")
    return data_int[:4]  # X, Y, Z, G

  async def report_x_param(self, param: int) -> int:
    """Report current parameter for X-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """
    if param == 0:
      return (await self.report_axis_parameter(0))[0]
    elif param == 5:
      return (await self.report_axis_parameter(5))[0]
    else:
      raise ValueError(f"Unsupported X parameter selector: {param}")

  async def report_y_param(self, param: int) -> List[int]:
    """Report current parameter for Y-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """
    if param == 0:
      return [(await self.report_axis_parameter(0))[1]]
    elif param == 5:
      return [(await self.report_axis_parameter(5))[1]]
    else:
      raise ValueError(f"Unsupported Y parameter selector: {param}")

  async def report_z_param(self, param: int) -> List[int]:
    """Report current parameter for Z-axis.

    Args:
      param: 0 - current position, 5 - actual machine range
    """
    if param == 0:
      return [(await self.report_axis_parameter(0))[2]]
    elif param == 5:
      return [(await self.report_axis_parameter(5))[2]]
    else:
      raise ValueError(f"Unsupported Z parameter selector: {param}")

  async def report_g_param(self, param: int) -> int:
    """Report current parameter for G-axis (gripper).

    Args:
      param: 0 - current position, 5 - actual machine range
    """
    if param == 0:
      return (await self.report_axis_parameter(0))[3]
    elif param == 5:
      return (await self.report_axis_parameter(5))[3]
    else:
      raise ValueError(f"Unsupported G parameter selector: {param}")

  async def position_initialization_x(self):
    """Reinitialize X-axis. MCA uses PIA for full initialization."""
    await self.backend.send_command(module=self.module, command="PIA")

  async def position_absolute_all_axis(
    self, x: Optional[int], y: Optional[int], z: Optional[int], g: Optional[int] = None
  ):
    """Position absolute for MCA axes.

    Args:
      x: absolute X position in 1/10 mm, or None to keep current
      y: absolute Y position in 1/10 mm, or None to keep current
      z: absolute Z position in 1/10 mm, or None to keep current
      g: absolute G position in 1/10 mm, or None to keep current
    """
    params = [x, y, z, g]
    # Filter trailing None values
    while params and params[-1] is None:
      params.pop()
    await self.backend.send_command(module=self.module, command="PAA", params=params)

  async def break_all_movement(self):
    """Stop all axis movement."""
    await self.backend.send_command(module=self.module, command="BMA", params=[0, 0, 0, 0])

  async def report_head_parameter(self, selector: int) -> List[int]:
    """Report head parameter.

    Args:
      selector: Parameter selector (device-specific)
    """
    resp = await self.backend.send_command(module=self.module, command="RHP", params=[selector])
    data = resp["data"]
    if data is None:
      return []
    return [int(v) for v in data]  # type: ignore[return-value]


class RoMa(EVOArm):
  """
  Provides firmware commands for the RoMa plate robot
  """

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
