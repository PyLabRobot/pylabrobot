"""The liquid handling arm with syringe dilutors."""

import asyncio
import logging
import math
from contextlib import asynccontextmanager, suppress
from typing import (
  TYPE_CHECKING,
  AsyncIterator,
  Dict,
  FrozenSet,
  List,
  NamedTuple,
  Optional,
  Sequence,
  Tuple,
  TypeVar,
  Union,
)

from pylabrobot.resources.resource import Resource
from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tip_creators import TecanTip
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.well import Well
from pylabrobot.tecan.evo.driver.configuration import (
  SYRINGE_FLOW_RATES,
  LiHaConfiguration,
  LiHaSettings,
  increments_to_mm,
  mm_to_increments,
)
from pylabrobot.tecan.evo.driver.errors import (
  EVODilutorError,
  EVOError,
  EVONoLiquidError,
  EVOTipNotFetchedError,
)
from pylabrobot.tecan.evo.driver.features.arm import Arm
from pylabrobot.tecan.evo.liquid_classes import LiHaLiquidClass

if TYPE_CHECKING:
  from pylabrobot.tecan.evo.driver.master import EVODriver

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _Place(NamedTuple):
  """Where the arm stands with some channels over their targets, in mm."""

  x: float
  y: float
  y_spacing: float


class LiHa(Arm):
  """A liquid handling arm with syringe dilutors.

  Positions are of the arm's own axes: x along the rail and y towards the front, both of the
  rearmost channel, and z upwards from the lowest position to `configuration.z_max`, raised.
  """

  _initialized_codes: FrozenSet[int] = frozenset({0, 9, 11, 12, 17, 18, 19, 20, 21, 24, 25, 26, 27})

  # How far apart the channels can stand in y, in mm.
  y_spacing_range: Tuple[float, float] = (9.0, 38.0)

  # The flush after the plungers are initialized: full steps drawn from the system liquid, and how
  # fast they are pushed out, in half steps per second.
  _flush_steps = 100
  _flush_speed = 1800

  # Full steps of a whole plunger stroke, whatever the syringe.
  _stroke_steps = 3000

  # How fast the channels go down in search of liquid and to a height, and how fast they leave
  # liquid, in mm/s.
  default_search_speed: float = 60.0
  default_retract_speed: float = 20.0

  # What pipetting uses when it is given neither a value nor a liquid class: flow rates in uL/s,
  # volumes in uL, the immersion depth in mm and the times in seconds.
  default_aspiration_flow_rate: float = 150.0
  default_dispense_flow_rate: float = 400.0
  default_breakoff_flow_rate: float = 150.0
  default_air_flow_rate: float = 70.0
  default_system_air_volume: float = 20.0
  default_leading_air_volume: float = 0.0
  default_trailing_air_volume: float = 10.0
  default_immersion_depth: float = 2.0
  default_aspiration_settling_time: float = 0.2
  default_dispense_settling_time: float = 0.0

  # How the firmware detects liquid: its procedure, and how far a channel backs off to confirm a
  # detection, in mm.
  _detection_mode = 7
  _detection_retract = 4.0

  # How far above a plate's start height the channels arrive, and how far above the liquid they stop
  # after drawing, in mm.
  _travel_clearance = 5.0
  _surface_clearance = 5.0

  # How high the arm lets tips go over their rack, in mm of its own z.
  _drop_z = 107.5

  def __init__(
    self, driver: "EVODriver", configuration: LiHaConfiguration, settings: Optional[LiHaSettings]
  ):
    """
    Args:
      driver: the driver the arm is reached through.
      configuration: what the arm reported about itself.
      settings: what it does not report. Initializing the arm needs them.
    """
    super().__init__(driver, configuration)
    self._configuration = configuration
    self.settings = settings
    self._tips: Dict[int, TecanTip] = {}
    # Air in the channels, in full steps: what is below the liquid, and what is above it, which is the
    # air that leaves with the last liquid and the air that stays.
    self._trailing_air: Dict[int, int] = {}
    self._air_above: Dict[int, Tuple[int, int]] = {}

  @property
  def configuration(self) -> LiHaConfiguration:
    """What the arm reported about itself at discovery."""
    return self._configuration

  @property
  def num_channels(self) -> int:
    """How many channels the arm has."""
    return self._configuration.num_channels

  # -- reading ------------------------------------------------------------------------------

  async def fw_request_x(self) -> int:
    """Where the arm is on the rail, in the firmware's tenths of a millimetre."""
    return (await self._request("RPX", 0))[0]

  async def request_y_position(self) -> float:
    """Where the rearmost channel is in y, in mm."""
    return increments_to_mm((await self._request("RPY", 0))[0])

  async def request_y_spacing(self) -> float:
    """How far apart the channels stand, in mm."""
    return increments_to_mm((await self._request("RPY", 0, count=2))[1])

  async def request_z_positions(self) -> List[float]:
    """How high each channel is, in mm."""
    heights = await self._request("RPZ", 0, count=self.num_channels)
    return [increments_to_mm(z) for z in heights[: self.num_channels]]

  async def sense_tip_presence(self) -> List[bool]:
    """Whether each channel carries a disposable tip."""
    values = await self._send("RTS")
    if len(values) == 0 or not isinstance(values[0], int):
      raise ValueError(f"unexpected reply to {self.module}RTS: {values}")
    return [bool(values[0] >> channel & 1) for channel in range(self.num_channels)]

  async def request_failed_dilutors(self) -> List[int]:
    """The channels whose dilutor reports an error, 0-indexed from the back."""
    states = (await self._send("RDS"))[-self.num_channels :]
    return [channel for channel, state in enumerate(states) if state != 0]

  # -- moving -------------------------------------------------------------------------------

  async def fw_move_x(self, x: int) -> None:
    """Move the arm along the rail alone, whatever is in its way."""
    await self._send("PAX", [x])

  async def _request_x_speed(self) -> List[int]:
    """The speed and acceleration along the rail."""
    return [(await self._request("RPX", 2))[0], (await self._request("RPX", 1))[0]]

  async def _set_x_speed(self, registers: Sequence[int]) -> None:
    """Write the speed and acceleration along the rail."""
    await self._send("SFX", list(registers))

  async def move_to_safe_z(self) -> None:
    """Raise every channel all the way, if one is lower."""
    if min(await self.request_z_positions()) < self._configuration.z_max - self.safe_z_tolerance:
      await self.move_channels_in_z([self._configuration.z_max] * self.num_channels)

  async def move_channels_in_z(self, zs: Sequence[float]) -> None:
    """Move the channels up or down.

    Args:
      zs: where to, in mm, one per channel.

    Raises:
      ValueError: If a height is out of range, or there is not one per channel.
    """
    await self._send("PAZ", self._z_increments(zs))

  def _z_increments(self, zs: Sequence[float]) -> List[int]:
    """Checked heights, one per channel, as the firmware counts them."""
    if len(zs) != self.num_channels:
      raise ValueError(f"expected {self.num_channels} heights, got {len(zs)}")
    for z in zs:
      self._check_range("z", z, (0.0, self._configuration.z_max))
    return [mm_to_increments(z) for z in zs]

  async def move_to(self, x: float, y: float, zs: Sequence[float], y_spacing: float = 9.0) -> None:
    """Raise the channels, move over a place, and lower them there.

    Args:
      x: along the rail, in mm.
      y: of the rearmost channel, in mm.
      zs: how high each channel ends, in mm.
      y_spacing: how far apart the channels stand, in mm.

    Raises:
      ValueError: If a position is out of range. Nothing has moved.
    """
    self._check_range("y_spacing", y_spacing, self.y_spacing_range)
    if y > self._configuration.y_max:
      raise ValueError(f"y must be at most {self._configuration.y_max}, got {y}")
    heights = self._z_increments(zs)
    top = mm_to_increments(self._configuration.z_max)
    async with self._driver.x_axis.path(self, x):
      await self._send("SHZ", [top] * self.num_channels)
      await self._send(
        "PAA", [mm_to_increments(x), mm_to_increments(y), mm_to_increments(y_spacing), *heights]
      )

  # -- initializing -------------------------------------------------------------------------

  def check_settings(self) -> LiHaSettings:
    """The settings, once they are known to allow an initialization.

    Raises:
      ValueError: If they are missing, or do not fit the arm.
    """
    if self.settings is None:
      raise ValueError(
        f"{self.module} is a LiHa: declare its LiHaSettings, whose flush_position says where its "
        "wash station is"
      )
    bad = [c for c in self.settings.out_of_service_channels if not 0 <= c < self.num_channels]
    if bad:
      raise ValueError(f"{self.module} has {self.num_channels} channels, not {bad}")
    z = self.settings.flush_position[2]
    self._check_range("flush_position z", z, (0.0, self._configuration.z_max))
    return self.settings

  async def initialize_plungers(self) -> None:
    """Initialize the plungers over the wash station and flush them, then raise the channels.

    Raises:
      EVODilutorError: If a dilutor fails. The channels stay where they are.
    """
    settings = self.check_settings()
    x, y, z = settings.flush_position
    top = self._configuration.z_max
    working = [c for c in range(self.num_channels) if c not in settings.out_of_service_channels]

    def each(value: int) -> List[Optional[int]]:
      """A plunger parameter for the working channels."""
      return [value if c in working else None for c in range(self.num_channels)]

    await self.move_to(x, y, [z if c in working else top for c in range(self.num_channels)])
    if working:
      try:
        await self._send(
          "PID", [sum(1 << c for c in working)], read_timeout=self._driver.initialization_timeout
        )
      except EVODilutorError:
        await self._log_failed_dilutors()
        raise
      await self._send("PVL", each(1))
      await self._send("PPR", each(self._flush_steps))
      await self._send("PVL", each(0))
      await self._send("SEP", each(self._flush_speed))
      await self._send("PPR", each(-self._flush_steps))
    await self.move_channels_in_z([top] * self.num_channels)

  async def _log_failed_dilutors(self) -> None:
    """Say which dilutors failed, so they can be repaired or declared out of service."""
    try:
      failed = await self.request_failed_dilutors()
    except EVOError as error:
      logger.error("%s: which dilutors failed could not be read: %s", self.module, error)
    else:
      logger.error("%s: the dilutors of channels %s failed", self.module, failed)

  # -- the plungers -------------------------------------------------------------------------

  def _require_syringe(self) -> int:
    """The syringe volume, for a command that counts in uL."""
    if self.settings is None or self.settings.syringe_volume is None:
      raise RuntimeError(f"pipetting with {self.module} needs the syringe_volume of its settings")
    return self.settings.syringe_volume

  def _ul_to_steps(self, volume: float) -> int:
    """A volume as the plungers count it, in full steps."""
    return round(volume * self._stroke_steps / self._require_syringe())

  def _steps_to_ul(self, steps: int) -> float:
    """A volume in uL from the full steps of a plunger."""
    return steps * self._require_syringe() / self._stroke_steps

  def _flow_rate_to_speed(self, flow_rate: float, breakoff: bool = False) -> int:
    """A checked flow rate as a plunger speed, in half steps per second."""
    limit = SYRINGE_FLOW_RATES[self._require_syringe()][1 if breakoff else 0]
    if not 0 < flow_rate <= limit:
      what = "breakoff_flow_rate" if breakoff else "flow_rate"
      raise ValueError(f"{what} must be above 0 and at most {limit} uL/s, got {flow_rate}")
    return round(2 * flow_rate * self._stroke_steps / self._require_syringe())

  def _resolve_channels(self, use_channels: Optional[Sequence[int]], count: int) -> List[int]:
    """Which channels do something, in rising order: the rearmost `count` when none are named."""
    channels = list(range(count)) if use_channels is None else list(use_channels)
    if len(channels) != count or count == 0:
      raise ValueError(f"{len(channels)} channels were given for {count} places")
    if (
      channels != sorted(set(channels)) or not 0 <= channels[0] <= channels[-1] < self.num_channels
    ):
      raise ValueError(f"use_channels must rise from 0 to {self.num_channels - 1}, got {channels}")
    broken = self.settings.out_of_service_channels if self.settings is not None else ()
    if set(channels) & set(broken):
      raise ValueError(f"channels {sorted(set(channels) & set(broken))} are out of service")
    return channels

  def _each(
    self, channels: Sequence[int], values: Union[T, Sequence[T]], other: Optional[T] = None
  ) -> List[Optional[T]]:
    """A parameter per channel: one value for all of `channels` or one each, `other` for the rest."""
    given = list(values) if isinstance(values, (list, tuple)) else [values] * len(channels)
    by_channel = dict(zip(channels, given))
    return [by_channel.get(channel, other) for channel in range(self.num_channels)]

  async def _request_plungers(self) -> List[int]:
    """Where the plungers are, in full steps drawn."""
    return (await self._request("RPP", 0, count=self.num_channels))[: self.num_channels]

  async def request_plunger_volumes(self) -> List[float]:
    """How much each plunger has drawn, air included, in uL."""
    return [self._steps_to_ul(steps) for steps in await self._request_plungers()]

  async def _set_plunger_speed(
    self, channels: Sequence[int], speed: int, breakoff: Optional[int] = None
  ) -> None:
    """Set how fast the plungers move, and how fast they end pushing out."""
    await self._send("SEP", self._each(channels, speed))
    if breakoff is not None:
      await self._send("SPP", self._each(channels, breakoff))

  async def _draw_air(self, channels: Sequence[int], steps: Sequence[int], speed: int) -> None:
    """Draw air through the ends of the channels."""
    await self._send("PVL", self._each(channels, 0))
    await self._set_plunger_speed(channels, speed)
    await self._send("PPR", self._each(channels, list(steps)))

  async def empty_plungers(self, flow_rate: float = 100.0) -> None:
    """Push everything out of every working channel, where the arm stands.

    Args:
      flow_rate: in uL/s.
    """
    broken = self.settings.out_of_service_channels if self.settings is not None else ()
    channels = [channel for channel in range(self.num_channels) if channel not in broken]
    speed = self._flow_rate_to_speed(flow_rate)
    await self._empty(channels, speed, min(speed, self._highest_breakoff()))

  def _highest_breakoff(self) -> int:
    """The fastest a plunger may end pushing out, in half steps per second."""
    limit = SYRINGE_FLOW_RATES[self._require_syringe()][1]
    return self._flow_rate_to_speed(limit, breakoff=True)

  async def _empty(self, channels: Sequence[int], speed: int, breakoff: int) -> None:
    """Push everything out of some channels."""
    await self._send("PVL", self._each(channels, 0))
    await self._set_plunger_speed(channels, speed, breakoff)
    await self._send("PPA", self._each(channels, 0))
    for channel in channels:
      self._trailing_air.pop(channel, None)
      self._air_above.pop(channel, None)

  async def flush(self, volume: float, flow_rate: Optional[float] = None) -> None:
    """Rinse every working channel with system liquid over the wash station, then raise them.

    What the channels hold goes into the wash station first.

    Args:
      volume: in uL per channel, a whole number of syringes.
      flow_rate: in uL/s. The fastest the syringes allow, up to 450, when None.

    Raises:
      RuntimeError: If the arm carries tips.
      ValueError: If the volume is not a whole number of syringes.
    """
    settings, syringe = self.check_settings(), self._require_syringe()
    strokes = volume / syringe
    if strokes < 1 or strokes != round(strokes):
      raise ValueError(f"volume must be a multiple of {syringe} uL, got {volume}")
    if not settings.fixed_tips and any(await self.sense_tip_presence()):
      raise RuntimeError(f"{self.module} carries tips")
    if flow_rate is None:
      flow_rate = min(450.0, SYRINGE_FLOW_RATES[syringe][0])
    speed = self._flow_rate_to_speed(flow_rate)
    breakoff = min(speed // 2, self._highest_breakoff())
    channels = [c for c in range(self.num_channels) if c not in settings.out_of_service_channels]
    x, y, z = settings.flush_position
    async with self._driver.x_axis.path(self, x):
      await self._approach(_Place(x, y, 9.0), channels, z)
      await self._empty(channels, speed, breakoff)
      for _ in range(round(strokes)):
        await self._send("PVL", self._each(channels, 1))
        await self._send("PPR", self._each(channels, self._stroke_steps))
        await self._send("PVL", self._each(channels, 0))
        await self._send("PPA", self._each(channels, 0))
      await self.move_to_safe_z()

  # -- where resources are --------------------------------------------------------------------

  def _get_place(self, resources: Sequence[Resource], channels: Sequence[int]) -> _Place:
    """Where the arm stands with each channel over its resource.

    Channels that share a resource stand as close together as they can, around its middle.

    Raises:
      ValueError: If the channels cannot stand there together.
    """
    deck = self._driver.require_deck()
    origin_x, origin_y = self.check_settings().deck_origin
    centres = [resource.get_location_wrt(deck, x="c", y="c", z="b") for resource in resources]
    span = channels[-1] - channels[0]
    closest, widest = self.y_spacing_range
    if len({id(resource) for resource in resources}) == 1:
      spacing = closest
      if span * spacing > resources[0].get_absolute_size_y():
        raise ValueError(f"{len(channels)} channels do not fit {resources[0].name}")
      rear = centres[0].y + span * spacing / 2
    else:
      spacing = (centres[0].y - centres[-1].y) / span
      rear = centres[0].y
    for centre, channel in zip(centres, channels):
      off_y = 0.0
      if len({id(resource) for resource in resources}) > 1:
        off_y = rear - (channel - channels[0]) * spacing - centre.y
      if abs(centre.x - centres[0].x) > 0.1 or abs(off_y) > 0.1:
        raise ValueError("the channels must stand in one column, evenly apart, the first rearmost")
    if not closest - 0.05 <= spacing <= widest:
      raise ValueError(f"the channels stand {closest} to {widest} mm apart, not {spacing:.1f}")
    y = 345 - rear - channels[0] * spacing + origin_y
    if y > self._configuration.y_max:
      raise ValueError(f"y must be at most {self._configuration.y_max}, got {y:.1f}")
    return _Place(round(centres[0].x - 100 + origin_x, 1), round(y, 1), round(spacing, 1))

  def _get_z(
    self, labware: Union[TecanPlate, TecanTipRack], height: float, tip_length: float
  ) -> float:
    """The arm's z, in mm, with ends that reach `tip_length` past the reference tip at a Tecan labware
    height."""
    bottom = labware.get_location_wrt(self._driver.require_deck()).z
    z = round(self._configuration.z_max + bottom - height / 10 + tip_length, 1)
    self._check_range("z", z, (0.0, self._configuration.z_max))
    return z

  def _bare_length(self) -> float:
    """How far the bare channels reach past the reference tip, in mm."""
    settings = self.check_settings()
    if settings.channel_offset is None:
      raise RuntimeError(
        f"moving {self.module} to a resource needs the channel_offset of its settings"
      )
    return settings.channel_offset

  def _mounted_length(self, channels: Sequence[int]) -> float:
    """How far the tips on some channels reach past the reference tip, in mm."""
    if self.check_settings().fixed_tips:
      return self._bare_length()
    missing = [channel for channel in channels if channel not in self._tips]
    if missing:
      raise RuntimeError(f"channels {missing} of {self.module} have no tips")
    lengths = {self._tips[channel].get_size_z() for channel in channels}
    if len(lengths) != 1:
      raise ValueError("the channels must have tips of one length")
    return lengths.pop()

  @staticmethod
  def _get_plate(wells: Sequence[Well]) -> TecanPlate:
    """The one plate or trough some wells belong to."""
    plate = wells[0].parent
    if not isinstance(plate, TecanPlate) or any(well.parent is not plate for well in wells):
      raise ValueError("the wells must be of one Tecan plate or trough")
    return plate

  @asynccontextmanager
  async def _smooth_motion(self) -> AsyncIterator[None]:
    """Travel in the mode that keeps tips from swinging, and leave it afterwards."""
    await self._send("SSM", [1])
    try:
      yield
    except BaseException:
      with suppress(Exception):
        await self._send("SSM", [0])
      raise
    await self._send("SSM", [0])

  async def _approach(self, place: _Place, channels: Sequence[int], z: float) -> None:
    """Raise every channel, move over a place and lower some there. The rail must be clear."""
    top = mm_to_increments(self._configuration.z_max)
    async with self._smooth_motion():
      await self._send("SHZ", [top] * self.num_channels)
      await self._send(
        "PAA",
        [
          mm_to_increments(place.x),
          mm_to_increments(place.y),
          mm_to_increments(place.y_spacing),
          *self._each(channels, mm_to_increments(z), top),
        ],
      )

  # -- tips ---------------------------------------------------------------------------------

  @property
  def mounted_tips(self) -> Dict[int, TecanTip]:
    """The disposable tips picked up and not dropped since, by channel."""
    return dict(self._tips)

  def _require_cones(self) -> None:
    """Refuse a tip command on an arm with fixed tips."""
    if self.check_settings().fixed_tips:
      raise RuntimeError(f"{self.module} has fixed tips")

  @staticmethod
  def _get_rack(tip_spots: Sequence[TipSpot]) -> TecanTipRack:
    """The one rack some tip spots belong to."""
    rack = tip_spots[0].parent
    if not isinstance(rack, TecanTipRack) or any(spot.parent is not rack for spot in tip_spots):
      raise ValueError("the tip spots must be of one Tecan tip rack")
    return rack

  async def pick_up_tips(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[Sequence[int]] = None,
    retries: int = 2,
  ) -> None:
    """Pick up a tip with each channel, then raise the channels.

    Args:
      tip_spots: where from, one per channel, in one column.
      use_channels: which channels, 0-indexed from the back. The rearmost ones when None.
      retries: how often the channels that got no tip try again. The others stay raised meanwhile.

    Raises:
      RuntimeError: If a channel already has a tip.
      ValueError: If a spot is empty, `retries` is negative, or the channels cannot stand there
        together.
      EVOTipNotFetchedError: If a channel got none in the end. The others keep theirs, and are
        raised.
    """
    if retries < 0:
      raise ValueError(f"retries must not be negative, got {retries}")
    self._require_cones()
    channels = self._resolve_channels(use_channels, len(tip_spots))
    rack = self._get_rack(tip_spots)
    if set(channels) & set(self._tips):
      raise RuntimeError(f"channels {sorted(set(channels) & set(self._tips))} already have tips")
    tips = [spot.tip for spot in tip_spots]
    place = self._get_place(tip_spots, channels)
    start = self._get_z(rack, rack.z_start, self._bare_length())
    depth = round(rack.z_max - rack.z_start)
    missing = list(channels)
    missed: Optional[EVOTipNotFetchedError] = None
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(place, channels, self._configuration.z_max)
      for attempt in range(retries + 1):
        if attempt > 0:
          logger.warning("%s: channels %s got no tip and try again", self.module, missing)
        missed = None
        mask = sum(1 << channel for channel in missing)
        try:
          await self._send("AGT", [mask, mm_to_increments(start), depth, 0])
        except EVOTipNotFetchedError as error:
          missed = error
        await self.move_channels_in_z([self._configuration.z_max] * self.num_channels)
        mounted = await self.sense_tip_presence()
        for channel, spot, tip in zip(channels, tip_spots, tips):
          if channel in missing and mounted[channel] and isinstance(tip, TecanTip):
            spot.unassign_tip()
            self._tips[channel] = tip
        missing = [channel for channel in channels if not mounted[channel]]
        if not missing:
          return
    raise EVOTipNotFetchedError(self.module, 25, f"channels {missing} have no tip") from missed

  async def drop_tips(
    self, tip_spots: Sequence[TipSpot], use_channels: Optional[Sequence[int]] = None
  ) -> None:
    """Put the tips into empty spots, then raise the channels. Liquid in them is not pushed out.

    Args:
      tip_spots: where to, one per channel, in one column.
      use_channels: which channels, 0-indexed from the back. The rearmost ones when None.

    Raises:
      RuntimeError: If a channel has no tip, or still has one afterwards.
      ValueError: If a spot is taken, or the channels cannot stand there together.
    """
    self._require_cones()
    channels = self._resolve_channels(use_channels, len(tip_spots))
    self._get_rack(tip_spots)
    self._mounted_length(channels)
    if any(spot.tip is not None for spot in tip_spots):
      raise ValueError("a tip spot is not empty")
    place = self._get_place(tip_spots, channels)
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(place, channels, self._drop_z)
      await self._send("AST", [sum(1 << channel for channel in channels), 0])
      mounted = await self.sense_tip_presence()
      for channel, spot in zip(channels, tip_spots):
        if not mounted[channel]:
          spot.assign_tip(self._tips.pop(channel))
          self._trailing_air.pop(channel, None)
          self._air_above.pop(channel, None)
      await self.move_to_safe_z()
    left = [channel for channel in channels if mounted[channel]]
    if left:
      raise RuntimeError(f"channels {left} of {self.module} still have their tips")

  # -- liquid -------------------------------------------------------------------------------

  async def _search_liquid(
    self,
    plate: TecanPlate,
    channels: Sequence[int],
    tip_length: float,
    lowest: float,
    immersion_depth: float,
    depths: Sequence[int],
    sensitivity: int = 1,
  ) -> List[int]:
    """Lower some channels until each has met liquid, and stop them in it.

    Args:
      plate: what they are over.
      channels: which channels.
      tip_length: how far their ends reach past the reference tip, in mm.
      lowest: the z no channel goes below, in mm.
      immersion_depth: how far below the surface they stop, in mm.
      depths: how much further each will go down while it draws, in tenths of a millimetre.
      sensitivity: the firmware's setting for how well the liquid conducts.

    Returns:
      Where every channel stands, in tenths of a millimetre.

    Raises:
      EVONoLiquidError: If a channel met none.
    """
    top = mm_to_increments(self._configuration.z_max)
    start = self._get_z(plate, plate.z_start, tip_length)
    travel = min(start + self._travel_clearance, self._configuration.z_max)
    await self._send("SDM", [self._detection_mode, sensitivity])
    await self._send("SSL", self._each(channels, mm_to_increments(self.default_search_speed)))
    await self._send("SDL", self._each(channels, mm_to_increments(self._detection_retract)))
    await self._send("STL", self._each(channels, mm_to_increments(start)))
    await self._send("SML", self._each(channels, mm_to_increments(lowest), top))
    await self._send("SBL", self._each(channels, mm_to_increments(immersion_depth)))
    await self._send("SHZ", self._each(channels, mm_to_increments(travel), top))
    mask = sum(1 << channel for channel in channels)
    try:
      await self._send("MDT", [mask, None, None, None, *self._each(channels, list(depths), 0)])
    finally:
      await self._send("SHZ", [top] * self.num_channels)
    return (await self._request("RPZ", 0, count=self.num_channels))[: self.num_channels]

  async def _enter_liquid(
    self,
    plate: TecanPlate,
    channels: Sequence[int],
    tip_length: float,
    lowest: float,
    immersion_depth: float,
    depths: Sequence[int],
    liquid_height: Optional[float],
    sensitivity: int,
  ) -> List[int]:
    """Lower some channels into the liquid, at a height or where they detect it: as `_search_liquid`."""
    if liquid_height is None:
      return await self._search_liquid(
        plate, channels, tip_length, lowest, immersion_depth, depths, sensitivity
      )
    z = mm_to_increments(self._get_z(plate, plate.z_max, tip_length) + liquid_height)
    z -= mm_to_increments(immersion_depth)
    await self._send("SSZ", self._each(channels, mm_to_increments(self.default_search_speed)))
    await self._send("MAZ", self._each(channels, z))
    return (await self._request("RPZ", 0, count=self.num_channels))[: self.num_channels]

  def _check_heights(
    self,
    plate: TecanPlate,
    tip_length: float,
    lowest: float,
    liquid_height: Optional[float],
    below: float,
  ) -> None:
    """Refuse a height, in mm above the plate's lowest, that is too low to go `below` it or too high."""
    if liquid_height is None:
      return
    z = self._get_z(plate, plate.z_max, tip_length) + liquid_height
    highest = self._get_z(plate, plate.z_start, tip_length)
    if z - below < lowest - 1e-6 or z > highest:
      raise ValueError(f"the channels cannot go to {liquid_height} mm in {plate.name}")

  @staticmethod
  def _get_depth(plate: TecanPlate, volume: float) -> int:
    """How far a volume moves the surface in a plate, rounded up, in tenths of a millimetre."""
    return math.ceil(round(10 * volume / plate.area, 6)) if plate.area > 0 else 0

  @staticmethod
  def _get_following_speed(depth: int, steps: int, speed: int) -> int:
    """How fast a channel follows the surface so that it arrives with the plunger, in tenths of a
    millimetre per second."""
    if depth == 0 or steps == 0:
      return 1
    return max(1, math.ceil(depth * speed / (2 * abs(steps))))

  async def _stroke(
    self, channels: Sequence[int], steps: Sequence[int], depths: Sequence[int], speed: int
  ) -> None:
    """Move the plungers while the channels follow the surface. Positive draws and goes down."""
    if any(depths):
      following = [self._get_following_speed(d, s, speed) for d, s in zip(depths, steps)]
      await self._send("SSZ", self._each(channels, following))
    down = [-depth if step > 0 else depth for depth, step in zip(depths, steps)]
    await self._send("STZ", self._each(channels, down))
    await self._send("MTR", self._each(channels, list(steps)))

  def _check_volumes(self, volumes: Sequence[float], channels: Sequence[int]) -> None:
    """Refuse volumes that are not one per channel, or that no syringe holds."""
    if len(volumes) != len(channels):
      raise ValueError(f"{len(volumes)} volumes were given for {len(channels)} channels")
    for volume in volumes:
      self._check_range("volume", volume, (0.0, float(self._require_syringe())))

  def _check_strokes(
    self, channels: Sequence[int], plungers: Sequence[int], steps: Sequence[int]
  ) -> None:
    """Refuse strokes that take a plunger out of its syringe or overfill a tip."""
    for channel, step in zip(channels, steps):
      end = plungers[channel] + step
      limit = self._stroke_steps
      if channel in self._tips:
        limit = min(limit, self._ul_to_steps(self._tips[channel].maximal_volume))
      if not 0 <= end <= limit:
        raise ValueError(
          f"the plunger of channel {channel} would go to {self._steps_to_ul(end):.1f} uL, out of 0 "
          f"to {self._steps_to_ul(limit):.1f}"
        )

  async def probe_liquid_heights(
    self,
    wells: Sequence[Well],
    use_channels: Optional[Sequence[int]] = None,
    minimum_height: float = 0.0,
  ) -> List[Optional[float]]:
    """Find the liquid surface with each channel, then raise them. Tips must be conductive.

    Args:
      wells: one per channel, in one column. A trough's well may be given for several channels.
      use_channels: which channels, 0-indexed from the back. The rearmost ones when None.
      minimum_height: how far above the plate's lowest pipetting height the search ends, in mm.

    Returns:
      How high the surface is above the plate's lowest pipetting height, in mm, one per well. None
      where a channel met no liquid.
    """
    channels = self._resolve_channels(use_channels, len(wells))
    plate, tip_length = self._get_plate(wells), self._mounted_length(channels)
    place = self._get_place(wells, channels)
    bottom = self._get_z(plate, plate.z_max, tip_length)
    travel = self._get_z(plate, plate.z_start, tip_length) + self._travel_clearance
    missed: List[int] = []
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(place, channels, min(travel, self._configuration.z_max))
      try:
        zs = await self._search_liquid(
          plate, channels, tip_length, bottom + minimum_height, 0.0, [0] * len(channels)
        )
      except EVONoLiquidError as error:
        states = str((await self._send("REE"))[0])
        zs = (await self._request("RPZ", 0, count=self.num_channels))[: self.num_channels]
        missed = [c for c in channels if ord(states[3 + c]) - 0x40 == error.code]
        if len(missed) == 0:
          missed = list(channels)
      await self.move_to_safe_z()
    return [None if c in missed else round(increments_to_mm(zs[c]) - bottom, 1) for c in channels]

  # -- pipetting ----------------------------------------------------------------------------

  def _limit_flow_rate(self, flow_rate: float, breakoff: bool = False) -> float:
    """A liquid class's flow rate, no faster than the syringes allow."""
    return min(flow_rate, SYRINGE_FLOW_RATES[self._require_syringe()][1 if breakoff else 0])

  @staticmethod
  def _pick(given: Optional[T], of_class: Optional[T], default: T) -> T:
    """The value given, or else the liquid class's, or else the default."""
    if given is not None:
      return given
    return default if of_class is None else of_class

  async def aspirate(
    self,
    wells: Sequence[Well],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]] = None,
    liquid_class: Optional[LiHaLiquidClass] = None,
    flow_rate: Optional[float] = None,
    liquid_height: Optional[float] = None,
    immersion_depth: Optional[float] = None,
    minimum_height: float = 0.0,
    system_air_volume: Optional[float] = None,
    leading_air_volume: Optional[float] = None,
    leading_air_flow_rate: Optional[float] = None,
    trailing_air_volume: Optional[float] = None,
    trailing_air_flow_rate: Optional[float] = None,
    settling_time: Optional[float] = None,
  ) -> None:
    """Draw liquid with each channel, following the surface, then raise the channels.

    What is left as None comes from the liquid class, or from the arm's `default_*` without one.

    Args:
      wells: one per channel, in one column. A trough's well may be given for several channels.
      volumes: in uL, one per channel. A liquid class corrects them; without one the plungers move
        by just that much.
      use_channels: which channels, 0-indexed from the back. The rearmost ones when None.
      liquid_class: how the liquid is handled. Its flow rates are held to what the syringes allow.
      flow_rate: in uL/s.
      liquid_height: where the surface is, in mm above the plate's lowest pipetting height. None
        detects it, which needs conductive tips.
      immersion_depth: how far below the surface the channels draw, in mm.
      minimum_height: how far above the plate's lowest pipetting height the channels stay, in mm.
      system_air_volume: air that stays between the system liquid and what is drawn, in uL. What the
        channels already hold counts.
      leading_air_volume: air drawn before the liquid and pushed out after the last of it, in uL.
      leading_air_flow_rate: how fast the air before the liquid is drawn, in uL/s.
      trailing_air_volume: air drawn after leaving the liquid, so that nothing drips, in uL.
      trailing_air_flow_rate: how fast that is drawn, in uL/s.
      settling_time: how long the channels stay in the liquid afterwards, in seconds.

    Raises:
      EVONoLiquidError: If a channel met no liquid. Nothing was drawn, and the channels are raised.
      RuntimeError: If a channel has no tip.
      ValueError: If the volumes do not fit, or the channels cannot go there.
    """
    channels = self._resolve_channels(use_channels, len(wells))
    self._check_volumes(volumes, channels)
    c = liquid_class
    if c is not None:
      volumes = [c.compute_corrected_volume(volume) for volume in volumes]
    fast = self._limit_flow_rate(c.aspiration_flow_rate) if c is not None else None
    speed = self._flow_rate_to_speed(self._pick(flow_rate, fast, self.default_aspiration_flow_rate))
    immersion = self._pick(
      immersion_depth, None if c is None else c.immersion_depth, self.default_immersion_depth
    )
    system = self._pick(
      system_air_volume, None if c is None else c.system_air_volume, self.default_system_air_volume
    )
    before = self._pick(
      leading_air_volume,
      None if c is None else c.leading_air_volume,
      self.default_leading_air_volume,
    )
    after = self._pick(
      trailing_air_volume,
      None if c is None else c.trailing_air_volume,
      self.default_trailing_air_volume,
    )
    if min(system, before, after, immersion, minimum_height) < 0:
      raise ValueError("air volumes, immersion depth and minimum height must not be negative")
    before_speed = self._flow_rate_to_speed(
      self._pick(
        leading_air_flow_rate,
        None if c is None else c.leading_air_flow_rate,
        self.default_air_flow_rate,
      )
    )
    after_speed = self._flow_rate_to_speed(
      self._pick(
        trailing_air_flow_rate,
        None if c is None else c.trailing_air_flow_rate,
        self.default_air_flow_rate,
      )
    )
    settle = self._pick(
      settling_time,
      None if c is None else c.aspiration_settling_time,
      self.default_aspiration_settling_time,
    )
    retract_speed = self._pick(
      None, None if c is None else c.retract_speed, self.default_retract_speed
    )
    plate, tip_length = self._get_plate(wells), self._mounted_length(channels)
    place = self._get_place(wells, channels)
    lowest = self._get_z(plate, plate.z_max, tip_length) + minimum_height
    travel = self._get_z(plate, plate.z_start, tip_length) + self._travel_clearance
    depths = [self._get_depth(plate, volume) for volume in volumes]
    self._check_heights(
      plate, tip_length, lowest, liquid_height, immersion + increments_to_mm(max(depths))
    )
    plungers = await self._request_plungers()
    stays, leaves = self._ul_to_steps(system), self._ul_to_steps(before)
    leading = [max(0, stays - plungers[channel]) + leaves for channel in channels]
    steps = [self._ul_to_steps(volume) for volume in volumes]
    trailing = self._ul_to_steps(after)
    self._check_strokes(channels, plungers, [a + s + trailing for a, s in zip(leading, steps)])
    missed: Optional[EVONoLiquidError] = None
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(place, channels, min(travel, self._configuration.z_max))
      await self._draw_air(channels, leading, before_speed)
      try:
        zs = await self._enter_liquid(
          plate,
          channels,
          tip_length,
          lowest,
          immersion,
          depths,
          liquid_height,
          1 if c is None else c.detection_sensitivity,
        )
      except EVONoLiquidError as error:
        missed = error
      else:
        await self._set_plunger_speed(channels, speed)
        await self._stroke(channels, steps, depths, speed)
        await asyncio.sleep(settle)
        clear = mm_to_increments(immersion + self._surface_clearance)
        top = mm_to_increments(self._configuration.z_max)
        await self._send("SSZ", self._each(channels, mm_to_increments(retract_speed)))
        await self._send(
          "MAZ", self._each(channels, [min(zs[channel] + clear, top) for channel in channels])
        )
        await self._draw_air(channels, [trailing] * len(channels), after_speed)
        for channel, lead in zip(channels, leading):
          if channel not in self._air_above:
            self._air_above[channel] = (leaves, plungers[channel] + lead - leaves)
          self._trailing_air[channel] = trailing
      await self.move_to_safe_z()
    if missed is not None:
      raise missed

  def _get_dispense_steps(
    self, channels: Sequence[int], plungers: Sequence[int], volumes: Sequence[float]
  ) -> List[int]:
    """How far the plungers go to push volumes out, with the air below them, and with the air above
    that leaves with the last liquid when nothing else is left."""
    steps = []
    for channel, volume in zip(channels, volumes):
      step = self._ul_to_steps(volume) + self._trailing_air.get(channel, 0)
      leaves, stays = self._air_above.get(channel, (0, 0))
      # Portions are rounded one by one, so together they may be a few steps off.
      if leaves > 0 and abs(plungers[channel] - step - leaves - stays) <= 3:
        step = plungers[channel] - stays
      steps.append(-step)
    return steps

  async def dispense(
    self,
    wells: Sequence[Well],
    volumes: Sequence[float],
    use_channels: Optional[Sequence[int]] = None,
    liquid_class: Optional[LiHaLiquidClass] = None,
    flow_rate: Optional[float] = None,
    breakoff_flow_rate: Optional[float] = None,
    height: Optional[float] = None,
    touch_liquid: Optional[bool] = None,
    minimum_height: float = 0.0,
    blow_out: bool = False,
    settling_time: Optional[float] = None,
  ) -> None:
    """Push liquid out of each channel, with the air drawn after it, then raise the channels.

    What is left as None comes from the liquid class, or from the arm's `default_*` without one.

    Args:
      wells: one per channel, in one column. A trough's well may be given for several channels.
      volumes: in uL, one per channel. A liquid class corrects them, as it did when they were drawn.
      use_channels: which channels, 0-indexed from the back. The rearmost ones when None.
      liquid_class: the class the liquid was drawn with.
      flow_rate: in uL/s.
      breakoff_flow_rate: how fast the plungers move at the end, in uL/s, to cut the last drop off.
      height: how high the ends stand, in mm above the plate's lowest pipetting height. The plate's
        own dispense height when None.
      touch_liquid: whether to detect the surface and dispense just above it, rising with it. The
        tips must be conductive.
      minimum_height: how far above the plate's lowest pipetting height the channels stay, in mm.
      blow_out: whether to push out all the air, too, which empties the channels.
      settling_time: how long the channels stay there afterwards, in seconds.

    Raises:
      EVONoLiquidError: If a channel met no liquid. Nothing was dispensed, and the channels are raised.
      RuntimeError: If a channel has no tip.
      ValueError: If a channel holds less, or the channels cannot go there.
    """
    channels = self._resolve_channels(use_channels, len(wells))
    self._check_volumes(volumes, channels)
    c = liquid_class
    fast = slow = None
    if c is not None:
      volumes = [c.compute_corrected_volume(volume) for volume in volumes]
      fast = self._limit_flow_rate(c.dispense_flow_rate)
      slow = self._limit_flow_rate(c.breakoff_flow_rate, breakoff=True)
    touch = self._pick(touch_liquid, None if c is None else c.touch_liquid, False)
    if touch and height is not None:
      raise ValueError("give a height or touch the liquid, not both")
    if minimum_height < 0:
      raise ValueError("minimum_height must not be negative")
    speed = self._flow_rate_to_speed(self._pick(flow_rate, fast, self.default_dispense_flow_rate))
    breakoff = self._flow_rate_to_speed(
      self._pick(breakoff_flow_rate, slow, self.default_breakoff_flow_rate), breakoff=True
    )
    settle = self._pick(
      settling_time,
      None if c is None else c.dispense_settling_time,
      self.default_dispense_settling_time,
    )
    plate, tip_length = self._get_plate(wells), self._mounted_length(channels)
    place = self._get_place(wells, channels)
    bottom = self._get_z(plate, plate.z_max, tip_length)
    lowest = bottom + minimum_height
    self._check_heights(plate, tip_length, lowest, height, 0.0)
    if touch:
      start = self._get_z(plate, plate.z_start, tip_length) + self._travel_clearance
      z = min(start, self._configuration.z_max)
    elif height is not None:
      z = bottom + height
    else:
      z = self._get_z(plate, plate.z_dispense, tip_length)
    plungers = await self._request_plungers()
    steps = self._get_dispense_steps(channels, plungers, volumes)
    self._check_strokes(channels, plungers, steps)
    depths = [self._get_depth(plate, self._steps_to_ul(-step)) if touch else 0 for step in steps]
    missed: Optional[EVONoLiquidError] = None
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(place, channels, z)
      try:
        if touch:
          await self._search_liquid(
            plate,
            channels,
            tip_length,
            lowest,
            -1.0,
            [0] * len(channels),
            1 if c is None else c.detection_sensitivity,
          )
      except EVONoLiquidError as error:
        missed = error
      else:
        await self._set_plunger_speed(channels, speed, breakoff)
        await self._stroke(channels, steps, depths, speed)
        for channel, step in zip(channels, steps):
          self._trailing_air.pop(channel, None)
          if plungers[channel] + step <= self._air_above.get(channel, (0, 0))[1]:
            self._air_above.pop(channel, None)
        if blow_out:
          await self._empty(channels, speed, breakoff)
        await asyncio.sleep(settle)
      await self.move_to_safe_z()
    if missed is not None:
      raise missed

  async def mix(
    self,
    wells: Sequence[Well],
    volumes: Sequence[float],
    repetitions: int,
    use_channels: Optional[Sequence[int]] = None,
    liquid_class: Optional[LiHaLiquidClass] = None,
    aspiration_flow_rate: Optional[float] = None,
    dispense_flow_rate: Optional[float] = None,
    breakoff_flow_rate: Optional[float] = None,
    liquid_height: Optional[float] = None,
    immersion_depth: Optional[float] = None,
    minimum_height: float = 0.0,
    system_air_volume: Optional[float] = None,
    settling_time: Optional[float] = None,
  ) -> None:
    """Draw and push out liquid again and again without leaving it, then raise the channels.

    The system air stays in the channels. What is left as None is as for `aspirate` and `dispense`.

    Args:
      wells: as for `aspirate`.
      volumes: in uL per stroke, one per channel. A liquid class does not correct them.
      repetitions: how many times to draw and push out.
      use_channels: as for `aspirate`.
      liquid_class: as for `aspirate`.
      aspiration_flow_rate: how fast to draw, in uL/s.
      dispense_flow_rate: how fast to push out, in uL/s.
      breakoff_flow_rate: how fast the plungers move at the end of pushing out, in uL/s.
      liquid_height: as for `aspirate`.
      immersion_depth: as for `aspirate`.
      minimum_height: as for `aspirate`.
      system_air_volume: as for `aspirate`.
      settling_time: how long the channels stand still after each stroke, in seconds.

    Raises:
      EVONoLiquidError: If a channel met no liquid. Nothing was drawn, and the channels are raised.
      RuntimeError: If a channel has no tip.
      ValueError: If the volumes do not fit, or the channels cannot go there.
    """
    channels = self._resolve_channels(use_channels, len(wells))
    self._check_volumes(volumes, channels)
    if repetitions < 1:
      raise ValueError(f"repetitions must be at least 1, got {repetitions}")
    c = liquid_class
    draw = push = slow = None
    if c is not None:
      draw = self._limit_flow_rate(c.aspiration_flow_rate)
      push = self._limit_flow_rate(c.dispense_flow_rate)
      slow = self._limit_flow_rate(c.breakoff_flow_rate, breakoff=True)
    draw_speed = self._flow_rate_to_speed(
      self._pick(aspiration_flow_rate, draw, self.default_aspiration_flow_rate)
    )
    # Pushing out as fast as a free dispense would splash: by default it is as slow as drawing.
    push_speed = self._flow_rate_to_speed(
      self._pick(dispense_flow_rate, push, self.default_aspiration_flow_rate)
    )
    breakoff = self._flow_rate_to_speed(
      self._pick(breakoff_flow_rate, slow, self.default_breakoff_flow_rate), breakoff=True
    )
    immersion = self._pick(
      immersion_depth, None if c is None else c.immersion_depth, self.default_immersion_depth
    )
    system = self._pick(
      system_air_volume, None if c is None else c.system_air_volume, self.default_system_air_volume
    )
    if min(system, immersion, minimum_height) < 0:
      raise ValueError("air volume, immersion depth and minimum height must not be negative")
    air_speed = self._flow_rate_to_speed(
      self._pick(None, None if c is None else c.leading_air_flow_rate, self.default_air_flow_rate)
    )
    settle = self._pick(
      settling_time,
      None if c is None else c.aspiration_settling_time,
      self.default_aspiration_settling_time,
    )
    retract_speed = self._pick(
      None, None if c is None else c.retract_speed, self.default_retract_speed
    )
    plate, tip_length = self._get_plate(wells), self._mounted_length(channels)
    place = self._get_place(wells, channels)
    lowest = self._get_z(plate, plate.z_max, tip_length) + minimum_height
    start = self._get_z(plate, plate.z_start, tip_length)
    depths = [self._get_depth(plate, volume) for volume in volumes]
    self._check_heights(
      plate, tip_length, lowest, liquid_height, immersion + increments_to_mm(max(depths))
    )
    plungers = await self._request_plungers()
    held = self._ul_to_steps(system)
    leading = [max(0, held - plungers[channel]) for channel in channels]
    steps = [self._ul_to_steps(volume) for volume in volumes]
    self._check_strokes(channels, plungers, [a + s for a, s in zip(leading, steps)])
    missed: Optional[EVONoLiquidError] = None
    async with self._driver.x_axis.path(self, place.x):
      await self._approach(
        place, channels, min(start + self._travel_clearance, self._configuration.z_max)
      )
      await self._draw_air(channels, leading, air_speed)
      try:
        await self._enter_liquid(
          plate,
          channels,
          tip_length,
          lowest,
          immersion,
          depths,
          liquid_height,
          1 if c is None else c.detection_sensitivity,
        )
      except EVONoLiquidError as error:
        missed = error
      else:
        for _ in range(repetitions):
          await self._set_plunger_speed(channels, draw_speed)
          await self._stroke(channels, steps, depths, draw_speed)
          await asyncio.sleep(settle)
          await self._set_plunger_speed(channels, push_speed, breakoff)
          await self._stroke(channels, [-step for step in steps], depths, push_speed)
          await asyncio.sleep(settle)
        await self._send("SSZ", self._each(channels, mm_to_increments(retract_speed)))
        await self._send("MAZ", self._each(channels, mm_to_increments(start)))
      await self.move_to_safe_z()
    if missed is not None:
      raise missed
