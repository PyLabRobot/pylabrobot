"""The pipetting channels: the row of independently driven pipettes on an arm."""

import asyncio
import dataclasses
import datetime
import enum
import functools
import logging
import math
import re
import warnings
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import (
  TYPE_CHECKING,
  Any,
  AsyncIterator,
  Awaitable,
  Callable,
  Dict,
  Iterable,
  List,
  Literal,
  Mapping,
  Optional,
  Sequence,
  Tuple,
  TypeVar,
  Union,
  cast,
)

from typing_extensions import TypeAlias

from pylabrobot.hamilton.liquid_class_resolver import (
  ASPIRATE_CLASS_ATTRIBUTES,
  DISPENSE_CLASS_ATTRIBUTES,
  check_volume_arguments,
  from_class,
  get_volumes_and_classes,
  per_container,
)
from pylabrobot.hamilton.liquid_classes import HamiltonLiquidClass
from pylabrobot.hamilton.protocol.text.framing import parse_firmware_version_date
from pylabrobot.hamilton.star.driver.deprecated_ranges import deprecated_range_in_tenths
from pylabrobot.hamilton.star.driver.errors import (
  HamiltonNoTipError,
  NoTeachInSignalError,
  STARFirmwareError,
  channels_that_faulted,
)
from pylabrobot.hamilton.star.driver.lld_mode import LLDMode
from pylabrobot.hamilton.star.driver.lock import CHANNEL_MODULE_LETTERS, _FirmwareLock
from pylabrobot.lib.liquid_handling.channel_positioning import compute_channel_offsets
from pylabrobot.lib.liquid_handling.mix import Mix
from pylabrobot.lib.liquid_handling.pipette_batch_scheduling import (
  ChannelBatch,
  plan_batches,
  validate_channel_selections,
)
from pylabrobot.lib.liquid_handling.tip_consolidation import plan_tip_consolidation
from pylabrobot.lib.liquid_handling.tip_presence_probing import (
  probe_tip_inventory as _probe_tip_inventory,
)
from pylabrobot.lib.liquid_handling.tip_presence_probing import (
  probe_tip_presence_via_pickup as _probe_tip_presence_via_pickup,
)
from pylabrobot.resources.container import Container
from pylabrobot.resources.coordinate import Coordinate
from pylabrobot.resources.errors import HasTipError, NoTipError
from pylabrobot.resources.hamilton.tip_creators import HamiltonTip, TipDropMethod, TipPickupMethod
from pylabrobot.resources.n_channel_pipettes import NChannelPipette, TipMountingShaft
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.tip import Tip
from pylabrobot.resources.tip_rack import (
  TipRack,
  TipSpot,
  check_tip_racks_available,
)
from pylabrobot.resources.volume_tracker import VolumeTracker, does_volume_tracking
from pylabrobot.resources.well import Well

if TYPE_CHECKING:
  from pylabrobot.hamilton.star.driver.features.x_arm import XArm
  from pylabrobot.hamilton.star.driver.master import STARDriver

logger = logging.getLogger(__name__)

ANY_COLUMN = 1e6
"""An X tolerance wider than any deck: X alone never splits a tip command into batches, so spots
spread across columns go out in one, as legacy sends them."""

T = TypeVar("T")

ChannelType = Literal["ML_STAR", "ML_STAR_RPC"]
HeadType = Literal["ML_STAR", "ML_STAR_PLE", "ML_STAR_RPC"]
StopDiscType = Literal["core_i", "core_ii"]
PressureADC = Literal["Renesas_X9268", "Analog_Devices_AD5263"]


@dataclass
class PipetteConfiguration:
  """The hardware fitted to a single pipetting channel.

  Read off the channel itself. Every field is None until it has been read.
  """

  channel_type: Optional[ChannelType] = None
  head_type: Optional[HeadType] = None
  stop_disc_type: Optional[StopDiscType] = None
  pressure_adc: Optional[PressureADC] = None
  firmware_version: Optional[str] = None
  width: Optional[float] = None
  """How wide the pipette is, in mm. Two channels cannot sit closer than this in Y."""


@dataclass
class PipettesConfiguration:
  """Configuration for the pipetting channels, and for each channel in turn.

  The encoder resolutions convert between the units a command carries on the wire (increments)
  and the units the driver speaks (mm, uL). They are properties of the channel drives and are
  identical across a device's channels, so they are held once, not per channel.

  `channels` holds what each individual channel carries. It is empty until setup has counted the
  channels; only the device reports how many there are.
  """

  hardware_query_first_year: int = 2017
  """Firmware from 2016 or older does not carry the hardware query."""

  initialize_y_range: Tuple[float, float] = (217.5, 405.0)
  """The Y band the channels spread across during the initialization procedure, in mm."""

  initialize_begin_of_tip_deposit: float = 245.0
  """Where the procedure begins depositing whatever is mounted, in mm."""

  initialize_end_of_tip_deposit: float = 122.0
  """Where it ends, in mm."""

  initialize_z_position_at_end: float = 360.0
  """Where the channels are left along Z when it finishes, in mm."""

  initialize_tip_type: int = 4
  initialize_discarding_method: int = 0

  initialize_read_timeout: int = 120
  """How long to wait for the procedure, in seconds. The channels travel to the waste and eject
  there, so the reply is a long time coming."""

  x_reference_anchor: str = "c"
  """Along X every channel sits at the arm's own reference point: the master and the X-drive board
  report the same position, so a channel's X is the arm's."""
  y_reference_anchor: str = "c"
  z_reference_anchor: str = "b"
  """Along Z the drive reports the bottom of the tip mounting shaft, which is what Hamilton's
  firmware calls the stop disc. A channel carrying a shaft is anchored on the shaft's end rather
  than on this, which then applies only to one that carries none."""

  y_drive_mm_per_increment: float = 0.046302083
  z_drive_mm_per_increment: float = 0.01072765

  z_range_increments: Tuple[int, int] = (9_320, 31_200)
  """The Z travel the drive counts in, in increments, lowest first. The floor is the deck
  surface, which is as low as a stop disc goes."""

  # -- what a channel's own Y drive accepts --
  y_range_increments: Tuple[int, int] = (0, 13_714)
  y_drive_speed_range_increments: Tuple[int, int] = (20, 8_000)
  y_drive_acceleration_level_range: Tuple[int, int] = (1, 4)
  """Each level is `level * 5000` increments/s2: 231.5, 463.0, 694.5, 926.0 mm/s2."""
  y_drive_current_limit_range: Tuple[int, int] = (0, 7)
  clld_detection_edge_range: Tuple[int, int] = (0, 1_023)
  clld_detection_drop_range: Tuple[int, int] = (0, 1_023)
  lld_post_detection_distance_range_increments: Tuple[int, int] = (0, 9_999)
  lld_max_delta_range_increments: Tuple[int, int] = (0, 9_999)
  """How far a pressure detection may sit from the capacitive one verifying it, in Z increments."""
  plld_detection_edge_range: Tuple[int, int] = (0, 1_023)
  plld_detection_drop_range: Tuple[int, int] = (0, 1_023)
  plld_foam_detection_drop_range: Tuple[int, int] = (0, 1_023)
  plld_foam_detection_edge_tolerance_range: Tuple[int, int] = (0, 1_023)
  plld_foam_ad_values_range: Tuple[int, int] = (0, 4_999)
  plld_foam_search_speed_range_increments: Tuple[int, int] = (20, 13_500)

  # -- what a channel's own Z drive accepts, for the moves addressed to the channel itself --
  z_drive_speed_range_increments: Tuple[int, int] = (20, 15_000)
  z_drive_acceleration_range_increments: Tuple[int, int] = (5, 150)
  """Counted in thousands of increments per second squared, unlike the speeds beside it."""
  z_drive_current_limit_range: Tuple[int, int] = (0, 7)
  z_touch_pwm_range: Tuple[int, int] = (0, 125)
  """What a z-touch search's force limiter and push-down force are set in."""
  drive_parameters: Dict[str, int] = field(
    default_factory=lambda: {"zv": 5, "zr": 3, "yv": 4, "yr": 1}
  )
  """The stored drive parameters a channel reads and writes, and their widths on the wire."""

  z_range: Tuple[float, float] = (99.98, 334.7)
  """The Z window the channels reach, in mm, lowest first.

  What the drive counts, until setup replaces the ceiling with what `probe_z_max` read off this
  device's channels. The floor is the deck surface either way."""
  dispensing_drive_mm_per_increment: float = 0.002734375
  dispensing_drive_uL_per_increment: float = 0.046876
  dispensing_drive_speed_range_increments: Tuple[int, int] = (20, 13_500)
  dispensing_drive_acceleration_range_increments: Tuple[int, int] = (1, 100)
  """Counted in increments per second squared, unlike the Z drive's."""
  dispensing_drive_current_limit_range: Tuple[int, int] = (0, 7)
  dispensing_drive_volume_range_increments: Tuple[int, int] = (0, 26_666)
  # `Px DS`, the piston moved where it stands: its target (-45 to 1250 uL) and acceleration.
  dispensing_drive_position_range_increments: Tuple[int, int] = (-960, 26_666)
  dispensing_drive_move_acceleration_range_increments: Tuple[int, int] = (5, 600)
  """Counted in thousands of increments per second squared, unlike `Px DC`'s."""
  # `Px DC`, the standalone air draw: its volume and its mechanical clearance steps.
  blow_out_air_draw_range_increments: Tuple[int, int] = (0, 9_999)
  mechanical_clearance_steps_range: Tuple[int, int] = (0, 999)
  # The aspiration and dispense commands' fields.
  pipetting_volume_range: Tuple[float, float] = (0.0, 1_250.0)
  pipetting_speed_range: Tuple[float, float] = (0.4, 500.0)
  pipetting_distance_range: Tuple[float, float] = (0.0, 360.0)
  swap_speed_range: Tuple[float, float] = (0.3, 160.0)
  transport_air_volume_range: Tuple[float, float] = (0.0, 50.0)
  blow_out_air_volume_range: Tuple[float, float] = (0.0, 999.9)
  pre_wetting_volume_range: Tuple[float, float] = (0.0, 99.9)
  clot_detection_height_range: Tuple[float, float] = (0.0, 50.0)
  settling_time_range: Tuple[float, float] = (0.0, 9.9)
  mix_cycles_range: Tuple[int, int] = (0, 99)
  mix_position_range: Tuple[float, float] = (0.0, 90.0)
  # The ratio times 1000.
  second_section_ratio_range: Tuple[float, float] = (0.0, 1_000.0)
  lld_sensitivity_range: Tuple[int, int] = (1, 4)
  z_touch_off_position_range: Tuple[float, float] = (0.0, 10.0)
  dual_lld_height_difference_range: Tuple[float, float] = (0.0, 9.9)
  limit_curve_index_range: Tuple[int, int] = (0, 999)
  stop_back_volume_range: Tuple[float, float] = (0.0, 18.0)
  side_touch_off_distance_range: Tuple[float, float] = (0.0, 4.5)

  channel_size_z: float = 140.0
  """How tall to model a channel, in mm. Not read from anywhere: how far a channel extends is not
  something the device reports."""

  channels: List[PipetteConfiguration] = field(default_factory=list)
  """One entry per channel, in channel order."""

  # -- conversions: the wire counts in increments, the driver speaks mm and uL ---------------

  def y_drive_increments_to_mm(self, increments: int) -> float:
    """A Y-drive position in mm, from the increments the drive counts in."""
    return round(increments * self.y_drive_mm_per_increment, 2)

  def y_drive_mm_to_increments(self, mm: float) -> int:
    """A Y-drive position in increments, from mm."""
    return round(mm / self.y_drive_mm_per_increment)

  def z_drive_increments_to_mm(self, increments: int) -> float:
    """A Z-drive position in mm, from increments."""
    return round(increments * self.z_drive_mm_per_increment, 2)

  def z_drive_acceleration_increments_to_mm(self, increments: int) -> float:
    """A Z-drive acceleration in mm/s2, from the thousands of increments it is counted in."""
    return round(increments * self.z_drive_mm_per_increment * 1000, 1)

  def z_drive_acceleration_mm_to_increments(self, mm: float) -> int:
    """A Z-drive acceleration in increments, from mm/s2."""
    return round(mm / (self.z_drive_mm_per_increment * 1000))

  @property
  def y_speed_range(self) -> Tuple[float, float]:
    """Y-drive speed window (mm/s)."""
    low, high = self.y_drive_speed_range_increments
    return (self.y_drive_increments_to_mm(low), self.y_drive_increments_to_mm(high))

  @property
  def z_speed_range(self) -> Tuple[float, float]:
    """Z-drive speed window (mm/s)."""
    low, high = self.z_drive_speed_range_increments
    return (self.z_drive_increments_to_mm(low), self.z_drive_increments_to_mm(high))

  @property
  def z_acceleration_range(self) -> Tuple[float, float]:
    """Z-drive acceleration window (mm/s2)."""
    low, high = self.z_drive_acceleration_range_increments
    return (
      self.z_drive_acceleration_increments_to_mm(low),
      self.z_drive_acceleration_increments_to_mm(high),
    )

  def z_drive_mm_to_increments(self, mm: float) -> int:
    """A Z-drive position in increments, from mm."""
    return round(mm / self.z_drive_mm_per_increment)

  def dispensing_drive_increments_to_uL(self, increments: int) -> float:
    """A dispensing-drive position as the volume it holds, from increments."""
    return round(increments * self.dispensing_drive_uL_per_increment, 1)

  def dispensing_drive_uL_to_increments(self, uL: float) -> int:
    """A dispensing-drive position in increments, from the volume to hold."""
    return round(uL / self.dispensing_drive_uL_per_increment)

  def dispensing_drive_increments_to_mm(self, increments: int) -> float:
    """A dispensing-drive position as how far the piston has travelled, from increments."""
    return round(increments * self.dispensing_drive_mm_per_increment, 3)

  def dispensing_drive_mm_to_increments(self, mm: float) -> int:
    """A dispensing-drive position in increments, from how far the piston should travel."""
    return round(mm / self.dispensing_drive_mm_per_increment)

  def check_channels_agree(self) -> None:
    """Warn if the channels are not all running the same firmware.

    The resolutions above are held once for every channel, so they are one board's. Channels are
    replaced individually, and a channel on different firmware may not convert the same way. A
    device repaired piecemeal is the case this catches.
    """
    by_version: Dict[str, List[int]] = {}
    for channel, entry in enumerate(self.channels):
      if entry.firmware_version is not None:
        by_version.setdefault(entry.firmware_version, []).append(channel)
    if len(by_version) <= 1:
      return
    reported = "; ".join(
      f"{version} on channel{'s' if len(channels) > 1 else ''} "
      f"{', '.join(str(c) for c in channels)}"
      for version, channels in by_version.items()
    )
    logger.warning(
      "the pipetting channels are not all on the same firmware (%s). The conversion factors here "
      "are held once for every channel, so a channel on different firmware may convert "
      "differently, and the version recorded for the feature is channel %d's.",
      reported,
      next(iter(by_version.values()))[0],
    )

  def resolve_channels(self, num_channels: int) -> None:
    """Size `channels` against the device, once it has said how many channels it has.

    A list supplied up front is left as it is. A caller can configure channels before the device
    is known, and it is then checked, not overwritten.

    Args:
      num_channels: how many channels the device reported.

    Raises:
      ValueError: If a supplied list does not have one entry per channel.
    """
    if not self.channels:
      self.channels.extend(PipetteConfiguration() for _ in range(num_channels))
    elif len(self.channels) != num_channels:
      raise ValueError(f"configuration has {len(self.channels)} channels, expected {num_channels}")

  # -- deprecated --------------------------------------------------------------------------------

  pipetting_volume_range_increments = deprecated_range_in_tenths("pipetting_volume_range")
  pipetting_speed_range_increments = deprecated_range_in_tenths("pipetting_speed_range")
  pipetting_distance_range_increments = deprecated_range_in_tenths("pipetting_distance_range")
  swap_speed_range_increments = deprecated_range_in_tenths("swap_speed_range")
  transport_air_volume_range_increments = deprecated_range_in_tenths("transport_air_volume_range")
  blow_out_air_volume_range_increments = deprecated_range_in_tenths("blow_out_air_volume_range")
  pre_wetting_volume_range_increments = deprecated_range_in_tenths("pre_wetting_volume_range")
  clot_detection_height_range_increments = deprecated_range_in_tenths("clot_detection_height_range")
  settling_time_range_increments = deprecated_range_in_tenths("settling_time_range")
  mix_position_range_increments = deprecated_range_in_tenths("mix_position_range")
  second_section_ratio_range_increments = deprecated_range_in_tenths("second_section_ratio_range")
  z_touch_off_position_range_increments = deprecated_range_in_tenths("z_touch_off_position_range")
  dual_lld_height_difference_range_increments = deprecated_range_in_tenths(
    "dual_lld_height_difference_range"
  )
  stop_back_volume_range_increments = deprecated_range_in_tenths("stop_back_volume_range")
  side_touch_off_distance_range_increments = deprecated_range_in_tenths(
    "side_touch_off_distance_range"
  )


@dataclass(frozen=True)
class TADMCurve:
  """One recorded TADM pressure curve, read back from a channel's FIFO.

  Attributes:
    measurement_id: the 4-character label stamped on the recording (`nr`).
    operation: which stroke recorded it, from the liquid-handling-type field.
    had_error: whether the firmware flagged a TADM error on it.
    pressures: signed pressures in Pa, in time order.
  """

  measurement_id: str
  operation: Literal["aspirate", "dispense", "other"]
  had_error: bool
  pressures: List[int]


def _get_channels_that_met_no_tip(error: Exception) -> Optional[List[int]]:
  """The channels a pick-up's error says met no tip; None when anything failed otherwise.

  A channel over an empty spot answers `08/75`, "No tip picked up", as measured on the device.
  """
  if not isinstance(error, STARFirmwareError) or not error.errors:
    return None
  faulted = channels_that_faulted(error)
  if len(faulted) != len(error.errors):
    return None
  for cause in error.errors.values():
    if not isinstance(cause, HamiltonNoTipError) or cause.trace_information != 75:
      return None
  return sorted(faulted)


class Pipettes:
  """The pipetting channels.

  Reached as `driver.pipettes`. Individual channels are addressed as `P1`..`PG`. The commands
  that act on all of them at once go to the master, so this feature speaks to both.

  `configuration` holds what every channel shares, and one entry per channel in
  `configuration.channels`.
  """

  # The STAR's one LLD enum, as its channels have always reached it.
  LLDMode: TypeAlias = LLDMode

  class PressureLLDMode(enum.Enum):
    """What a pressure search stops at: the liquid, or the foam and then the liquid under it."""

    LIQUID = 0
    FOAM = 1

  # Y speed when the caller names none, in mm/s: just below the firmware's own (277.81).
  default_y_speed: float = 275.0
  # Y acceleration level when the caller names none, 1 (gentlest) to 4: the firmware's own.
  default_y_acceleration_level: int = 4
  # Z speed when the caller names none, in mm/s.
  default_z_speed: float = 125.0
  # Z acceleration when the caller names none, in mm/s2.
  default_z_acceleration: float = 800.0
  # Z drive current limit when the caller names none.
  default_z_current_limit: int = 3
  # Height the channels travel at when a command names none, in mm.
  default_minimum_traverse_height: float = 245.0
  # Containers within this X distance are probed in one batch, in mm.
  default_x_grouping_tolerance: float = 0.1
  # Immersion below a surface, found or an OFF liquid height over 0, in mm, unless the call gives
  # one; no lower than the floor sent. 0.0 without a surface, and under ZTOUCH.
  default_immersion_depth: float = 2.0
  # Behind `default_swap_speed`, in mm/s.
  _default_swap_speed: float = 4.0
  # Behind `default_lld_search_speed`, in mm/s.
  _default_lld_search_speed: float = 10.0
  # Behind `default_approach_speed`, in mm/s.
  _default_approach_speed: float = 125.0
  # How far above a container's top a liquid search starts, in mm: enough to clear a brim-full
  # well; more above a trough or tube, whose fill can dome.
  search_start_clearance: float = 5.0
  well_search_start_clearance: float = 2.0
  # A liquid search stops looking this far below the modelled cavity bottom, in mm: the seating
  # error of a plate, no more.
  search_limit_below_cavity_bottom: float = 1.0
  # A surface found more than this above its container's top, in mm, is refused: the seating
  # error of a plate, no more.
  surface_limit_above_top: float = 1.0
  # A Z-touch starts this fraction of the cavity depth above the cavity bottom: the channels get
  # there fast, then touch slowly. Never under the tracked liquid; the top when tracking is off.
  ztouch_search_start_fraction: float = 0.5
  # A Z-touch looks this far below the modelled cavity bottom, in mm: a floor off the model is
  # still met; each end no lower than the channel reaches.
  ztouch_search_limit_below_cavity_bottom: float = 10.0
  # The channels of a batch set off on their Z-touch one after another, this long apart, in s.
  ztouch_cascade_interval: float = 0.25
  # A Z-touch aspirate lifts the tip this far off the cavity bottom it touched, in mm, so the
  # channels drawing together do not press on what lies underneath.
  ztouch_aspirate_height_above_bottom: float = 0.2
  # A Z-touch dispense lifts the tip this far off the cavity bottom it touched, in mm, so the
  # orifice is not sealed on it.
  ztouch_dispense_height_above_bottom: float = 0.2
  # A z-touch that ran to its end met nothing: it stops up to this far above the end, in mm (0.41
  # seen; floors were touched from 1.23 up), ...
  _ztouch_end_allowance: float = 0.5
  # ... or, answered with error 63, its position read lands up to this far past it (0.13 to 1.06).
  _ztouch_past_end_allowance: float = 1.1

  def __init__(self, driver: "STARDriver", configuration: Optional[PipettesConfiguration] = None):
    """
    Args:
      driver: the driver to send commands through.
      configuration: the channels' device facts. Defaults to `PipettesConfiguration()`.
    """
    self._driver = driver
    # One resource per channel, in channel order, when the driver was given a deck. Setup puts them
    # on the arm; the reads keep them in step. Without a deck the list stays empty.
    self.resources: List[Resource] = []
    # Where each piston stands, in uL, by channel, as last read; empty until a piston is read.
    self.piston_positions: List[float] = []
    # The transport air each channel's tip holds, in uL, by channel: an aspirate adds its own, and
    # the next dispense pushes it all out ahead of the liquid, then draws its own.
    self._held_transport_air: Dict[int, float] = {}
    # The tip each channel last picked up, and the spot it came from, by channel: `return_tips`
    # puts a tip back there, on whichever channel that same tip is now.
    self._tip_pick_up_spots: Dict[int, Tuple[Tip, TipSpot]] = {}
    self.configuration = configuration or PipettesConfiguration()

  @property
  def default_lld_search_speed(self) -> float:
    """In mm/s: of the search `lld_mode` runs, for the liquid or the floor, where an aspirate or
    dispense gives no search speed; the probe methods have their own. Checked against
    `configuration.z_speed_range` when assigned."""
    return self._default_lld_search_speed

  @default_lld_search_speed.setter
  def default_lld_search_speed(self, speed: float) -> None:
    low, high = self.configuration.z_speed_range
    if not low <= speed <= high:
      raise ValueError(f"default_lld_search_speed must be between {low} and {high}, is {speed}")
    self._default_lld_search_speed = speed

  @property
  def default_approach_speed(self) -> float:
    """In mm/s: down to the start of the search `lld_mode` runs, where an aspirate or dispense gives
    no approach speed; the probe methods have their own. Checked against
    `configuration.z_speed_range` when assigned."""
    return self._default_approach_speed

  @default_approach_speed.setter
  def default_approach_speed(self, speed: float) -> None:
    low, high = self.configuration.z_speed_range
    if not low <= speed <= high:
      raise ValueError(f"default_approach_speed must be between {low} and {high}, is {speed}")
    self._default_approach_speed = speed

  @property
  def default_swap_speed(self) -> float:
    """In mm/s: into and out of the liquid where neither the call nor a liquid class gives a swap
    speed. Checked against `configuration.swap_speed_range` when assigned."""
    return self._default_swap_speed

  @default_swap_speed.setter
  def default_swap_speed(self, speed: float) -> None:
    low, high = self.configuration.swap_speed_range
    if not low <= speed <= high:
      raise ValueError(f"default_swap_speed must be between {low} and {high}, is {speed}")
    self._default_swap_speed = speed

  # -- addressing ------------------------------------------------------------

  @staticmethod
  def channel_id(channel: int) -> str:
    """The module a channel is addressed by. Channel 0 is the one at the back."""
    return "P" + CHANNEL_MODULE_LETTERS[channel]

  @staticmethod
  def channel_from_module(module: str) -> Optional[int]:
    """Which channel a module address names, the other way round from `channel_id`.

    Args:
      module: the two-character module, e.g. `P1`.

    Returns:
      The channel, 0-indexed from the back, or None when the address names something else.
    """
    if len(module) != 2 or module[0] != "P" or module[1] not in CHANNEL_MODULE_LETTERS:
      return None
    return CHANNEL_MODULE_LETTERS.index(module[1])

  @property
  def num_channels(self) -> int:
    """How many channels are fitted, as counted at setup."""
    return self._driver.num_channels

  # -- session / discovery ---------------------------------------------------

  def _require_channel(self, channel: int) -> None:
    """Raise unless this device has that channel.

    Args:
      channel: which channel, 0-indexed from the back.

    Raises:
      ValueError: If it is not a whole number, or the device has no such channel.
    """
    if not isinstance(channel, int) or not (0 <= channel <= self.num_channels - 1):
      raise ValueError(f"channel must be in [0, {self.num_channels - 1}], is {channel}")

  async def sense_tip_presence(self) -> List[int]:
    """Sense tip presence on every channel, from their sleeve sensors.

    Answered as the channels answer it, 1 where a tip is and 0 where none is, rather than narrowed
    to True and False: the two carry the same meaning, and a value that is neither would be lost by
    the narrowing rather than read back as it stands.

    Returns:
      One value per channel, 1 where a tip is mounted, 0-indexed from the back.
    """
    resp = await self._driver.send_command(module="C0", command="RT", fmt="rt# (n)")
    return cast(List[int], resp.get("rt"))

  async def _require_tips(self, channels: Iterable[int], instead: str) -> None:
    """Raise unless every named channel carries a tip.

    Args:
      channels: which channels, 0-indexed from the back.
      instead: the method to reach for when they do not, named in the refusal.

    Raises:
      ValueError: If any of them carries no tip, naming which.
    """
    presence = await self.sense_tip_presence()
    bare = [channel for channel in channels if not presence[channel]]
    if bare:
      raise ValueError(
        f"channels {bare} carry no tips, so they have no tool bottom; "
        f"`{instead}` is the one that answers whatever is mounted"
      )

  async def request_firmware_version(self, channel: int) -> Tuple[str, datetime.date]:
    """Request one channel's firmware version and build date.

    Args:
      channel: which channel to ask, 0-indexed from the back.

    Returns:
      The version string and its build date, e.g. `("4.0S j 2022-03-16", date(2022, 3, 16))`.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(module=self.channel_id(channel), command="RF")
    return resp.split("rf")[-1], parse_firmware_version_date(resp)

  async def request_min_pipette_width(self, channel: int) -> float:
    """Request how wide a pipette is.

    This is what bounds how close two channels can sit in Y: they cannot overlap.

    Args:
      channel: which channel to ask, 0-indexed from the back.

    Returns:
      The width in mm.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="VY", fmt="yc### (n)"
    )
    increments = cast(List[int], resp["yc"])[1]
    return self.configuration.y_drive_increments_to_mm(increments)

  async def request_pipette_configuration(self, channel: int) -> PipetteConfiguration:
    """Request what hardware is fitted to a pipette.

    Firmware from 2016 or older does not carry it.

    Args:
      channel: which channel to ask, 0-indexed from the back.

    Returns:
      What the channel reports about itself. The fields it does not report - its firmware version
      and its width - are left None, since they are separate queries.

    Raises:
      ValueError: If the reply carries no hardware fields at all.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(module=self.channel_id(channel), command="VW")
    fields = resp.split("vw")[-1].strip().split()
    if not fields:
      raise ValueError(f"no hardware fields in the reply from channel {channel}: {resp!r}")

    def field_at(index: int) -> Optional[str]:
      # The reply carries between two and four fields depending on firmware. A field that is not
      # there falls back to its baseline value instead of failing: these are descriptive, and no
      # pipetting decision reads them.
      return fields[index] if index < len(fields) else None

    return PipetteConfiguration(
      channel_type="ML_STAR_RPC" if field_at(0) == "1" else "ML_STAR",
      head_type=(
        "ML_STAR_PLE" if field_at(1) == "1" else "ML_STAR_RPC" if field_at(1) == "2" else "ML_STAR"
      ),
      stop_disc_type="core_i" if field_at(2) in ("0", None) else "core_ii",
      pressure_adc="Analog_Devices_AD5263" if field_at(3) == "1" else "Renesas_X9268",
    )

  async def _discover_channel(self, channel: int):
    version, build_date = await self.request_firmware_version(channel)
    # On older firmware the hardware fields simply stay unread, rather than the query failing.
    pipette = (
      await self.request_pipette_configuration(channel)
      if build_date.year >= self.configuration.hardware_query_first_year
      else PipetteConfiguration()
    )
    pipette.firmware_version = version
    pipette.width = await self.request_min_pipette_width(channel)
    self.configuration.channels[channel] = pipette

  async def discover(self):
    """Read what each channel is and what it can do.

    Read-only, and asks every channel at once. Fills in `configuration.channels`.
    """
    self.configuration.resolve_channels(self.num_channels)
    await asyncio.gather(*(self._discover_channel(ch) for ch in range(self.num_channels)))
    self.configuration.check_channels_agree()

  # -- where the channels are ------------------------------------------------

  def _reference_anchor(self, resource: Resource) -> Coordinate:
    """Where on a channel's resource the drives report, from its left front bottom corner.

    The drives report the centre-centre-bottom of the tip mounting shaft, on all three axes, and the
    shaft hangs below the body it is mounted on, so the point the drive names is the shaft's end rather
    than the body's own bottom. A channel carrying a shaft states that point as its `reference_point`,
    so a shaft of another length needs nothing changed here; one that carries none falls back to its
    anchors.

    Args:
      resource: the resource modelling the channel.

    Returns:
      The offset from the resource's corner to the point the drives report.
    """
    if isinstance(resource, NChannelPipette):
      return resource.reference_point
    stated = getattr(resource, "reference_point", None)
    if isinstance(stated, Coordinate):
      return stated
    anchor = resource.get_anchor(
      x=self.configuration.x_reference_anchor,
      y=self.configuration.y_reference_anchor,
      z=self.configuration.z_reference_anchor,
    )
    shaft = next(
      (child for child in resource.children if isinstance(child, TipMountingShaft)), None
    )
    if shaft is None or shaft.location is None:
      return anchor
    return Coordinate(anchor.x, anchor.y, shaft.location.z)

  def get_reference_point_location(self, channel: int) -> Optional[Coordinate]:
    """Where the model has a channel's reference point, in mm on the deck.

    The inverse of `update_location_by_reference_point`: it converts a reported position into a
    location, and this converts a location back into the position that would be reported. X is
    the arm's, so it is carried through unread.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Where the model has it, or None when there is nothing modelling it yet.
    """
    deck = self._driver.deck
    if channel >= len(self.resources) or deck is None:
      return None
    resource = self.resources[channel]
    if resource.location is None or resource.parent is None:
      return None
    return (
      resource.location + resource.parent.get_location_wrt(deck) + self._reference_anchor(resource)
    )

  def update_location_by_reference_point(
    self, channel: int, y: Optional[float] = None, z: Optional[float] = None
  ) -> None:
    """Record where a channel is on the resource that models it.

    Y and Z only. A channel rides the arm, so its resource is a child of the arm's and follows it
    in X with nothing recording that. A resource is located by its left front bottom corner, and
    each axis differs from the reported position by the channel's reference point.

    The channel states that point, because it is not a corner of the box: the drives report the
    stop disc, the shaft a tip mounts on, which hangs below the body. A channel stating nothing
    falls back to its anchors, the same point when it carries no shaft.

    Both drives answer in the deck's frame, while a resource's location is measured from its
    parent, the arm. The arm's position is taken out before either is recorded. Does nothing when
    the driver was given no deck to model into.

    Args:
      channel: which channel, 0-indexed from the back.
      y: where it is now, in mm on the deck. Left as it was when None.
      z: where its stop disc is now, in mm on the deck. Left as it was when None.
    """
    deck = self._driver.deck
    if channel >= len(self.resources) or deck is None:
      return
    resource = self.resources[channel]
    if resource.location is None or resource.parent is None:
      return
    here, on_the_arm = resource.location, resource.parent.get_location_wrt(deck)
    anchor = self._reference_anchor(resource)
    resource.location = Coordinate(
      here.x,
      here.y if y is None else y - on_the_arm.y - anchor.y,
      here.z if z is None else z - on_the_arm.z - anchor.z,
    )

  @staticmethod
  def add_tip_mounting_shaft(channel: Resource) -> None:
    """Hang a tip mounting shaft off the lower end of a channel, and measure the channel from it.

    The shaft hangs its own length below the channel's bottom, not inside it, so it reaches
    lowest and the channel body starts clear of it. This is the arrangement a 96-head has, where
    the shafts define the bottom of the assembly. It is centred on the channel, the axis a tip is
    collected on. A shaft already there is left alone, and repeated setups do not duplicate it.

    The shaft is the stop disc the Z drive reports, and so is also where the channel is measured
    from. That is the reference point this states and `update_location_by_reference_point` reads
    back.

    Args:
      channel: the channel resource to hang it from.
    """
    name = f"{channel.name}_tip_mounting_shaft"
    if any(child.name == name for child in channel.children):
      return
    shaft = TipMountingShaft(name=name, tip_pickup_mode="core")
    channel.assign_child_resource(
      shaft,
      location=Coordinate(
        (channel.get_size_x() - shaft.get_size_x()) / 2,
        (channel.get_size_y() - shaft.get_size_y()) / 2,
        -shaft.get_size_z(),
      ),
    )
    # Stated on a plain `Resource`, which does not declare the field: a channel is not yet the
    # `NChannelPipette` that would, and that carries its own reference point as a `Coordinate`.
    channel.reference_point = Coordinate(  # type: ignore[attr-defined]
      channel.get_size_x() / 2,
      channel.get_size_y() / 2,
      -shaft.get_size_z(),
    )

  # -- channel spacing -----------------------------------------------------------------------------

  def _min_pair_spacing(self, i: int, j: int) -> float:
    """The smallest Y gap two channels may sit at by themselves, in mm, whatever lies between them.

    The wider of the two, rounded up to 0.1 mm, since neither may overlap the other. A channel
    carrying a CoRe gripper tool keeps `CoreGrippers.tool_width_margin` more.

    Args:
      i: one channel, 0-indexed from the back.
      j: the other.

    Returns:
      The gap in mm.

    Raises:
      RuntimeError: If a channel's width has not been read yet.
    """
    widths = [self.configuration.channels[channel].width for channel in (i, j)]
    if any(width is None for width in widths):
      raise RuntimeError(f"channels {i} and {j} have no width read yet; run discovery first")
    margin = 0.0
    grippers = self.arm.core_grippers
    if grippers is not None and grippers._tools_taken_from is not None:
      if {i, j} & {grippers._back_channel, grippers._front_channel}:
        margin = grippers.tool_width_margin
    return math.ceil((max(cast(List[float], widths)) + margin) * 10) / 10

  def _min_spacing_between(self, i: int, j: int) -> float:
    """The smallest allowed Y gap two channels may sit at, in mm.

    Adjacent channels take the wider of the two, rounded up to 0.1 mm, since neither may overlap
    the other. Channels further apart take the sum of the pairs between them.

    Args:
      i: one channel, 0-indexed from the back.
      j: the other.

    Returns:
      The gap in mm.

    Raises:
      RuntimeError: If a channel's width has not been read yet.
    """
    lo, hi = min(i, j), max(i, j)
    if hi - lo > 1:
      return sum(self._min_spacing_between(k, k + 1) for k in range(lo, hi))
    return self._min_pair_spacing(lo, hi)

  @property
  def minimum_y_spacings(self) -> List[float]:
    """The smallest Y gap each channel keeps from the one in front of it, in mm, one per channel.

    One gap per pair, the last channel having nothing in front of it. `plan_batches` reads one
    value per channel instead, and takes the larger of each pair: it is given
    `_min_pair_spacing(i=channel, j=channel)` for each channel.

    Returns:
      One gap per channel, back to front.

    Raises:
      RuntimeError: If a channel's width has not been read yet.
    """
    count = self.num_channels
    return [self._min_spacing_between(i, i + 1) if i + 1 < count else 0.0 for i in range(count)]

  # ----------------------------------------
  # Movement
  # ----------------------------------------

  @property
  def arm(self) -> "XArm":
    """The arm carrying these channels.

    The firmware keeps the two X-drives' feature bits disjoint: channels are on one arm or the
    other, never both. Discovery builds this feature on that arm; this property finds it back
    by identity.

    Returns:
      The arm carrying independent single-channel pipettes.
    """
    return next(a for a in self._driver.arms if a.pipettes is self)

  def _check_reachable(self, axis: Literal["x", "y", "z"], value: float) -> None:
    """Raise if the channels cannot be sent where they are being asked to go.

    The one gate every position passes through. What the channels are allowed to do is decided in
    one place: travel limits now, and whatever else has to hold before they move as it is added.

    X is the arm's travel as the arm reports it. A channel sits at the arm's reference point, with
    no offset to apply. Y is the band the device states its channels reach, which differs by the
    side the arm is on.

    Args:
      axis: which axis - `x` along the rail, `y` across the arm.
      value: where it would be sent, in mm.

    Raises:
      ValueError: If the channels cannot reach it.
      RuntimeError: If the limits were not read, so how far they reach is unknown.
    """
    device = self._driver.configuration
    if device is None:
      raise RuntimeError("no configuration read; have you called `star.setup()`?")
    if axis == "x":
      x_range = self.arm.configuration.x_range
      if x_range is None:
        raise RuntimeError("the arm's X travel is not known; have you called `star.setup()`?")
      low, high = x_range
    elif axis == "z":
      low, high = self.configuration.z_range
    else:
      low = (
        device.left_arm_min_y_position
        if self.arm.side == "left"
        else device.right_arm_min_y_position
      )
      high = device.pip_maximal_y_position
    if not low <= value <= high:
      raise ValueError(f"{axis} must be between {low} and {high} mm, is {value}")

  async def _require_iswap_parked(self) -> None:
    """Raise unless the iSWAP on these channels' arm is parked; nothing to check without one.

    Raises:
      RuntimeError: If it is not parked.
    """
    iswap = self.arm.iswap
    if iswap is not None and not await iswap.request_is_parked():
      raise RuntimeError(
        "the iSWAP is not parked, and the channels move where it stands. "
        "Call `await star.iswap.park()` first."
      )

  # -- where the channels stand: the reads, and the record of where they stopped ------------------

  async def request_y_positions(self) -> List[float]:
    """Request where every channel is along Y, in one command.

    The master answers for all of them at once: one exchange, not one per channel. Each answer is
    recorded on the resource modelling that channel.

    Returns:
      The position of each channel in mm, back to front.
    """
    resp = await self._driver.send_command(module="C0", command="RY", fmt="ry#### (n)")
    positions = [round(increments / 10, 1) for increments in cast(List[int], resp["ry"])]
    for channel, y in enumerate(positions):
      self.update_location_by_reference_point(channel, y=y)
    return positions

  async def request_y_position(self, channel: int) -> float:
    """Request where a specific channel is along Y.

    Args:
      channel: the channel to request the position of.

    Returns:
      The position of the requested channel in mm.
    """
    self._require_channel(channel)
    positions = await self.request_y_positions()
    return positions[channel]

  async def _unchecked_fw_request_lowest_z_positions(self) -> List[float]:
    """Read where every channel is along Z, without recording it.

    The reading alone. `request_tool_bottom_z_positions` is the one that also records it on the resources.

    Returns:
      The position of each channel in mm, by channel, 0-indexed from the back.
    """
    resp = await self._driver.send_command(module="C0", command="RZ", fmt="rz#### (n)")
    return [round(increments / 10, 1) for increments in cast(List[int], resp["rz"])]

  async def request_stop_disc_z_position(self, channel: int) -> float:
    """Read where one channel's stop disc is, regardless of whether a tool (e.g. tip,
    core_gripper, suction_gripper, ...) is mounted.

    Records the answer on the resource modelling that channel.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Where its stop disc is, in mm on the deck.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="RZ", fmt="rz######"
    )
    z = self.configuration.z_drive_increments_to_mm(cast(int, resp["rz"]))
    self.update_location_by_reference_point(channel, z=z)
    return z

  async def request_stop_disc_z_positions(self) -> List[float]:
    """Read where every channel's stop disc is.

    Returns:
      Each channel's stop disc in mm, by channel, 0-indexed from the back.
    """
    return [
      await self.request_stop_disc_z_position(channel) for channel in range(self.num_channels)
    ]

  async def request_tool_bottom_z_positions(self) -> List[float]:
    """Read where the bottom of the tip on every channel is.

    Every channel has to carry one. Records each channel's stop disc on the resource modelling it.

    Returns:
      The bottom of each channel's tip in mm, by channel, 0-indexed from the back.

    Raises:
      ValueError: If any channel carries no tip.
    """
    await self._require_tips(range(self.num_channels), "request_stop_disc_z_positions")
    positions = await self._unchecked_fw_request_lowest_z_positions()
    # What comes back is each tip's bottom, but the model references stop discs, so we
    # read them for correct model update.
    await self.request_stop_disc_z_positions()
    return positions

  async def request_tool_bottom_z_position(self, channel: int) -> float:
    """Read where the bottom of the tip on one channel is.

    A channel with no tip has no tool bottom, so this refuses rather than quietly answering with
    its stop disc, which is what the master would do. `request_stop_disc_z_position` is the read
    that answers whatever is mounted.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Where the bottom of its tip is, in mm on the deck.

    Raises:
      ValueError: If the channel carries no tip.
    """
    self._require_channel(channel)
    await self._require_tips([channel], "request_stop_disc_z_position")
    tip_bottom = (await self._unchecked_fw_request_lowest_z_positions())[channel]
    # As above: the model holds this channel's stop disc, not the bottom of what is on it.
    await self.request_stop_disc_z_position(channel)
    return tip_bottom

  async def request_tip_overhang(self, channel: int) -> float:
    """Measure how far the tip on one channel stands below its stop disc.

    Both readings are of the same channel at the same moment, so the difference is the overhang
    without anything having to move: the channel reports its own stop disc, the master reports the
    bottom of what is mounted. This is what a Z target has to be offset by for the tip end, rather
    than the stop disc, to land where it is wanted.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The overhang in mm, to 0.1 mm.

    Raises:
      RuntimeError: If the channel carries no tip, so there is nothing to measure.
    """
    self._require_channel(channel)
    if not (await self.sense_tip_presence())[channel]:
      raise RuntimeError(f"channel {channel} reports no tip, so there is no overhang to measure")
    stop_disc = await self.request_stop_disc_z_position(channel)
    tip_bottom = (await self._unchecked_fw_request_lowest_z_positions())[channel]
    return round(stop_disc - tip_bottom, 1)

  async def _record_where_they_stopped(
    self, axis: Literal["y", "z"], channels: Optional[Iterable[int]] = None
  ) -> None:
    """Read where channels came to rest along one axis, and record it.

    A move that stopped part way left them somewhere no target describes. Its own failure is
    logged and swallowed: it must not replace the move's exception, which is the one that says
    what went wrong.

    Args:
      axis: which axis the move drove - `y` across the deck, `z` up and down.
      channels: which channels, 0-indexed from the back. All of them when None, read in one
        command rather than one each.
    """
    try:
      if channels is None:
        await (self.request_y_positions() if axis == "y" else self.request_stop_disc_z_positions())
        return
      for channel in channels:
        if axis == "y":
          await self.request_y_position(channel)
        else:
          await self.request_stop_disc_z_position(channel)
    except Exception:
      logger.warning(
        "could not read where the channels stopped along %s; their model is stale", axis
      )

  # -- the raw register access these share --

  def _require_drive_parameter(self, parameter: str) -> int:
    """The wire width of a channel's stored drive parameter.

    Args:
      parameter: `yv`/`zv` for Y/Z speed, `yr` for Y acceleration level, `zr` for Z acceleration.

    Returns:
      Its digits on the wire.

    Raises:
      ValueError: If it is none of these.
    """
    widths = self.configuration.drive_parameters
    if parameter not in widths:
      raise ValueError(f"unknown drive parameter {parameter!r}, expected one of {tuple(widths)}")
    return widths[parameter]

  def _drive_parameter_to_increments(self, parameter: str, value: float) -> int:
    """A stored drive parameter in what the drive counts in, from mm/s, mm/s2 or a level."""
    c = self.configuration
    if parameter == "yv":
      return c.y_drive_mm_to_increments(value)
    if parameter == "yr":
      return int(value)
    if parameter == "zv":
      return c.z_drive_mm_to_increments(value)
    return c.z_drive_acceleration_mm_to_increments(value)

  def _drive_parameter_to_mm(self, parameter: str, increments: int) -> float:
    """A stored drive parameter in mm/s, mm/s2 or a level, from what the drive counts in."""
    c = self.configuration
    if parameter == "yv":
      return c.y_drive_increments_to_mm(increments)
    if parameter == "yr":
      return increments
    if parameter == "zv":
      return c.z_drive_increments_to_mm(increments)
    return c.z_drive_acceleration_increments_to_mm(increments)

  async def _request_drive_parameter(self, channel: int, parameter: str) -> float:
    """Request a channel's stored drive parameter (`Px RA`).

    Args:
      channel: which channel, 0-indexed from the back.
      parameter: `yv`/`zv` for Y/Z speed, `yr` for Y acceleration level, `zr` for Z acceleration.

    Returns:
      The value in mm/s, mm/s2, or a level for `yr`.

    Raises:
      ValueError: If the channel or parameter does not exist.
    """
    self._require_channel(channel)
    width = self._require_drive_parameter(parameter)
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="RA", ra=parameter, fmt=f"{parameter}{'#' * width}"
    )
    return self._drive_parameter_to_mm(parameter, cast(int, resp[parameter]))

  async def _set_drive_parameter(self, channel: int, parameter: str, value: float) -> None:
    """Write a channel's stored drive parameter (`Px AA`).

    Args:
      channel: which channel, 0-indexed from the back.
      parameter: `yv`/`zv` for Y/Z speed, `yr` for Y acceleration level, `zr` for Z acceleration.
      value: in mm/s, mm/s2, or a level for `yr`.

    Raises:
      ValueError: If the channel, parameter or value is out of range.
    """
    self._require_channel(channel)
    width = self._require_drive_parameter(parameter)
    c = self.configuration
    low, high = {
      "yv": c.y_speed_range,
      "yr": c.y_drive_acceleration_level_range,
      "zv": c.z_speed_range,
      "zr": c.z_acceleration_range,
    }[parameter]
    if not low <= value <= high:
      raise ValueError(f"{parameter} must be between {low} and {high}, is {value}")
    increments = self._drive_parameter_to_increments(parameter, value)
    written: Dict[str, Any] = {parameter: f"{increments:0{width}}"}
    await self._driver.send_command(module=self.channel_id(channel), command="AA", **written)

  @asynccontextmanager
  async def _temporary_drive_profile(
    self, values: Dict[str, Optional[float]], channels: Optional[List[int]]
  ) -> AsyncIterator[None]:
    """Set stored drive parameters for the enclosed block, then put back the defaults.

    Args:
      values: value per parameter; None leaves that parameter.
      channels: which channels, 0-indexed from the back. All of them when None.
    """
    channels = list(range(self.num_channels)) if channels is None else list(channels)
    wanted = [(p, v) for p, v in values.items() if v is not None]
    defaults: Dict[str, float] = {
      "yv": self.default_y_speed,
      "yr": self.default_y_acceleration_level,
      "zv": self.default_z_speed,
      "zr": self.default_z_acceleration,
    }
    written: List[Tuple[int, str]] = []
    try:
      for channel in channels:
        for parameter, value in wanted:
          await self._set_drive_parameter(channel, parameter, value)
          written.append((channel, parameter))
      yield
    finally:
      for channel, parameter in written:
        try:
          await self._set_drive_parameter(channel, parameter, defaults[parameter])
        except Exception:
          logger.warning(
            "could not put channel %s's %s back to %s", channel, parameter, defaults[parameter]
          )

  # -- Memory of Speed & Acceleration --------------------------------------------------------------

  # ---- y -----------------------------------------------------------------------------------------

  async def request_y_speed(self, channel: int) -> float:
    """Request the Y speed a channel's drive holds (`Px RA yv`).

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The speed in mm/s.
    """
    return await self._request_drive_parameter(channel, "yv")

  async def request_y_acceleration_level(self, channel: int) -> int:
    """Request the Y acceleration level a channel's drive holds (`Px RA yr`).

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The level, 1 (gentlest) to 4.
    """
    return int(await self._request_drive_parameter(channel, "yr"))

  async def _set_y_speed(self, channel: int, speed: float) -> None:
    """Write the Y speed a channel's drive holds (`Px AA yv`).

    Args:
      channel: which channel, 0-indexed from the back.
      speed: in mm/s.

    Raises:
      ValueError: If the channel or speed is out of range.
    """
    await self._set_drive_parameter(channel, "yv", speed)

  async def _set_y_acceleration_level(self, channel: int, level: int) -> None:
    """Write the Y acceleration level a channel's drive holds (`Px AA yr`).

    Args:
      channel: which channel, 0-indexed from the back.
      level: 1 (gentlest) to 4.

    Raises:
      ValueError: If the channel or level is out of range.
    """
    await self._set_drive_parameter(channel, "yr", level)

  @asynccontextmanager
  async def _temporary_y_drive_profile(
    self,
    speed: Optional[float] = None,
    acceleration_level: Optional[int] = None,
    channels: Optional[List[int]] = None,
  ) -> AsyncIterator[None]:
    """Set the channels' Y speed and acceleration level for the enclosed block, then the defaults.

    Args:
      speed: in mm/s, or None to leave it.
      acceleration_level: 1 (gentlest) to 4, or None to leave it.
      channels: which channels, 0-indexed from the back. All of them when None.
    """
    async with self._temporary_drive_profile({"yv": speed, "yr": acceleration_level}, channels):
      yield

  async def _set_y_drive_profiles(
    self, channels: List[int], speed: float, acceleration_level: int
  ) -> None:
    """Give channels one Y speed and acceleration level, writing only where a drive differs.

    `C0 JY` moves each channel at what its drive holds, and a channel command (`Px YS`, `Px YL`)
    leaves its own values there; neighbours at different speeds can run into each other.

    Args:
      channels: which channels, 0-indexed from the back.
      speed: in mm/s.
      acceleration_level: 1 (gentlest) to 4.
    """
    # A channel module answers one command at a time: every round sends each at most one.
    held_speeds = await asyncio.gather(
      *(self.request_y_speed(channel=channel) for channel in channels)
    )
    held_levels = await asyncio.gather(
      *(self.request_y_acceleration_level(channel=channel) for channel in channels)
    )
    target = self._drive_parameter_to_increments(parameter="yv", value=speed)
    await asyncio.gather(
      *(
        self._set_y_speed(channel=channel, speed=speed)
        for channel, held in zip(channels, held_speeds)
        if self._drive_parameter_to_increments(parameter="yv", value=held) != target
      )
    )
    await asyncio.gather(
      *(
        self._set_y_acceleration_level(channel=channel, level=acceleration_level)
        for channel, held in zip(channels, held_levels)
        if held != acceleration_level
      )
    )

  # ---- z -----------------------------------------------------------------------------------------

  async def request_z_speed(self, channel: int) -> float:
    """Request the Z speed a channel's drive holds (`Px RA zv`).

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The speed in mm/s.
    """
    return await self._request_drive_parameter(channel, "zv")

  async def request_z_acceleration(self, channel: int) -> float:
    """Request the Z acceleration a channel's drive holds (`Px RA zr`).

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The acceleration in mm/s2.
    """
    return await self._request_drive_parameter(channel, "zr")

  async def _set_z_speed(self, channel: int, speed: float) -> None:
    """Write the Z speed a channel's drive holds (`Px AA zv`).

    Args:
      channel: which channel, 0-indexed from the back.
      speed: in mm/s.

    Raises:
      ValueError: If the channel or speed is out of range.
    """
    await self._set_drive_parameter(channel, "zv", speed)

  async def _set_z_acceleration(self, channel: int, acceleration: float) -> None:
    """Write the Z acceleration a channel's drive holds (`Px AA zr`).

    Args:
      channel: which channel, 0-indexed from the back.
      acceleration: in mm/s2.

    Raises:
      ValueError: If the channel or acceleration is out of range.
    """
    await self._set_drive_parameter(channel, "zr", acceleration)

  @asynccontextmanager
  async def _temporary_z_drive_profile(
    self,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
    channels: Optional[List[int]] = None,
  ) -> AsyncIterator[None]:
    """Set the channels' Z speed and acceleration for the enclosed block, then the defaults.

    Args:
      speed: in mm/s, or None to leave it.
      acceleration: in mm/s2, or None to leave it.
      channels: which channels, 0-indexed from the back. All of them when None.
    """
    async with self._temporary_drive_profile({"zv": speed, "zr": acceleration}, channels):
      yield

  async def _set_default_drive_parameters(self) -> None:
    """Give every channel the driver's Y and Z defaults (`Px AA`), whatever a session left.

    The drives keep what was last sent until a power cycle, by this or any other program, so
    what they hold is never taken as a default; Y is written only where it differs.
    """
    await self._set_y_drive_profiles(
      channels=list(range(self.num_channels)),
      speed=self.default_y_speed,
      acceleration_level=self.default_y_acceleration_level,
    )
    for channel in range(self.num_channels):
      await self._set_z_speed(channel, self.default_z_speed)
      await self._set_z_acceleration(channel, self.default_z_acceleration)

  # -- y position --------------------------------------------------------------------------------

  async def _plan_y_positions(
    self, ys: Dict[int, float], make_space: bool = False
  ) -> Dict[int, float]:
    """Where every channel goes for a Y move, checked; nothing moves.

    Args:
      ys: where to put each named channel, in mm, keyed by channel, 0-indexed from the back.
      make_space: whether the channels not named may be moved. See `move_to_y_positions`.

    Returns:
      Every channel's target in mm, keyed by channel.

    Raises:
      ValueError: If a target is out of reach or two channels would stand too close.
      RuntimeError: If no configuration has been read, or the frontmost channel reads out of range.
    """
    if self._driver.configuration is None:
      raise RuntimeError("no configuration read; have you called `star.setup()`?")
    min_y = self._driver.configuration.left_arm_min_y_position

    # The frontmost channel parks a fraction ahead of the documented minimum. Tolerate 0.2 mm of
    # that and snap it up; refuse beyond, rather than guessing what the reading means.
    positions = await self.request_y_positions()
    if positions[-1] < min_y - 0.2:
      raise RuntimeError(
        f"the frontmost channel reports {positions[-1]}mm, more than 0.2mm in front of the "
        f"{min_y}mm the channels reach. Reported: {positions}"
      )
    positions[-1] = max(positions[-1], min_y)

    # Floating point error sometimes puts a reported pair a fraction below its minimum spacing,
    # which the check further down would then refuse. Walk front to back and conform each pair
    # against what it reported, as legacy does.
    for channel in range(len(positions) - 2, -1, -1):
      spacing = self._min_spacing_between(channel, channel + 1)
      if positions[channel] - positions[channel + 1] < spacing:
        positions[channel] = positions[channel + 1] + spacing

    # check that the locations of channels after the move will respect pairwise minimum
    # spacing and be in descending order
    channel_locations = dict(enumerate(positions))

    for channel, y in ys.items():
      channel_locations[channel] = y

    if make_space:
      # For the channels to the back of `back_channel`, make sure the space between them
      # meets the per-pair minimum. We start with the channel closest to `back_channel`, and
      # make sure the channel behind it is spaced correctly, updating if needed.
      use_channels = list(ys.keys())
      back_channel = min(use_channels)
      for channel in range(back_channel, 0, -1):
        pair_spacing = self._min_spacing_between(channel - 1, channel)
        if (channel_locations[channel - 1] - channel_locations[channel]) < pair_spacing:
          channel_locations[channel - 1] = channel_locations[channel] + pair_spacing

      # Position intermediate channels between back_channel and front_channel.
      front_channel = max(use_channels)
      for intermediate_ch in range(back_channel + 1, front_channel):
        if intermediate_ch not in ys:
          pair_spacing = self._min_spacing_between(intermediate_ch - 1, intermediate_ch)
          channel_locations[intermediate_ch] = channel_locations[intermediate_ch - 1] - pair_spacing

      # Similarly for the channels to the front of `front_channel`, make sure they are all
      # spaced by the per-pair minimum. This time, we iterate from back (closest to
      # `front_channel`) to the frontmost channel.
      for channel in range(front_channel, self.num_channels - 1):
        pair_spacing = self._min_spacing_between(channel, channel + 1)
        if (channel_locations[channel] - channel_locations[channel + 1]) < pair_spacing:
          channel_locations[channel + 1] = channel_locations[channel] - pair_spacing

    # Quick checks before movement. The channels stay in order, so the two ends bound the rest.
    for channel in (0, self.num_channels - 1):
      self._check_reachable("y", channel_locations[channel])

    for i in range(len(channel_locations) - 1):
      required = self._min_spacing_between(i, i + 1)
      actual = channel_locations[i] - channel_locations[i + 1]
      if round(actual * 1000) < round(required * 1000):  # compare in um to avoid float issues
        raise ValueError(
          f"Channels {i} and {i + 1} must be at least {required}mm apart, "
          f"but are {actual:.2f}mm apart."
        )
    return channel_locations

  async def _move_to_planned_y_positions(
    self,
    channel_locations: Dict[int, float],
    speed: Optional[float] = None,
    acceleration_level: Optional[int] = None,
  ):
    """Send every channel to its planned Y (`C0 JY`) and record where they are.

    The channels are first given one Y profile: the move runs each at what its drive holds. A
    move given its own speed or level puts the defaults back afterwards, so nothing outlasts it.

    Args:
      channel_locations: every channel's target in mm, from `_plan_y_positions`.
      speed: in mm/s, for this move only; the default Y speed when None.
      acceleration_level: 1 (gentlest) to 4, for this move only; the default level when None.
    """
    channels = list(channel_locations)
    speed = self.default_y_speed if speed is None else speed
    if acceleration_level is None:
      acceleration_level = self.default_y_acceleration_level
    await self._set_y_drive_profiles(
      channels=channels, speed=speed, acceleration_level=acceleration_level
    )
    yp = " ".join([f"{round(y * 10):04}" for y in channel_locations.values()])
    try:
      resp = await self._driver.send_command(
        module="C0", command="JY", subsystem=_FirmwareLock.CHANNELS, yp=yp
      )
    except Exception:
      # Only on the way out: a move that arrives is recorded from its target below, so a `finally`
      # here would ask the device where the channels are on every successful move.
      await self._record_where_they_stopped("y")
      raise
    finally:
      # A speed given for this move only leaves the defaults in the drives, as every other move;
      # one round per value, so no channel module is sent two commands at once.
      rounds = []
      default_speed = self._drive_parameter_to_increments(
        parameter="yv", value=self.default_y_speed
      )
      if self._drive_parameter_to_increments(parameter="yv", value=speed) != default_speed:
        rounds.append(
          [self._set_y_speed(channel=channel, speed=self.default_y_speed) for channel in channels]
        )
      if acceleration_level != self.default_y_acceleration_level:
        rounds.append(
          [
            self._set_y_acceleration_level(channel=channel, level=self.default_y_acceleration_level)
            for channel in channels
          ]
        )
      for writes in rounds:
        for failed in await asyncio.gather(*writes, return_exceptions=True):
          if isinstance(failed, Exception):
            logger.warning("could not put a channel's Y profile back to the default: %s", failed)

    for channel, y in channel_locations.items():
      self.update_location_by_reference_point(channel, y=y)
    return resp

  async def move_to_y_positions(
    self,
    ys: Dict[int, float],
    make_space: bool = False,
    *,
    speed: Optional[float] = None,
    acceleration_level: Optional[int] = None,
  ):
    """Move channels along Y.

    The channels not named stay where they are.

    TODO: park the iSWAP first when one is installed. Legacy does, skipping the move when its
    flag says it is already parked; v1 tracks no such state and has no query for it.

    Args:
      ys: where to put each named channel, in mm, keyed by channel, 0-indexed from the back.
      make_space: whether the channels not named may be moved, so that every pair meets its
        minimum Y spacing and the channels stay in order back to front. Off by default: nothing
        moves that the caller did not ask to move, and a request that will not fit raises instead.
        It can raise either way, since the requested positions may leave no room.
      speed: every channel's Y speed for this move only, in mm/s; the default Y speed when None.
      acceleration_level: every channel's level for this move only, 1 (gentlest) to 4; the default
        level when None.
    """
    return await self._move_to_planned_y_positions(
      await self._plan_y_positions(ys, make_space),
      speed=speed,
      acceleration_level=acceleration_level,
    )

  async def move_to_y_position(
    self,
    channel: int,
    y: float,
    make_space: bool = False,
    *,
    speed: Optional[float] = None,
    acceleration_level: Optional[int] = None,
  ):
    """Move one channel along Y.

    The other channels stay where they are, unless `make_space` says they may move to let this
    one through.

    Args:
      channel: which channel to move, 0-indexed from the back.
      y: where to put it, in mm.
      make_space: whether the other channels may be moved to make room. Off by default. See
        `move_to_y_positions`.
      speed: every channel's Y speed for this move only, in mm/s; the default Y speed when None.
      acceleration_level: every channel's level for this move only, 1 (gentlest) to 4; the default
        level when None.

    Raises:
      ValueError: If the channel cannot reach it, or the others cannot make room.
    """
    self._require_channel(channel)
    return await self.move_to_y_positions(
      {channel: y}, make_space=make_space, speed=speed, acceleration_level=acceleration_level
    )

  async def make_max_space_for_channel(self, channel: int):
    """Spread the channels to leave one of them as much free Y as the arm allows.

    What a caller reaches for before working a channel by hand, and the device decides where the
    others go.

    TODO: park the iSWAP first when one is installed. Legacy does, skipping the move when its
    flag says it is already parked; v1 tracks no such state and has no query for it.

    Args:
      channel: which channel to free, 0-indexed from the back.

    Raises:
      ValueError: If the channel is not one this device has.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    try:
      resp = await self._driver.send_command(
        module="C0",
        command="JP",
        subsystem=_FirmwareLock.CHANNELS,
        pn=f"{channel + 1:02}",  # the firmware counts channels from 1
      )
    finally:
      # The device decides where the channels go, so unlike a commanded move there is nothing to
      # write the model from: where they ended up has to be read - and a move that stopped part
      # way has to be read for the same reason.
      await self._record_where_they_stopped("y")
    return resp

  # -- z position --------------------------------------------------------------------------------

  async def _unchecked_fw_move_lowest_point_to_z_positions(self, zs: Dict[int, float]):
    """Move each channel's lowest point along Z, without checking or recording it.

    The command alone, as `_unchecked_fw_request_lowest_z_positions` is the read alone. What it
    positions is what the master takes Z to be: the bottom of the tip on a channel that carries
    one, the stop disc on a channel that does not. Which of the two depends on what is mounted, so
    this stays private and the moves that name their reference are what callers reach for.

    The command carries a position for every channel, so the ones not named are read first and sent
    back unchanged.

    Args:
      zs: where to put each named channel, in mm, keyed by channel, 0-indexed from the back.

    Returns:
      What the command answered.
    """
    positions = await self._unchecked_fw_request_lowest_z_positions()
    for channel, z in zs.items():
      positions[channel] = z
    return await self._driver.send_command(
      module="C0",
      command="JZ",
      subsystem=_FirmwareLock.CHANNELS,
      zp=[f"{round(z * 10):04}" for z in positions],
    )

  async def move_stop_disc_to_z_position(
    self,
    channel: int,
    z: float,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
    current_limit: Optional[int] = None,
  ):
    """Move one channel's stop disc along Z. The other channels stay where they are.

    Addressed to the channel rather than the master, so what it positions is the stop disc whether
    or not a tip is mounted. `move_tool_bottom_to_z_position` is the one that places a tip end.

    Args:
      channel: which channel to move, 0-indexed from the back.
      z: where to put its stop disc, in mm on the deck.
      speed: how fast, in mm/s. Defaults to `default_z_speed`.
      acceleration: how hard, in mm/s2. Defaults to `default_z_acceleration`.
      current_limit: the motor current limit. Defaults to `default_z_current_limit`.

    Raises:
      ValueError: If an argument is outside what the drive accepts.
    """
    self._require_channel(channel)
    c = self.configuration
    speed = self.default_z_speed if speed is None else speed
    acceleration = self.default_z_acceleration if acceleration is None else acceleration
    current_limit = self.default_z_current_limit if current_limit is None else current_limit

    self._check_reachable("z", z)
    for checked, (low, high), name in (
      (speed, c.z_speed_range, "speed"),
      (acceleration, c.z_acceleration_range, "acceleration"),
      (current_limit, c.z_drive_current_limit_range, "current_limit"),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")

    try:
      return await self._driver.send_command(
        module=self.channel_id(channel),
        command="ZA",
        za=f"{c.z_drive_mm_to_increments(z):05}",
        zv=f"{c.z_drive_mm_to_increments(speed):05}",
        zr=f"{c.z_drive_acceleration_mm_to_increments(acceleration):03}",
        zw=f"{current_limit:01}",
      )
    finally:
      # Whether the move succeeded or not: one that failed part way left the channel somewhere
      # neither position describes, and this read is also how a successful move is recorded.
      await self._record_where_they_stopped("z", [channel])

  async def move_stop_disc_to_z_positions(
    self,
    zs: Dict[int, float],
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
    current_limit: Optional[int] = None,
  ):
    """Move each named channel's stop disc along Z, all together (`Px ZA` per channel).

    Every target is checked before any is sent. A channel that fails does not stop the others; the
    first failure is raised once every channel has been recorded. The channels not named stay.

    Args:
      zs: where to put each named channel's stop disc, in mm, keyed by channel, 0-indexed from the
        back.
      speed: how fast, in mm/s. Defaults to `default_z_speed`.
      acceleration: how hard, in mm/s2. Defaults to `default_z_acceleration`.
      current_limit: the motor current limit. Defaults to `default_z_current_limit`.

    Raises:
      ValueError: If a named channel is not one this device has, or an argument is outside what the
        drive accepts.
    """
    for channel, z in zs.items():
      self._require_channel(channel)
      self._check_reachable("z", z)
    results = await asyncio.gather(
      *(
        self.move_stop_disc_to_z_position(
          channel, z, speed=speed, acceleration=acceleration, current_limit=current_limit
        )
        for channel, z in zs.items()
      ),
      return_exceptions=True,
    )
    failed = [result for result in results if isinstance(result, BaseException)]
    if failed:
      raise failed[0]

  async def move_tool_bottom_to_z_positions(self, zs: Dict[int, float]):
    """Move the bottom of the tip on each named channel along Z, in one command.

    The master positions the bottom of what a channel carries, so this is that move with its
    reference made true: every named channel has to carry a tip, or the master would be placing a
    stop disc instead and calling it the same thing. The channels not named stay where they are.

    Args:
      zs: where to put each named channel's tip bottom, in mm, keyed by channel, 0-indexed from
        the back.

    Returns:
      What the command answered.

    Raises:
      ValueError: If a named channel is not one this device has, carries no tip, or is being sent
        outside the window the channels reach.
    """
    for channel in zs:
      self._require_channel(channel)
    await self._require_tips(zs, "move_stop_disc_to_z_positions")
    for z in zs.values():
      self._check_reachable("z", z)

    try:
      resp = await self._unchecked_fw_move_lowest_point_to_z_positions(zs)
    finally:
      # Whether the move arrived or stopped part way, where the channels are has to be read: this
      # is both how a successful move is recorded and how a failed one is.
      await self._record_where_they_stopped("z")
    return resp

  async def move_tool_bottom_to_z_position(
    self,
    channel: int,
    z: float,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
    current_limit: Optional[int] = None,
  ):
    """Move the bottom of the tip on one channel along Z.

    The channel has to carry one. Needs the Z window, so run `star.setup()` first.

    Args:
      channel: which channel to move, 0-indexed from the back.
      z: where to put the bottom of its tip, in mm on the deck.
      speed: how fast, in mm/s. Defaults to `default_z_speed`.
      acceleration: how hard, in mm/s2. Defaults to `default_z_acceleration`.
      current_limit: the motor current limit. Defaults to `default_z_current_limit`.

    Raises:
      ValueError: If the channel carries no tip, or it cannot put the tip bottom at `z`.
    """
    self._require_channel(channel)
    c = self.configuration
    await self._require_tips([channel], "move_stop_disc_to_z_position")
    overhang = await self.request_tip_overhang(channel)

    # The drive works in stop-disc terms over `z_range`, so what the tip bottom reaches is that
    # window shifted down by the overhang, and no lower than a stop disc itself may go.
    low = round(max(c.z_range[0] - overhang, c.z_range[0]), 2)
    high = round(c.z_range[1] - overhang, 2)
    if not low <= z <= high:
      raise ValueError(
        f"the tool bottom reaches {low} to {high} mm with a {overhang} mm overhang, not {z}"
      )

    return await self.move_stop_disc_to_z_position(
      channel,
      z + overhang,
      speed=speed,
      acceleration=acceleration,
      current_limit=current_limit,
    )

  async def probe_z_max(self) -> List[float]:
    """Raises single-channel pipettes to Z safety and reads their stop discs z-positions.

    Informs the max of `configuration.z_range` during setup.

    Returns:
      The z-positions of each channel's stop disc, in mm, by channel.
    """
    await self._driver.send_command(module="C0", command="ZA", subsystem=_FirmwareLock.CHANNELS)

    positions = await self.request_stop_disc_z_positions()
    # Only the bare channels are compared: with a tip or tool on, the drive rises to its very top.
    presence = await self.sense_tip_presence()
    bare = [z for channel, z in enumerate(positions) if not presence[channel]]
    if bare and max(bare) - min(bare) > self.configuration.z_drive_increments_to_mm(1):
      logger.warning("the channels came to rest at different heights: %s", positions)

    return positions

  async def move_to_safe_z(
    self, speed: Optional[float] = None, acceleration: Optional[float] = None
  ) -> None:
    """Raise every channel to Z safety together (`C0 ZA`), whatever is mounted.

    Args:
      speed: in mm/s, held by the drives for the move. The stored speed when None.
      acceleration: in mm/s2, held by the drives for the move. The stored one when None.
    """
    async with self._temporary_z_drive_profile(speed=speed, acceleration=acceleration):
      await self.probe_z_max()

  async def _traverse_raise_targets(self, height: float) -> Dict[int, float]:
    """The stop disc target of every channel whose lowest point is below `height`, checked.

    A channel's lowest point is its tip bottom when it carries one, else its stop disc.

    Args:
      height: the height every lowest point has to reach, in mm.

    Returns:
      Each low channel's stop disc target in mm, keyed by channel; empty if none is low.

    Raises:
      ValueError: If a channel cannot raise its lowest point that high.
    """
    lowest = await self._unchecked_fw_request_lowest_z_positions()
    targets = {}
    for channel, z in enumerate(lowest):
      if z < height:
        stop_disc = await self.request_stop_disc_z_position(channel)
        target = round(stop_disc + height - z, 2)
        # The lowest point reads to 0.1 mm, the stop disc finer: raised to the top, the sum can pass
        # it by that much.
        top = self.configuration.z_range[1]
        targets[channel] = top if top < target <= top + 0.1 else target
        self._check_reachable("z", targets[channel])
    return targets

  async def _raise_head_on_the_arm(self, height: float) -> None:
    """Raise the 96- or 384-head on these channels' arm to its safe Z if it is below `height`.

    The head rides the arm, so an X move drags it along. Its lowest point is its tip bottom when it
    carries tips, else its stop disc. A head already at its top stays there.

    Args:
      height: the height the head's lowest point has to be at, in mm.
    """
    # TODO: include the iSWAP once its safety design is decided.
    head = self.arm.head96 or self.arm.head384
    if head is None:
      return
    stop_disc = height
    if await head.request_tip_presence():
      stop_disc += await head.request_tip_overhang()
    z = await head.request_z_position()
    if z < stop_disc and z < head.configuration.z_range[1]:
      await head.move_to_safe_z()

  # -- dispensing drive position -------------------------------------------------------------------

  async def dispensing_drive_request_uL_position(self, channel: int) -> float:
    """Read where one channel's dispensing drive stands, in uL, and record it. `Px RD`.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The piston's position in uL, 0.0 at rest; air and liquid alike. Kept on `piston_positions`.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="RD", fmt="rd#####"
    )
    uL = self.configuration.dispensing_drive_increments_to_uL(cast(int, resp["rd"]))
    # The channels not read yet stand at rest, where initialization leaves every piston.
    self.piston_positions += [0.0] * (self.num_channels - len(self.piston_positions))
    self.piston_positions[channel] = uL
    return uL

  async def dispensing_drives_request_uL_positions(
    self, use_channels: Optional[List[int]] = None
  ) -> List[Optional[float]]:
    """Read where the dispensing drives stand, in uL, the channels together, and record them.

    Args:
      use_channels: which channels, 0-indexed from the back. Every channel when None.

    Returns:
      One entry per channel of the device: the piston's position in uL, 0.0 at rest, air and
      liquid alike, for a channel asked; None for one not asked, whose record is left alone.
    """
    asked = list(range(self.num_channels)) if use_channels is None else use_channels
    read = await asyncio.gather(*(self.dispensing_drive_request_uL_position(ch) for ch in asked))
    positions: List[Optional[float]] = [None] * self.num_channels
    for channel, uL in zip(asked, read):
      positions[channel] = uL
    return positions

  # -- blow-out air --------------------------------------------------------------------------------

  async def _unchecked_fw_aspirate_blow_out_air(
    self,
    channel: int,
    air_volume: int,
    clearance_steps: int,
    speed: int,
    acceleration: int,
    current_limit: int,
  ) -> None:
    """Send the blow-out air draw as it is given, in dispensing drive increments. `Px DC`.

    Args:
      channel: 0-indexed from the back.
      air_volume: in dispensing drive increments (`dh`).
      clearance_steps: the mechanical clearance reversed after the draw, in increments (`de`).
      speed: in increments/s (`dv`).
      acceleration: in thousands of increments/s2 (`dr`).
      current_limit: 0 to 7 (`dw`).
    """
    await self._driver.send_command(
      module=self.channel_id(channel),
      command="DC",
      dh=f"{air_volume:04}",
      de=f"{clearance_steps:03}",
      dv=f"{speed:05}",
      dr=f"{acceleration:03}",
      dw=f"{current_limit}",
    )

  async def _aspirate_blow_out_air(
    self,
    channel: int,
    volume: float,
    *,
    clearance_steps: int = 100,
    speed: float = 14.5,
    acceleration: float = 0.2,
    current_limit: int = 5,
  ) -> float:
    """Draw blow-out air into one channel's tip where it stands, and move the piston model by it.

    The firmware's own aspiration draws its blow-out air first, before the descent; a command
    started with the tip on the liquid would draw liquid instead, so this draws it beforehand.

    Args:
      channel: 0-indexed from the back.
      volume: in uL.
      clearance_steps: the mechanical clearance reversed after the draw, in increments.
      speed: in mm/s.
      acceleration: in mm/s2, as `_plld_search` carries it.
      current_limit: 0 to 7.

    Returns:
      The volume drawn as the drive counts it, in uL.

    Raises:
      ValueError: A field out of the drive's range.
    """
    self._require_channel(channel)
    c = self.configuration
    increments = c.dispensing_drive_uL_to_increments(volume)
    dv = c.dispensing_drive_mm_to_increments(speed)
    dr = c.dispensing_drive_mm_to_increments(acceleration)
    for checked, (low, high), name in (
      (increments, c.blow_out_air_draw_range_increments, "volume, in dispensing drive increments,"),
      (clearance_steps, c.mechanical_clearance_steps_range, "clearance_steps"),
      (dv, c.dispensing_drive_speed_range_increments, "speed, in increments/s,"),
      (dr, c.dispensing_drive_acceleration_range_increments, "acceleration, in increments,"),
      (current_limit, c.dispensing_drive_current_limit_range, "current_limit"),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")
    await self._unchecked_fw_aspirate_blow_out_air(
      channel, increments, clearance_steps, dv, dr, current_limit
    )
    drawn = c.dispensing_drive_increments_to_uL(increments)
    self.piston_positions += [0.0] * (self.num_channels - len(self.piston_positions))
    self.piston_positions[channel] = round(self.piston_positions[channel] + drawn, 1)
    return drawn

  # -- x position --------------------------------------------------------------------------------

  async def request_x_position(self) -> float:
    """Request where along X the channels are, in deck mm.

    The channels have no X drive. They ride the arm and sit at its reference point, and this asks
    the arm. Nothing is recorded: each channel's resource is a child of the arm's and follows it
    in X.

    Returns:
      The position in mm.
    """
    return await self.arm.request_position()

  async def move_to_x_position(
    self,
    x: float,
    acceleration_level: Optional[int] = None,
    current_limit: Optional[int] = None,
    settle_reads: int = 20,
    minimum_traverse_height_start: Optional[float] = None,
    perform_safety_checks: bool = True,
  ):
    """Move the channels along X: everything low on the arm raised first, then the arm.

    Everything is checked before anything moves. If the 96- or 384-head on this arm is below
    `minimum_traverse_height_start` it goes to its safe Z, and every channel below it is raised to
    it, all at once; then the arm travels, with everything it carries.

    Args:
      x: where to go, in mm.
      acceleration_level: how hard to accelerate. Defaults to the X-arm that holds the pipettes.
      current_limit: the motor current limit. Defaults to the X-arm that holds the pipettes.
      settle_reads: how many reads to take before calling the arm stopped.
      minimum_traverse_height_start: the height every channel's and the head's lowest point has to
        be at first, in mm. `default_minimum_traverse_height` when None; 0 raises nothing.
      perform_safety_checks: whether to run the reads and raises above. False sends the X move
        alone.

    Raises:
      ValueError: If the channels cannot reach `x`, or a channel cannot be raised that high.
    """
    height = (
      self.default_minimum_traverse_height
      if minimum_traverse_height_start is None
      else minimum_traverse_height_start
    )
    self._check_reachable("x", x)
    if perform_safety_checks and height > 0:
      raises = await self._traverse_raise_targets(height)
      await self._raise_head_on_the_arm(height)
      if raises:
        await self.move_stop_disc_to_z_positions(raises)
    return await self.arm.move_to_x_position(
      x,
      acceleration_level=acceleration_level,
      current_limit=current_limit,
      settle_reads=settle_reads,
    )

  # -- x and y together ----------------------------------------------------------------------------

  async def move_to_xy_positions(
    self,
    x: float,
    ys: Dict[int, float],
    *,
    make_space: bool = False,
    minimum_traverse_height_start: Optional[float] = None,
    x_acceleration_level: Optional[int] = None,
    y_speed: Optional[float] = None,
    y_acceleration_level: Optional[int] = None,
    perform_safety_checks: bool = True,
  ) -> None:
    """Move the channels across the deck: the low ones up first, then X and Y together.

    Everything is checked before anything moves. Every channel whose lowest point is below
    `minimum_traverse_height_start` is raised to it, all at once; then the arm (`X0 XP`) and the
    channels (`C0 JY`) travel at the same time.

    Args:
      x: where to send the arm, in mm. The channels share it.
      ys: where to put each named channel, in mm, keyed by channel, 0-indexed from the back.
      make_space: whether the channels not named may be moved in Y. See `move_to_y_positions`.
      minimum_traverse_height_start: the height every channel's and the head's lowest point has to
        be at first, in mm. `default_minimum_traverse_height` when None; 0 raises nothing.
      x_acceleration_level: the arm's level for this move. See `move_to_x_position`.
      y_speed: every channel's Y speed for this move only, in mm/s. See `move_to_y_positions`.
      y_acceleration_level: every channel's Y level for this move only. See `move_to_y_positions`.
      perform_safety_checks: whether to run the reads and raises first. See
        `move_to_x_position`.

    Raises:
      ValueError: If X, a Y or a raise is out of reach, or two channels would stand too close.
    """
    height = (
      self.default_minimum_traverse_height
      if minimum_traverse_height_start is None
      else minimum_traverse_height_start
    )
    self._check_reachable("x", x)
    c = self.configuration
    for name, value, (low, high) in (
      (
        "x_acceleration_level",
        x_acceleration_level,
        self.arm.configuration.acceleration_level_range,
      ),
      ("y_speed", y_speed, c.y_speed_range),
      ("y_acceleration_level", y_acceleration_level, c.y_drive_acceleration_level_range),
    ):
      if value is not None and not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {value}")
    planned_ys = await self._plan_y_positions(ys, make_space)
    raises = (
      await self._traverse_raise_targets(height) if perform_safety_checks and height > 0 else {}
    )

    if perform_safety_checks and height > 0:
      await self._raise_head_on_the_arm(height)
    if raises:
      await self.move_stop_disc_to_z_positions(raises)
    results = await asyncio.gather(
      # the arm is already safe
      self.move_to_x_position(
        x=x, acceleration_level=x_acceleration_level, perform_safety_checks=False
      ),
      self._move_to_planned_y_positions(
        channel_locations=planned_ys, speed=y_speed, acceleration_level=y_acceleration_level
      ),
      return_exceptions=True,
    )
    failed = [result for result in results if isinstance(result, BaseException)]
    if failed:
      raise failed[0]

  # -- spreading -----------------------------------------------------------------------------------

  async def spread_channels(self):
    """Spread the channels evenly across the Y band. This moves them.

    One command with nothing to say where they go: the device spreads them itself, over the same
    band the initialization procedure uses, so a caller that wants particular positions reaches
    for `move_to_y_positions` instead.

    Collision risk: every channel travels in Y, so anything between them moves with them.

    Returns:
      What the device answered.
    """
    try:
      return await self._driver.send_command(
        module="C0", command="JE", subsystem=_FirmwareLock.CHANNELS
      )
    finally:
      # The device decides where they land, so unlike a commanded move there is nothing to write
      # the model from: where they ended up has to be read, and a spread that stopped part way
      # has to be read for the same reason.
      await self._record_where_they_stopped("y")

  # -- what the model has on each channel --------------------------------------------------------

  def shaft(self, channel: int) -> Optional[TipMountingShaft]:
    """The mounting shaft modelling a channel, or None while nothing models it.

    Args:
      channel: which channel, 0-indexed from the back.
    """
    if channel >= len(self.resources):
      return None
    return next(
      (child for child in self.resources[channel].children if isinstance(child, TipMountingShaft)),
      None,
    )

  def get_mounted_tip(self, channel: int) -> Optional[Tip]:
    """The tip the model has on a channel, or None if it carries none.

    What the model says, not what the device senses: `sense_tip_presence` asks the channels.

    Args:
      channel: which channel, 0-indexed from the back.
    """
    shaft = self.shaft(channel)
    tip = shaft.tip if shaft is not None else None
    return tip if isinstance(tip, Tip) else None

  def _release_modelled_tip(self, channel: int) -> Optional[Tip]:
    """Take a channel's tip off its shaft in the model, leaving it assigned to nothing.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The tip, or None if the model had none on that channel.
    """
    shaft = self.shaft(channel)
    if shaft is None or not shaft.has_tip():
      return None
    return cast(Tip, shaft.release_tip())

  # -- emptying tips -------------------------------------------------------------------------------

  async def _unchecked_fw_dispensing_drive_move(
    self,
    channel: int,
    distance: int,
    speed: int,
    acceleration: int,
    current_limit: int,
  ) -> None:
    """Send the piston move as it is given, in dispensing drive increments. `Px DS`.

    Args:
      channel: 0-indexed from the back.
      distance: signed, in increments; positive draws, negative pushes (`ds`, `dt`).
      speed: in increments/s (`dv`).
      acceleration: in thousands of increments/s2 (`dr`).
      current_limit: 0 to 7 (`dw`).
    """
    await self._driver.send_command(
      module=self.channel_id(channel),
      command="DS",
      ds=f"{abs(distance):05}",
      dt="0" if distance >= 0 else "1",
      dv=f"{speed:05}",
      dr=f"{acceleration:03}",
      dw=f"{current_limit}",
    )

  async def dispensing_drive_move_to_uL_position(
    self,
    channel: int,
    position: float,
    *,
    flow_rate: float = 200.0,
    acceleration: float = 3000.0,
    current_limit: int = 5,
  ) -> None:
    """Move one channel's piston to a position where the tip stands, and read it back. `Px DS`.

    Reads the piston first: the command moves by a distance. A push sends the tip's held
    transport air out first. The tip's tracker is left alone.

    Args:
      channel: 0-indexed from the back.
      position: in uL, 0.0 at rest; -45.0 is the bottom limit.
      flow_rate: in uL/s.
      acceleration: in uL/s2.
      current_limit: 0 to 7.

    Raises:
      ValueError: A field out of the drive's range, before anything is sent.
    """
    self._require_channel(channel)
    c = self.configuration
    target = c.dispensing_drive_uL_to_increments(position)
    dv = c.dispensing_drive_uL_to_increments(flow_rate)
    dr = round(c.dispensing_drive_uL_to_increments(acceleration) / 1000)
    for checked, (low, high), name in (
      (target, c.dispensing_drive_position_range_increments, "position, in increments,"),
      (dv, c.dispensing_drive_speed_range_increments, "flow_rate, in increments/s,"),
      (dr, c.dispensing_drive_move_acceleration_range_increments, "acceleration, in increments,"),
      (current_limit, c.dispensing_drive_current_limit_range, "current_limit"),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")
    standing = await self.dispensing_drive_request_uL_position(channel)
    moved = round(position - standing, 1)
    distance = c.dispensing_drive_uL_to_increments(abs(moved))
    await self._unchecked_fw_dispensing_drive_move(
      channel, distance if moved >= 0 else -distance, dv, dr, current_limit
    )
    if moved < 0:
      left = round(self._held_transport_air.pop(channel, 0.0) + moved, 1)
      if left > 0:
        self._held_transport_air[channel] = left
    await self.dispensing_drive_request_uL_position(channel)

  async def empty_tip(
    self,
    channel: int,
    position: Optional[float] = None,
    *,
    flow_rate: float = 200.0,
    acceleration: float = 3000.0,
    current_limit: int = 5,
    reset_dispensing_drive_after: bool = True,
  ) -> None:
    """Push everything out of one channel's tip where it stands, the piston at or below rest.

    The tip's tracker goes to 0; the liquid goes nowhere tracked. Returning to 0 draws the piston
    back up, so the tip should be out of the liquid.

    Args:
      channel: 0-indexed from the back.
      position: where to take the piston, in uL, at most 0.0. The bottom limit, -45.0, when None.
      flow_rate: in uL/s.
      acceleration: in uL/s2.
      current_limit: 0 to 7.
      reset_dispensing_drive_after: whether the piston returns to 0 afterwards.

    Raises:
      ValueError: A position above rest, or a field out of the drive's range, before anything is
        sent.
    """
    if position is None:
      bottom = self.configuration.dispensing_drive_position_range_increments[0]
      position = self.configuration.dispensing_drive_increments_to_uL(bottom)
    if position > 0:
      raise ValueError(
        f"position must be at most 0.0 uL to empty a tip, is {position}; "
        "`dispensing_drive_move_to_uL_position` moves the piston anywhere"
      )
    targets = [position, 0.0] if reset_dispensing_drive_after else [position]
    for target in targets:
      await self.dispensing_drive_move_to_uL_position(
        channel,
        target,
        flow_rate=flow_rate,
        acceleration=acceleration,
        current_limit=current_limit,
      )
    tip = self.get_mounted_tip(channel)
    if tip is not None:
      tip.tracker.set_volume(0.0)

  async def empty_tips(
    self,
    use_channels: Optional[List[int]] = None,
    position: Optional[float] = None,
    *,
    flow_rate: float = 200.0,
    acceleration: float = 3000.0,
    current_limit: int = 5,
    reset_dispensing_drive_after: bool = True,
  ) -> None:
    """Empty several channels' tips where they stand, the channels in parallel. See `empty_tip`.

    Args:
      use_channels: 0-indexed from the back. Every channel that senses a tip when None.
      position: where to take the pistons, in uL, at most 0.0. The bottom limit when None.
      flow_rate: in uL/s.
      acceleration: in uL/s2.
      current_limit: 0 to 7.
      reset_dispensing_drive_after: whether the pistons return to 0 afterwards.

    Raises:
      ValueError: A channel the device does not have or named twice, or a field out of range.
    """
    if use_channels is None:
      presence = await self.sense_tip_presence()
      use_channels = [channel for channel, mounted in enumerate(presence) if mounted]
    for channel in use_channels:
      self._require_channel(channel)
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must each be named once, are {use_channels}")
    await asyncio.gather(
      *(
        self.empty_tip(
          channel,
          position,
          flow_rate=flow_rate,
          acceleration=acceleration,
          current_limit=current_limit,
          reset_dispensing_drive_after=reset_dispensing_drive_after,
        )
        for channel in use_channels
      )
    )

  # -- channel initialization ------------------------------------------------

  def default_initialize_y_positions(self) -> List[float]:
    """Where each channel sits in Y during initialization, in mm, back to front.

    The channels spread evenly across the band the procedure uses, clear of one another whatever
    the channel count.

    Returns:
      One position per channel, in mm, back to front.
    """
    front, back = self.configuration.initialize_y_range
    spacing = round((back - front) * 10) // (self.num_channels - 1)
    return [(round(back * 10) - channel * spacing) / 10 for channel in range(self.num_channels)]

  async def initialize(
    self,
    x_position: Optional[float] = None,
    y_positions: Optional[List[float]] = None,
    begin_of_tip_deposit_process: Optional[float] = None,
    end_of_tip_deposit_process: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    tip_pattern: Optional[List[bool]] = None,
    tip_type: Optional[int] = None,
    discarding_method: Optional[int] = None,
    z_position_at_end_of_a_command: Optional[float] = None,
  ):
    """Initialize the channels, discarding whatever is mounted on them.

    This moves the channels: they spread out across the Y band, travel to the tip waste, and
    eject. Anything on a channel, including a gripper, ends up in the waste.

    Args:
      x_position: X to eject at, in mm. Defaults to the device's tip waste position.
      y_positions: where to put each channel in Y, in mm, back to front. Defaults to spreading
        them evenly across the Y band the procedure uses.
      begin_of_tip_deposit_process: Z to start the eject from, in mm.
      end_of_tip_deposit_process: Z the eject ends at, in mm.
      minimum_traverse_height_end: Z to leave the channels at, in mm.
      tip_pattern: which channels take part. Defaults to all of them.
      tip_type: tip type table index.
      discarding_method: how tips are discarded.
      z_position_at_end_of_a_command: deprecated, use `minimum_traverse_height_end`.
    """
    if z_position_at_end_of_a_command is not None:
      warnings.warn(
        "`z_position_at_end_of_a_command` is deprecated, use `minimum_traverse_height_end`.",
        DeprecationWarning,
        stacklevel=2,
      )
      if minimum_traverse_height_end is None:
        minimum_traverse_height_end = z_position_at_end_of_a_command
    c = self.configuration
    if x_position is None:
      if self._driver.configuration is None:
        raise RuntimeError("no configuration read; have you called `star.setup()`?")
      x_position = self._driver.configuration.tip_waste_x_position
    if y_positions is None:
      y_positions = self.default_initialize_y_positions()
    if tip_pattern is None:
      tip_pattern = [True] * self.num_channels
    if begin_of_tip_deposit_process is None:
      begin_of_tip_deposit_process = c.initialize_begin_of_tip_deposit
    if end_of_tip_deposit_process is None:
      end_of_tip_deposit_process = c.initialize_end_of_tip_deposit
    if minimum_traverse_height_end is None:
      minimum_traverse_height_end = c.initialize_z_position_at_end
    if tip_type is None:
      tip_type = c.initialize_tip_type
    if discarding_method is None:
      discarding_method = c.initialize_discarding_method

    resp = await self._driver.send_command(
      module="C0",
      command="DI",
      subsystem=_FirmwareLock.CHANNELS,
      read_timeout=c.initialize_read_timeout,
      xp=[f"{round(x_position * 10):05}"],
      yp=[f"{round(y * 10):04}" for y in y_positions],
      tp=f"{round(begin_of_tip_deposit_process * 10):04}",
      tz=f"{round(end_of_tip_deposit_process * 10):04}",
      te=f"{round(minimum_traverse_height_end * 10):04}",
      tm=[f"{tm:01}" for tm in tip_pattern],
      tt=f"{tip_type:02}",
      ti=discarding_method,
    )
    # Everything the channels carried is in the waste now, and belongs nowhere.
    for channel, involved in enumerate(tip_pattern):
      if involved:
        self._release_modelled_tip(channel)
    # The command drives every channel: along Y to its initialization position, and along Z to
    # `minimum_traverse_height_end`. Read both back, or the model has them where they were.
    await self._record_where_they_stopped("y")
    await self._record_where_they_stopped("z")
    # Initialization homes the pistons as well: the first read of where they stand comes here.
    await self.dispensing_drives_request_uL_positions()
    return resp

  # ----------------------------------------
  # Probing
  # ----------------------------------------

  def _found_nothing(self, error: STARFirmwareError, module: str) -> bool:
    """Whether a firmware error says only that a search reached its end without detecting.

    The master answers that with error 12, a channel with trace 70, or 73 when both its sensors
    searched.
    """
    return bool(error.errors) and all(
      isinstance(e, NoTeachInSignalError)
      if module == "C0"
      else e.raw_module == module and e.trace_information in (70, 73)
      for e in error.errors.values()
    )

  # -- x probing (capacitive only) --------------------------------------------------------------

  async def _unchecked_fw_probe_x_using_clld(
    self, channel: int, end_position: float, read_timeout: int = 240
  ):
    """Move the arm along X until a channel's cLLD triggers, or to the end, as given. `C0 XL`.

    Args:
      channel: the channel whose cLLD stops the search, 0-indexed from the back (`pn`).
      end_position: where the search ends, in mm, sent in 0.1 mm (`xs`).
      read_timeout: how long to wait for the answer, in s.
    """
    await self._driver.send_command(
      module="C0",
      command="XL",
      pn=f"{channel + 1:02}",  # the firmware counts channels from 1
      xs=f"{int(round(end_position * 10)):05}",
      read_timeout=read_timeout,
    )

  async def _diameter_that_probes(
    self,
    channel: int,
    allow_without_tip: bool,
    tip_bottom_diameter: float,
    stop_disc_diameter: float,
  ) -> float:
    """Diameter of what the channel probes with: its tip's, or the stop disc's when bare and
    allowed.

    Args:
      channel: the probing channel.
      allow_without_tip: whether a channel with no tip on it may probe.
      tip_bottom_diameter: diameter of the tip bottom in mm, when a tip is mounted.
      stop_disc_diameter: diameter of the stop disc in mm, when none is.

    Returns:
      The diameter of whichever of the two is on the channel, in mm.

    Raises:
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False.
    """
    has_tip = bool((await self.sense_tip_presence())[channel])
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel}; pass allow_without_tip=True to probe without one"
      )
    return tip_bottom_diameter if has_tip else stop_disc_diameter

  async def probe_x_using_clld(
    self,
    channel: int,
    direction: Literal["left", "right"],
    *,
    search_end_position: Optional[float] = None,
    post_detection_distance: float = 2.0,
    tip_bottom_diameter: float = 1.2,
    stop_disc_diameter: float = 7.0,
    allow_without_tip: bool = False,
    read_timeout: int = 240,
  ) -> Optional[float]:
    """Probe a conductive surface along X with a channel's cLLD, from where the arm stands.

    Args:
      channel: which channel, 0-indexed from the back.
      direction: "left" (decreasing x) or "right" (increasing x).
      search_end_position: where the search ends, in mm. The end of the reach in `direction` when
        None.
      post_detection_distance: how far to back away from the surface afterwards, in mm; 0 sends
        no move.
      tip_bottom_diameter: the tip's bottom diameter, in mm; half of it is added to the reading.
      stop_disc_diameter: the stop disc's, in mm, for a channel probing without a tip.
      allow_without_tip: whether to probe without a tip, on the stop disc. False requires one.
      read_timeout: how long to wait for the search, in s.

    Returns:
      The surface's X in mm, rounded to 0.1 mm, or None if the search found nothing.

    Raises:
      ValueError: If an argument is out of range, or the search end lies behind the arm.
      RuntimeError: If no configuration has been read, or the channel carries no tip and
        `allow_without_tip` is False.
    """
    self._require_channel(channel)
    diameter = await self._diameter_that_probes(
      channel, allow_without_tip, tip_bottom_diameter, stop_disc_diameter
    )
    device = self._driver.configuration
    if device is None:
      raise RuntimeError("no configuration read; have you called `star.setup()`?")
    if direction not in ("left", "right"):
      raise ValueError(f"direction must be 'left' or 'right', is {direction!r}")
    if post_detection_distance < 0:
      raise ValueError(f"post_detection_distance must be 0 or more, is {post_detection_distance}")

    here = round(await self.request_x_position(), 1)
    # 95 mm up to 125 mm past the last track: the reach the search is allowed.
    low, high = 95.0, device.instrument_size_slots * 22.5 + 125.0
    if search_end_position is None:
      search_end_position = high if direction == "right" else low
    elif not low <= search_end_position <= high:
      raise ValueError(
        f"search_end_position must be between {low} and {high} mm, is {search_end_position}"
      )
    if direction == "right" and not here < search_end_position:
      raise ValueError(f"search_end_position={search_end_position} is not right of x={here}")
    if direction == "left" and not here > search_end_position:
      raise ValueError(f"search_end_position={search_end_position} is not left of x={here}")

    found = True
    try:
      await self._unchecked_fw_probe_x_using_clld(
        channel=channel, end_position=search_end_position, read_timeout=read_timeout
      )
    except STARFirmwareError as error:
      if not self._found_nothing(error, "C0"):
        raise
      found = False
    detected = round(await self.request_x_position(), 1)

    # Back away, so a carrier moved later does not drag against the tip; 0 sends no move.
    if round(post_detection_distance, 1) > 0:
      away = post_detection_distance if direction == "left" else -post_detection_distance
      # the tip backs away at the probing height
      await self.move_to_x_position(x=detected + away, perform_safety_checks=False)
    surface = detected - diameter / 2 if direction == "left" else detected + diameter / 2
    return round(surface, 1) if found else None

  # -- y probing (capacitive only) --------------------------------------------------------------

  async def _unchecked_fw_move_y_relative(
    self,
    channel: int,
    distance_increments: int,
    speed_increments: int,
    acceleration_level: int,
    current_limit: int,
  ) -> None:
    """Move one channel's Y drive by a distance, as given, moving no other channel. `Px YS`.

    The drive keeps the speed and acceleration sent as its own.

    Args:
      channel: 0-indexed from the back.
      distance_increments: signed; positive moves backward (`ys`, `yt`).
      speed_increments: in increments/s (`yv`).
      acceleration_level: 1 to 4, each `level * 5000` increments/s2 (`yr`).
      current_limit: 0 to 7 (`yw`).
    """
    await self._driver.send_command(
      module=self.channel_id(channel),
      command="YS",
      ys=f"{abs(distance_increments):05}",
      yt="0" if distance_increments >= 0 else "1",
      yv=f"{speed_increments:04}",
      yr=f"{acceleration_level}",
      yw=f"{current_limit}",
    )

  async def _unchecked_fw_probe_y_using_clld(
    self,
    channel: int,
    end_position: int,
    detection_edge: int,
    search_speed: int,
    acceleration_level: int,
    current_limit: int,
  ):
    """Move one channel along Y until its cLLD triggers, or to the end, as given. `Px YL`.

    The drive keeps the speed and acceleration sent as its own.

    Args:
      channel: 0-indexed from the back.
      end_position: where the search ends, in Y increments (`ya`).
      detection_edge: edge steepness on detection, 0 to 1023 (`gt`).
      search_speed: increments/s (`yv`).
      acceleration_level: 1 to 4, each `level * 5000` increments/s2 (`yr`).
      current_limit: 0 to 7 (`yw`).
    """
    await self._driver.send_command(
      module=self.channel_id(channel),
      command="YL",
      ya=f"{end_position:05}",
      gt=f"{detection_edge:04}",
      gl=f"{0:04}",  # no offset after the edge, so it stops where it detected
      yv=f"{search_speed:04}",
      yr=f"{acceleration_level}",
      yw=f"{current_limit}",
      read_timeout=120,
    )

  async def probe_y_using_clld(
    self,
    channel: int,
    direction: Literal["forward", "backward"],
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    search_speed: float = 10.0,
    acceleration_level: int = 4,
    detection_edge: int = 10,
    current_limit: int = 7,
    post_detection_distance: float = 2.0,
    tip_bottom_diameter: float = 1.2,
    stop_disc_diameter: float = 7.0,
    allow_without_tip: bool = False,
  ) -> Optional[float]:
    """Probe a conductive surface along Y with a channel's cLLD, never past its neighbours.

    The neighbours' positions are read once, at the start.

    N.B.: two adjacent channels probing along Y at the same time, toward each other, may both
    enter the gap between them. This rare case is the only known crash risk: its caller must make
    sure a conductive object stands between the two.

    Args:
      channel: which channel, 0-indexed from the back.
      direction: "forward" (decreasing y) or "backward" (increasing y).
      search_start_position: where to search from, in mm. Where the channel stands when None.
      search_end_position: where the search ends, in mm. As far as the neighbour allows when None.
      search_speed: in mm/s.
      acceleration_level: 1 to 4, each `level * 5000` increments/s2.
      detection_edge: cLLD edge steepness, 0 to 1023.
      current_limit: the Y drive's current limit, 0 to 7.
      post_detection_distance: how far to move off the surface after detecting it, in mm, along
        the path just searched; 0 sends no move.
      tip_bottom_diameter: the tip's bottom diameter, in mm; half of it is added to the reading.
        1.2 is the teaching needle's.
      stop_disc_diameter: the stop disc's, in mm, for a channel probing without a tip.
      allow_without_tip: whether to probe without a tip, on the stop disc. False requires one.

    Returns:
      The surface's Y in mm, rounded to 0.1 mm, or None if the search found nothing.

    Raises:
      ValueError: If an argument is out of range, or the search end lies behind the channel.
      RuntimeError: If no configuration has been read, or the channel carries no tip and
        `allow_without_tip` is False.
    """
    self._require_channel(channel)
    diameter = await self._diameter_that_probes(
      channel, allow_without_tip, tip_bottom_diameter, stop_disc_diameter
    )
    c = self.configuration
    device = self._driver.configuration
    if device is None:
      raise RuntimeError("no configuration read; have you called `star.setup()`?")
    if direction not in ("forward", "backward"):
      raise ValueError(f"direction must be 'forward' or 'backward', is {direction!r}")

    # What the channel may reach without meeting a neighbour
    ys = await self.request_y_positions()
    if channel > 0:
      high = ys[channel - 1] - self._min_spacing_between(channel, channel - 1)
    else:
      high = device.pip_maximal_y_position
    if channel < self.num_channels - 1:
      low = ys[channel + 1] + self._min_spacing_between(channel, channel + 1)
    elif self.arm.side == "left":
      low = device.left_arm_min_y_position
    else:
      low = device.right_arm_min_y_position
    for name, value in (
      ("search_start_position", search_start_position),
      ("search_end_position", search_end_position),
    ):
      if value is not None and not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high} mm, is {value}")

    if search_start_position is not None:
      await self.move_to_y_position(channel, search_start_position)
    here = await self.request_y_position(channel)
    if direction == "backward":
      end = high if search_end_position is None else search_end_position
      if end < here:
        raise ValueError(f"channel {channel} cannot search backward from {here} to {end} mm")
    else:
      end = low if search_end_position is None else search_end_position
      if end > here:
        raise ValueError(f"channel {channel} cannot search forward from {here} to {end} mm")

    end_increments = c.y_drive_mm_to_increments(end)
    speed_increments = c.y_drive_mm_to_increments(search_speed)
    for checked, (lowest, highest), name in (
      (end_increments, c.y_range_increments, "search end, in increments,"),
      (speed_increments, c.y_drive_speed_range_increments, "search_speed, in increments/s,"),
      (acceleration_level, c.y_drive_acceleration_level_range, "acceleration_level"),
      (detection_edge, c.clld_detection_edge_range, "detection_edge"),
      (current_limit, c.y_drive_current_limit_range, "current_limit"),
    ):
      if not lowest <= checked <= highest:
        raise ValueError(f"{name} must be between {lowest} and {highest}, is {checked}")

    try:
      found, read = True, False
      try:
        try:
          await self._unchecked_fw_probe_y_using_clld(
            channel=channel,
            end_position=end_increments,
            detection_edge=detection_edge,
            search_speed=speed_increments,
            acceleration_level=acceleration_level,
            current_limit=current_limit,
          )
        except STARFirmwareError as error:
          if not self._found_nothing(error, self.channel_id(channel)):
            raise
          found = False
        detected = await self.request_y_position(channel=channel)
        read = True
      finally:
        # A search that failed, or whose read failed, left the channel where nothing records it.
        if not read:
          await self._record_where_they_stopped(axis="y", channels=[channel])

      # The post-detection move, along the path just searched, moving this channel alone.
      distance = c.y_drive_mm_to_increments(mm=min(post_detection_distance, abs(detected - here)))
      if distance > 0:
        try:
          await self._unchecked_fw_move_y_relative(
            channel=channel,
            distance_increments=-distance if direction == "backward" else distance,
            speed_increments=speed_increments,
            acceleration_level=acceleration_level,
            current_limit=current_limit,
          )
        finally:
          # Whether the move arrived or stopped part way, this read is how either is recorded.
          await self._record_where_they_stopped(axis="y", channels=[channel])
    finally:
      # The search and the post-detection move leave their speed in the drive: put the defaults
      # back, so the probe leaves nothing behind.
      try:
        if speed_increments != c.y_drive_mm_to_increments(mm=self.default_y_speed):
          await self._set_y_speed(channel=channel, speed=self.default_y_speed)
        if acceleration_level != self.default_y_acceleration_level:
          await self._set_y_acceleration_level(
            channel=channel, level=self.default_y_acceleration_level
          )
      except Exception:
        logger.warning("could not put channel %s's Y profile back to the default", channel)
    surface = detected + diameter / 2 if direction == "backward" else detected - diameter / 2
    return round(surface, 1) if found else None

  # -- z probing (capacitive, pressure, force) --------------------------------------------------

  async def _unchecked_fw_probe_z_using_clld(
    self,
    channel: int,
    end_position: int,
    start_position: int,
    search_speed: int,
    acceleration: int,
    detection_edge: int,
    detection_drop: int,
    post_detection_trajectory: int,
    post_detection_distance: int,
  ):
    """Lower one channel until its cLLD triggers, as given, in Z increments. `Px ZL`.

    Args:
      channel: 0-indexed from the back.
      end_position: stop disc height it goes no lower than (`zh`).
      start_position: stop disc height the search starts from (`zc`).
      search_speed: increments/s (`zl`).
      acceleration: thousands of increments/s2 (`zr`).
      detection_edge: edge steepness on detection, 0 to 1023 (`gt`).
      detection_drop: offset after the edge, 0 to 1023 (`gl`).
      post_detection_trajectory: 0 moves down after detection, 1 up (`zj`).
      post_detection_distance: how far it moves after detection (`zi`).
    """
    await self._driver.send_command(
      module=self.channel_id(channel),
      command="ZL",
      zh=f"{end_position:05}",
      zc=f"{start_position:05}",
      zl=f"{search_speed:05}",
      zr=f"{acceleration:03}",
      gt=f"{detection_edge:04}",
      gl=f"{detection_drop:04}",
      zj=post_detection_trajectory,
      zi=f"{post_detection_distance:04}",
    )

  async def request_last_lld_z_positions(self) -> List[float]:
    """Request where each channel last detected liquid, by cLLD or pLLD. `C0 RL`.

    Returns:
      The tip bottom's Z position at detection, in mm on the deck, by channel.
    """
    resp = await self._driver.send_command(module="C0", command="RL", fmt="lh#### (n)")
    return [round(increments / 10, 1) for increments in cast(List[int], resp["lh"])]

  async def _unchecked_fw_request_last_lld_stop_disc_z_position(self, channel: int) -> float:
    """Read where one channel's stop disc stood when it last detected liquid (`Px RH`).

    The channel's own reading: it does not depend on what the master thinks is mounted.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The stop disc height in mm.
    """
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="RH", fmt="rh#####"
    )
    return self.configuration.z_drive_increments_to_mm(cast(int, resp["rh"]))

  async def _clld_search(
    self,
    channel: int,
    end_position: float,
    start_position: float,
    search_speed: float = 10.0,
    acceleration: float = 800.0,
    detection_edge: int = 10,
    detection_drop: int = 2,
    post_detection_trajectory: Literal[0, 1] = 1,
    post_detection_distance: float = 0.0,
  ) -> None:
    """Run one channel's cLLD search between two stop disc heights, every field checked.

    Stop disc terms; no tip check; a search that finds nothing raises the channel's error.

    Args:
      channel: 0-indexed from the back.
      end_position: stop disc height it goes no lower than, in mm.
      start_position: stop disc height the search starts from, in mm.
      search_speed: in mm/s.
      acceleration: in mm/s2.
      detection_edge: cLLD edge steepness, 0 to 1023.
      detection_drop: offset after the edge, 0 to 1023.
      post_detection_trajectory: 0 moves down after detection, 1 up.
      post_detection_distance: how far it moves after detection, in mm; 0 stays there.

    Raises:
      ValueError: If a field is out of the drive's range.
      STARFirmwareError: As the channel answers, a search that found nothing included.
    """
    c = self.configuration
    if post_detection_trajectory not in (0, 1):
      raise ValueError(f"post_detection_trajectory must be 0 or 1, is {post_detection_trajectory}")
    end = c.z_drive_mm_to_increments(end_position)
    start = c.z_drive_mm_to_increments(start_position)
    speed = c.z_drive_mm_to_increments(search_speed)
    ramp = c.z_drive_acceleration_mm_to_increments(acceleration)
    distance = c.z_drive_mm_to_increments(post_detection_distance)
    for checked, (low, high), name in (
      (end, c.z_range_increments, "search end, in increments,"),
      (start, c.z_range_increments, "search start, in increments,"),
      (speed, c.z_drive_speed_range_increments, "search_speed, in increments/s,"),
      (ramp, c.z_drive_acceleration_range_increments, "acceleration, in 1000 increments/s2,"),
      (detection_edge, c.clld_detection_edge_range, "detection_edge"),
      (detection_drop, c.clld_detection_drop_range, "detection_drop"),
      (
        distance,
        c.lld_post_detection_distance_range_increments,
        "post_detection_distance, in increments,",
      ),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")
    await self._unchecked_fw_probe_z_using_clld(
      channel,
      end_position=end,
      start_position=start,
      search_speed=speed,
      acceleration=ramp,
      detection_edge=detection_edge,
      detection_drop=detection_drop,
      post_detection_trajectory=post_detection_trajectory,
      post_detection_distance=distance,
    )

  async def probe_z_using_clld(
    self,
    channel: int,
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    search_speed: float = 10.0,
    acceleration: float = 800.0,
    detection_edge: int = 10,
    detection_drop: int = 2,
    post_detection_trajectory: Literal[0, 1] = 1,
    allow_without_tip: bool = False,
    post_detection_distance: float = 2.0,
    move_to_safe_z_position_after: bool = False,
  ) -> Optional[float]:
    """Lower a channel's tip until its cLLD triggers, and read the height it detected at.

    Z safety first on a firmware error; None when nothing was found.

    Args:
      channel: which channel, 0-indexed from the back.
      search_start_position: tip bottom height to search from, in mm. As high as the tip goes
        when None.
      search_end_position: lowest tip bottom height, in mm. The drive's floor when None.
      search_speed: in mm/s.
      acceleration: in mm/s2.
      detection_edge: cLLD edge steepness, 0 to 1023.
      detection_drop: offset after the edge, 0 to 1023.
      post_detection_trajectory: 0 moves down after detection, 1 up.
      allow_without_tip: whether to probe without a tip, on the stop disc. False requires one.
      post_detection_distance: how far it moves after detection, in mm.
      move_to_safe_z_position_after: whether to raise every channel to Z safety afterwards,
        instead of resting where the search left it.

    Returns:
      The tip bottom height the channel detected at, in mm, its stop disc's without a tip; None if
      the search found nothing.

    Raises:
      RuntimeError: If the channel carries no tip and `allow_without_tip` is False.
      ValueError: If an argument is out of range.
    """
    self._require_channel(channel)
    # The search runs on the stop disc, which sits the overhang above the tip bottom.
    has_tip = (await self.sense_tip_presence())[channel]
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel}; pass allow_without_tip=True to probe without one"
      )
    overhang = await self.request_tip_overhang(channel) if has_tip else 0.0
    c = self.configuration
    lowest, highest = (c.z_drive_increments_to_mm(i) for i in c.z_range_increments)
    top, floor = highest - overhang, round(lowest - overhang, 2)
    if search_start_position is None:
      search_start_position = top
    if search_end_position is None:
      search_end_position = floor
    if search_end_position < floor:
      raise ValueError(f"search_end_position must be at least {floor} mm, is {search_end_position}")
    if not search_end_position <= search_start_position <= top:
      raise ValueError(
        f"search_start_position must be between {search_end_position} and {top} mm, "
        f"is {search_start_position}"
      )
    try:
      await self._clld_search(
        channel,
        search_end_position + overhang,
        round(search_start_position + overhang, 2),
        search_speed=search_speed,
        acceleration=acceleration,
        detection_edge=detection_edge,
        detection_drop=detection_drop,
        post_detection_trajectory=post_detection_trajectory,
        post_detection_distance=post_detection_distance,
      )
    except STARFirmwareError as error:
      await self.move_to_safe_z()
      if not self._found_nothing(error, self.channel_id(channel)):
        raise
      return None
    if move_to_safe_z_position_after:
      await self.move_to_safe_z()
    if has_tip:
      return (await self.request_last_lld_z_positions())[channel]
    # Bare, the stop disc's own height at detection: the master's (`C0 RL`) can still subtract a
    # CoRe gripper tool put back in its holder since.
    return await self._unchecked_fw_request_last_lld_stop_disc_z_position(channel=channel)

  async def _unchecked_fw_probe_z_using_plld(
    self,
    channel: int,
    end_position: int,
    start_position: int,
    post_detection_distance: int,
    post_detection_trajectory: int,
    tip_has_filter: bool,
    clld_detection_edge: int,
    clld_detection_drop: int,
    plld_detection_edge: int,
    plld_detection_drop: int,
    clld_verification: bool,
    max_delta_plld_clld: int,
    mode: int,
    foam_detection_drop: int,
    foam_detection_edge_tolerance: int,
    foam_ad_values: int,
    foam_search_speed: int,
    dispense_back_mode: int,
    dispense_back_volume: int,
    approach_speed: int,
    search_speed: int,
    acceleration: int,
    z_current_limit: int,
    dispensing_speed: int,
    dispensing_acceleration: int,
    dispensing_max_speed: int,
    dispensing_current_limit: int,
    read_timeout: int = 120,
  ) -> List[int]:
    """Lower one channel until its pressure sensor meets a surface, as given. `Px ZE`.

    Args:
      channel: 0-indexed from the back.
      end_position: stop disc height it goes no lower than (`zh`).
      start_position: stop disc height the search starts from (`zc`).
      post_detection_distance: how far it moves after detection (`zi`).
      post_detection_trajectory: 0 moves down after detection, 1 up (`zj`).
      tip_has_filter: whether the tip has a filter (`gf`).
      clld_detection_edge: cLLD edge steepness, 0 to 1023 (`gt`).
      clld_detection_drop: offset after the cLLD edge, 0 to 1023 (`gl`).
      plld_detection_edge: pLLD edge steepness, 0 to 1023 (`gu`).
      plld_detection_drop: offset after the pLLD edge, 0 to 1023 (`gn`).
      clld_verification: whether the cLLD searches alongside to verify (`gm`).
      max_delta_plld_clld: how far the two detections may differ, in increments (`gz`).
      mode: 0 stops at the liquid, 1 at the foam and then the liquid (`cj`).
      foam_detection_drop: foam detection drop, 0 to 1023 (`co`).
      foam_detection_edge_tolerance: foam edge tolerance, 0 to 1023 (`cp`).
      foam_ad_values: foam AD values, 0 to 4999 (`cq`).
      foam_search_speed: search speed through the foam, increments/s (`cl`).
      dispense_back_mode: 1 dispenses `dispense_back_volume` back after detection, 0 not (`cc`).
      dispense_back_volume: in dispensing drive increments (`cd`).
      approach_speed: speed above the start position, increments/s (`zv`).
      search_speed: increments/s (`zl`).
      acceleration: thousands of increments/s2 (`zr`).
      z_current_limit: Z drive current limit, 0 to 7 (`zw`).
      dispensing_speed: dispensing drive speed, increments/s (`dl`).
      dispensing_acceleration: dispensing drive acceleration, increments/s2 (`dr`).
      dispensing_max_speed: dispensing drive top speed, increments/s (`dv`).
      dispensing_current_limit: dispensing drive current limit, 0 to 7 (`dw`).
      read_timeout: how long to wait for the answer, in s. A search can take over 30 s.

    Returns:
      The stop disc heights it detected at, in Z increments (`if`).
    """
    resp = await self._driver.send_command(
      module=self.channel_id(channel),
      command="ZE",
      zh=f"{end_position:05}",
      zc=f"{start_position:05}",
      zi=f"{post_detection_distance:04}",
      zj=f"{post_detection_trajectory:01}",
      gf=str(int(tip_has_filter)),
      gt=f"{clld_detection_edge:04}",
      gl=f"{clld_detection_drop:04}",
      gu=f"{plld_detection_edge:04}",
      gn=f"{plld_detection_drop:04}",
      gm=str(int(clld_verification)),
      gz=f"{max_delta_plld_clld:04}",
      cj=str(mode),
      co=f"{foam_detection_drop:04}",
      cp=f"{foam_detection_edge_tolerance:04}",
      cq=f"{foam_ad_values:04}",
      cl=f"{foam_search_speed:05}",
      cc=str(dispense_back_mode),
      cd=f"{dispense_back_volume:05}",
      zv=f"{approach_speed:05}",
      zl=f"{search_speed:05}",
      zr=f"{acceleration:03}",
      zw=f"{z_current_limit}",
      dl=f"{dispensing_speed:05}",
      dr=f"{dispensing_acceleration:03}",
      dv=f"{dispensing_max_speed:05}",
      dw=f"{dispensing_current_limit}",
      fmt="if##### (n)",
      read_timeout=read_timeout,
    )
    return cast(List[int], resp["if"])

  async def _plld_search(
    self,
    channel: int,
    end_position: float,
    start_position: float,
    *,
    approach_speed: float = 120.0,
    search_speed: float = 10.0,
    acceleration: float = 800.0,
    z_current_limit: Optional[int] = None,
    tip_has_filter: Optional[bool] = None,
    dispensing_speed: float = 5.0,
    dispensing_acceleration: float = 0.2,
    dispensing_max_speed: float = 14.5,
    dispensing_current_limit: int = 3,
    detection_edge: int = 30,
    detection_drop: int = 10,
    clld_verification: bool = False,
    clld_detection_edge: int = 10,
    clld_detection_drop: int = 2,
    max_delta_plld_clld: float = 5.0,
    mode: Optional["Pipettes.PressureLLDMode"] = None,
    foam_detection_drop: int = 30,
    foam_detection_edge_tolerance: int = 30,
    foam_ad_values: int = 30,
    foam_search_speed: float = 10.0,
    dispense_back_volume: Optional[float] = None,
    post_detection_trajectory: Literal[0, 1] = 1,
    post_detection_distance: float = 0.0,
    read_timeout: int = 120,
  ) -> List[float]:
    """Run one channel's pressure search between two stop disc heights, every field checked.

    Approach at `approach_speed`, then search at `search_speed` with the dispensing drive drawing.
    `clld_verification` adds a capacitive search that must agree within `max_delta_plld_clld`;
    foam mode searches on through the foam to the liquid. Stop disc terms; no tip check.

    Args:
      channel: 0-indexed from the back.
      end_position: stop disc height it goes no lower than, in mm.
      start_position: stop disc height the search starts from, in mm.
      approach_speed: above the start position, in mm/s.
      search_speed: in mm/s.
      acceleration: in mm/s2.
      z_current_limit: Z drive current limit, 0 to 7. `default_z_current_limit` when None.
      tip_has_filter: whether the tip has a filter. What the model says of the mounted tip when
        None, and no filter if the model has none.
      dispensing_speed: of the dispensing drive during the search, in mm/s.
      dispensing_acceleration: in mm/s2.
      dispensing_max_speed: in mm/s.
      dispensing_current_limit: 0 to 7.
      detection_edge: pLLD edge steepness, 0 to 1023.
      detection_drop: offset after the pLLD edge, 0 to 1023.
      clld_verification: whether the cLLD searches alongside to verify.
      clld_detection_edge: cLLD edge steepness, 0 to 1023.
      clld_detection_drop: offset after the cLLD edge, 0 to 1023.
      max_delta_plld_clld: how far the two detections may differ, in mm.
      mode: what the search stops at. The liquid when None.
      foam_detection_drop: 0 to 1023.
      foam_detection_edge_tolerance: 0 to 1023.
      foam_ad_values: 0 to 4999.
      foam_search_speed: through the foam, in mm/s.
      dispense_back_volume: dispensed back after detection, in uL. Nothing when None.
      post_detection_trajectory: 0 moves down after detection, 1 up.
      post_detection_distance: how far it moves after detection, in mm; 0 stays there.
      read_timeout: how long to wait for the search, in s.

    Returns:
      The stop disc heights it detected at, in mm: one, or in foam mode the foam's and then the
      liquid's.

    Raises:
      ValueError: If a field is out of the drive's range.
      STARFirmwareError: As the channel answers, a search that found nothing included.
    """
    c = self.configuration
    if mode is None:
      mode = self.PressureLLDMode.LIQUID
    if post_detection_trajectory not in (0, 1):
      raise ValueError(f"post_detection_trajectory must be 0 or 1, is {post_detection_trajectory}")
    if z_current_limit is None:
      z_current_limit = self.default_z_current_limit
    if tip_has_filter is None:
      tip = self.get_mounted_tip(channel)
      tip_has_filter = tip is not None and tip.has_filter
    end = c.z_drive_mm_to_increments(end_position)
    start = c.z_drive_mm_to_increments(start_position)
    approach = c.z_drive_mm_to_increments(approach_speed)
    speed = c.z_drive_mm_to_increments(search_speed)
    ramp = c.z_drive_acceleration_mm_to_increments(acceleration)
    distance = c.z_drive_mm_to_increments(post_detection_distance)
    delta = c.z_drive_mm_to_increments(max_delta_plld_clld)
    foam_speed = c.z_drive_mm_to_increments(foam_search_speed)
    d_speed = c.dispensing_drive_mm_to_increments(dispensing_speed)
    d_ramp = c.dispensing_drive_mm_to_increments(dispensing_acceleration)
    d_max = c.dispensing_drive_mm_to_increments(dispensing_max_speed)
    back = (
      0
      if dispense_back_volume is None
      else c.dispensing_drive_uL_to_increments(dispense_back_volume)
    )
    for checked, (low, high), name in (
      (end, c.z_range_increments, "search end, in increments,"),
      (start, c.z_range_increments, "search start, in increments,"),
      (approach, c.z_drive_speed_range_increments, "approach_speed, in increments/s,"),
      (speed, c.z_drive_speed_range_increments, "search_speed, in increments/s,"),
      (ramp, c.z_drive_acceleration_range_increments, "acceleration, in 1000 increments/s2,"),
      (z_current_limit, c.z_drive_current_limit_range, "z_current_limit"),
      (d_speed, c.dispensing_drive_speed_range_increments, "dispensing_speed, in increments/s,"),
      (
        d_ramp,
        c.dispensing_drive_acceleration_range_increments,
        "dispensing_acceleration, in increments/s2,",
      ),
      (d_max, c.dispensing_drive_speed_range_increments, "dispensing_max_speed, in increments/s,"),
      (
        dispensing_current_limit,
        c.dispensing_drive_current_limit_range,
        "dispensing_current_limit",
      ),
      (detection_edge, c.plld_detection_edge_range, "detection_edge"),
      (detection_drop, c.plld_detection_drop_range, "detection_drop"),
      (clld_detection_edge, c.clld_detection_edge_range, "clld_detection_edge"),
      (clld_detection_drop, c.clld_detection_drop_range, "clld_detection_drop"),
      (delta, c.lld_max_delta_range_increments, "max_delta_plld_clld, in increments,"),
      (foam_detection_drop, c.plld_foam_detection_drop_range, "foam_detection_drop"),
      (
        foam_detection_edge_tolerance,
        c.plld_foam_detection_edge_tolerance_range,
        "foam_detection_edge_tolerance",
      ),
      (foam_ad_values, c.plld_foam_ad_values_range, "foam_ad_values"),
      (
        foam_speed,
        c.plld_foam_search_speed_range_increments,
        "foam_search_speed, in increments/s,",
      ),
      (back, c.dispensing_drive_volume_range_increments, "dispense_back_volume, in increments,"),
      (
        distance,
        c.lld_post_detection_distance_range_increments,
        "post_detection_distance, in increments,",
      ),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")
    found = await self._unchecked_fw_probe_z_using_plld(
      channel,
      end_position=end,
      start_position=start,
      post_detection_distance=distance,
      post_detection_trajectory=post_detection_trajectory,
      tip_has_filter=tip_has_filter,
      clld_detection_edge=clld_detection_edge,
      clld_detection_drop=clld_detection_drop,
      plld_detection_edge=detection_edge,
      plld_detection_drop=detection_drop,
      clld_verification=clld_verification,
      max_delta_plld_clld=delta,
      mode=mode.value,
      foam_detection_drop=foam_detection_drop,
      foam_detection_edge_tolerance=foam_detection_edge_tolerance,
      foam_ad_values=foam_ad_values,
      foam_search_speed=foam_speed,
      dispense_back_mode=0 if dispense_back_volume is None else 1,
      dispense_back_volume=back,
      approach_speed=approach,
      search_speed=speed,
      acceleration=ramp,
      z_current_limit=z_current_limit,
      dispensing_speed=d_speed,
      dispensing_acceleration=d_ramp,
      dispensing_max_speed=d_max,
      dispensing_current_limit=dispensing_current_limit,
      read_timeout=read_timeout,
    )
    wanted = 2 if mode == self.PressureLLDMode.FOAM else 1
    return [c.z_drive_increments_to_mm(increments) for increments in found[:wanted]]

  async def probe_z_using_plld(
    self,
    channel: int,
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    pressure_mode: Optional["Pipettes.PressureLLDMode"] = None,
    allow_without_tip: bool = False,
    post_detection_distance: float = 2.0,
    move_to_safe_z_position_after: bool = False,
    **search: Any,
  ) -> Optional[List[float]]:
    """Lower a channel's tip until the pressure says it met the liquid, and read the height.

    Other search settings pass to `_plld_search` by name and take its defaults.

    Args:
      channel: which channel, 0-indexed from the back.
      search_start_position: tip bottom height to search from, in mm. As high as the tip goes
        when None.
      search_end_position: lowest tip bottom height, in mm. The drive's floor when None.
      pressure_mode: what the search stops at. The liquid when None.
      allow_without_tip: whether to probe without a tip, on the stop disc. False requires one.
      post_detection_distance: how far it moves after detection, in mm.
      move_to_safe_z_position_after: whether to raise every channel to Z safety afterwards,
        instead of resting where the search left it.
      search: the rest of `_plld_search`'s settings, by name.

    Returns:
      The tip bottom heights detected, in mm: the liquid's, or in foam mode the foam's and then
      the liquid's. None if the search found nothing.

    Raises:
      RuntimeError: If the channel carries no tip and `allow_without_tip` is False.
      ValueError: If an argument is out of range.
    """
    self._require_channel(channel)
    has_tip = (await self.sense_tip_presence())[channel]
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel}; pass allow_without_tip=True to probe without one"
      )
    overhang = await self.request_tip_overhang(channel) if has_tip else 0.0
    c = self.configuration
    lowest, highest = (c.z_drive_increments_to_mm(i) for i in c.z_range_increments)
    top, floor = highest - overhang, round(lowest - overhang, 2)
    if search_start_position is None:
      search_start_position = top
    if search_end_position is None:
      search_end_position = floor
    if search_end_position < floor:
      raise ValueError(f"search_end_position must be at least {floor} mm, is {search_end_position}")
    if not search_end_position <= search_start_position <= top:
      raise ValueError(
        f"search_start_position must be between {search_end_position} and {top} mm, "
        f"is {search_start_position}"
      )
    try:
      detected = await self._plld_search(
        channel,
        search_end_position + overhang,
        round(search_start_position + overhang, 2),
        mode=pressure_mode,
        post_detection_distance=post_detection_distance,
        **search,
      )
    except STARFirmwareError as error:
      await self.move_to_safe_z()
      if not self._found_nothing(error, self.channel_id(channel)):
        raise
      return None
    if move_to_safe_z_position_after:
      await self.move_to_safe_z()
    return [round(stop_disc - overhang, 2) for stop_disc in detected]

  async def _unchecked_fw_probe_z_using_ztouch(
    self,
    channel: int,
    start_position: int,
    end_position: int,
    search_speed: int,
    approach_speed: int,
    acceleration: int,
    detection_limiter_pwm: int,
    push_force_pwm: int,
  ) -> int:
    """Send the z-touch search as given, in Z increments; the stop disc where it stopped. `Px ZH`.

    Args:
      channel: 0-indexed from the back.
      start_position: stop disc height the search starts from (`zb`).
      end_position: stop disc height it goes no lower than (`za`).
      search_speed: search speed, increments/s (`zu`).
      approach_speed: speed to the start, increments/s (`zv`).
      acceleration: thousands of increments/s2 (`zr`).
      detection_limiter_pwm: offset PWM limiter for the search, 0 to 125 (`cg`).
      push_force_pwm: offset PWM push-down force, 0 to 125; 0 switches the drive off (`cf`).

    Returns:
      The stop disc's height where the search stopped, in Z increments (`rz`).
    """
    resp = await self._driver.send_command(
      module=self.channel_id(channel),
      command="ZH",
      zb=f"{start_position:05}",
      za=f"{end_position:05}",
      zv=f"{approach_speed:05}",
      zr=f"{acceleration:03}",
      zu=f"{search_speed:05}",
      cg=f"{detection_limiter_pwm:03}",
      cf=f"{push_force_pwm:03}",
      fmt="rz#####",
    )
    return cast(int, resp["rz"])

  async def _ztouch_search(
    self,
    channel: int,
    end_position: float,
    start_position: float,
    *,
    search_speed: float = 10.0,
    approach_speed: float = 125.0,
    acceleration: float = 800.0,
    detection_limiter_pwm: int = 1,
    push_force_pwm: int = 0,
  ) -> float:
    """Run one channel's z-touch search between two stop disc heights, every field checked.

    Stop disc terms; no tip check; where the channel stopped is not recorded here.

    Args:
      channel: 0-indexed from the back.
      end_position: stop disc height it goes no lower than, in mm.
      start_position: stop disc height the search starts from, in mm.
      search_speed: in mm/s.
      approach_speed: down to the start, in mm/s.
      acceleration: in mm/s2.
      detection_limiter_pwm: the force at which the search stops, 0 to 125.
      push_force_pwm: the push-down force once stopped, 0 to 125; 0 switches the drive off.

    Returns:
      The stop disc height where the search stopped, in mm. After error 63 (limit stop not
      found), the channel's own position, where it ran to the end.

    Raises:
      ValueError: If a field is out of the drive's range.
      STARFirmwareError: As the channel answers, but error 63 with the channel at the end.
    """
    c = self.configuration
    end = c.z_drive_mm_to_increments(end_position)
    start = c.z_drive_mm_to_increments(start_position)
    speed = c.z_drive_mm_to_increments(search_speed)
    approach = c.z_drive_mm_to_increments(approach_speed)
    ramp = c.z_drive_acceleration_mm_to_increments(acceleration)
    for checked, (low, high), name in (
      (end, c.z_range_increments, "search end, in increments,"),
      (start, c.z_range_increments, "search start, in increments,"),
      (speed, c.z_drive_speed_range_increments, "search_speed, in increments/s,"),
      (approach, c.z_drive_speed_range_increments, "approach_speed, in increments/s,"),
      (ramp, c.z_drive_acceleration_range_increments, "acceleration, in 1000 increments/s2,"),
      (detection_limiter_pwm, c.z_touch_pwm_range, "detection_limiter_pwm"),
      (push_force_pwm, c.z_touch_pwm_range, "push_force_pwm"),
    ):
      if not low <= checked <= high:
        raise ValueError(f"{name} must be between {low} and {high}, is {checked}")
    try:
      stopped_at = await self._unchecked_fw_probe_z_using_ztouch(
        channel,
        start_position=start,
        end_position=end,
        search_speed=speed,
        approach_speed=approach,
        acceleration=ramp,
        detection_limiter_pwm=detection_limiter_pwm,
        push_force_pwm=push_force_pwm,
      )
    except STARFirmwareError as error:
      module = self.channel_id(channel=channel)
      if not error.errors or any(
        e.raw_module != module or e.trace_information != 63 for e in error.errors.values()
      ):
        raise
      # Error 63 answers no position: read where the channel stands.
      stop_disc = await self.request_stop_disc_z_position(channel=channel)
      if not (
        -self._ztouch_past_end_allowance <= stop_disc - end_position <= self._ztouch_end_allowance
      ):
        raise
      return stop_disc
    return c.z_drive_increments_to_mm(stopped_at)

  def _require_ztouch_firmware(self, channel: int) -> None:
    """Raise unless the channel's firmware, as discovery recorded it, is from 2022 on."""
    version = self.configuration.channels[channel].firmware_version
    if version is None:
      raise RuntimeError(f"channel {channel} has no firmware version recorded; run setup first")
    if parse_firmware_version_date(version).year < 2022:
      raise RuntimeError(f"channel {channel} runs {version}; z-touch needs firmware from 2022")

  def _warn_ztouch_on_soft_tips(self, channels: Iterable[int]) -> None:
    """Warn where a channel carries a 50 uL tip: it bends under the force a Z-touch presses with."""
    soft = sorted(
      channel
      for channel in channels
      if isinstance(tip := self.get_mounted_tip(channel), HamiltonTip)
      and tip.model in ("hamilton_tip_50uL", "hamilton_tip_50uL_filter")
    )
    if soft:
      logger.warning(
        "channels %s carry 50 uL tips, which bend under a Z-touch: the height touched may be off "
        "and the tip may stay bent",
        soft,
      )

  async def probe_z_using_ztouch(
    self,
    channel: int,
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    search_speed: float = 10.0,
    approach_speed: float = 125.0,
    acceleration: float = 800.0,
    detection_limiter_pwm: int = 1,
    push_force_pwm: int = 0,
    allow_without_tip: bool = False,
    post_detection_distance: float = 2.0,
    move_to_safe_z_position_after: bool = False,
  ) -> Optional[float]:
    """Lower a channel's tip until it presses on something, and read the height.

    Approach at `approach_speed`, search at `search_speed` with the force held to
    `detection_limiter_pwm`. Afterwards `post_detection_distance` above what it met, or Z safety
    when asked. None when the search reached its end and met nothing. Channel firmware
    from 2022 on.

    Args:
      channel: which channel, 0-indexed from the back.
      search_start_position: tip bottom height the search starts from, in mm. As high as the tip
        goes when None.
      search_end_position: lowest tip bottom height, in mm. The drive's floor when None.
      search_speed: in mm/s.
      approach_speed: down to the start, in mm/s.
      acceleration: in mm/s2.
      detection_limiter_pwm: the force at which the search stops, 0 to 125.
      push_force_pwm: the push-down force once stopped, 0 to 125; 0 switches the drive off.
      allow_without_tip: whether to probe without a tip, on the stop disc. False requires one.
      post_detection_distance: how far the channel backs off afterwards, in mm; 0 stays.
      move_to_safe_z_position_after: whether to raise every channel to Z safety afterwards,
        instead of resting where the search left it.

    Returns:
      The tip bottom height where it stopped, in mm, or None if it reached the end.

    Raises:
      RuntimeError: If the channel carries no tip and `allow_without_tip` is False, or its
        firmware predates 2022.
      ValueError: If an argument is out of range.
    """
    self._require_channel(channel)
    self._require_ztouch_firmware(channel)
    self._warn_ztouch_on_soft_tips([channel])
    has_tip = (await self.sense_tip_presence())[channel]
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel}; pass allow_without_tip=True to probe without one"
      )
    overhang = await self.request_tip_overhang(channel) if has_tip else 0.0
    c = self.configuration
    lowest, highest = (c.z_drive_increments_to_mm(i) for i in c.z_range_increments)
    top, floor = highest - overhang, round(lowest - overhang, 2)
    if search_start_position is None:
      search_start_position = top
    if search_end_position is None:
      search_end_position = floor
    if not floor <= search_end_position <= top:
      raise ValueError(
        f"search_end_position must be between {floor} and {top} mm, is {search_end_position}"
      )
    if not search_end_position <= search_start_position <= top:
      raise ValueError(
        f"search_start_position must be between {search_end_position} and {top} mm, "
        f"is {search_start_position}"
      )
    try:
      stop_disc = await self._ztouch_search(
        channel,
        round(search_end_position + overhang, 2),
        round(search_start_position + overhang, 2),
        search_speed=search_speed,
        approach_speed=approach_speed,
        acceleration=acceleration,
        detection_limiter_pwm=detection_limiter_pwm,
        push_force_pwm=push_force_pwm,
      )
    except STARFirmwareError:
      # The search went out and stopped somewhere: read where, then come up.
      await self._record_where_they_stopped("z")
      await self.move_to_safe_z()
      raise
    await self._record_where_they_stopped("z")
    tip_bottom = round(stop_disc - overhang, 2)
    touched = None if tip_bottom - search_end_position <= self._ztouch_end_allowance else tip_bottom
    if move_to_safe_z_position_after:
      await self.move_to_safe_z()
    elif post_detection_distance:
      await self.move_stop_disc_to_z_position(
        channel, round(stop_disc + post_detection_distance, 2)
      )
    return touched

  # -- over many containers: liquid heights, volumes, and floors -------------------------------

  async def _prepare_batched(
    self,
    deck: Resource,
    containers: Sequence[Container],
    use_channels: Optional[List[int]],
    resource_offsets: Optional[List[Coordinate]],
    x_grouping_tolerance: Optional[float],
    minimum_traverse_height_start: Optional[float],
    minimum_traverse_height_end: Optional[float] = None,
    presence: Optional[Sequence[int]] = None,
  ) -> Tuple[List[int], Dict[int, float], List[ChannelBatch]]:
    """Check the channels and their tips, raise them, and plan the batches; X and Y stay put.

    More containers than channels are dealt in cycles, one per channel each cycle, each cycle
    planned into batches.

    Args:
      deck: what the containers are placed on.
      containers: any number.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None,
        up to every channel.
      resource_offsets: added to where each channel goes in its container, in mm, one per
        container. Planned when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      minimum_traverse_height_start: the height every low channel's lowest point is raised to,
        in mm. Z safety when None.
      minimum_traverse_height_end: where the tips are to be left at the end, in mm, checked here
        against each tip's reach so the refusal comes before anything is in a container.
      presence: what `sense_tip_presence` answered a moment ago, to spare asking again.

    Returns:
      The channel each container gets, per container; each channel's tip overhang in mm keyed by
      channel; and the batches in the order to run them.

    Raises:
      ValueError: If the channels or offsets do not match the containers, or a tip cannot reach
        the end.
      RuntimeError: If a channel used carries no tip.
    """
    if use_channels is None:
      use_channels = list(range(min(len(containers), self.num_channels)))
    if not containers:
      raise ValueError("no containers to probe")
    if not use_channels or len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must name distinct channels, is {use_channels}")
    if resource_offsets is not None and len(resource_offsets) != len(containers):
      raise ValueError(f"{len(resource_offsets)} offsets for {len(containers)} containers")
    # A cycle is as many containers as there are channels, one each.
    cycle = len(use_channels)
    cycles = [list(containers[at : at + cycle]) for at in range(0, len(containers), cycle)]
    channels = [use_channels[job % cycle] for job in range(len(containers))]
    for dealt in cycles:
      validate_channel_selections(dealt, self.num_channels, use_channels[: len(dealt)])
    if presence is None:
      presence = await self.sense_tip_presence()
    bare = [channel for channel in use_channels if not presence[channel]]
    if bare:
      raise RuntimeError(f"channels {bare} carry no tip")
    # The overhang is the stop disc over the tip bottom, both read where they stand, on the
    # channels used.
    lowest = await self._unchecked_fw_request_lowest_z_positions()
    overhangs = {
      ch: round(await self.request_stop_disc_z_position(ch) - lowest[ch], 2) for ch in use_channels
    }
    if minimum_traverse_height_end is not None:
      top = self.configuration.z_range[1]
      too_high = {ch: round(top - overhangs[ch], 2) for ch in use_channels}
      too_high = {
        ch: reach for ch, reach in too_high.items() if minimum_traverse_height_end > reach
      }
      if too_high:
        raise ValueError(
          f"minimum_traverse_height_end {minimum_traverse_height_end} mm is above what the tips "
          f"reach: {too_high}"
        )
    if minimum_traverse_height_start is None:
      await self.move_to_safe_z()
    else:
      raises = await self._traverse_raise_targets(minimum_traverse_height_start)
      if raises:
        await self.move_stop_disc_to_z_positions(raises)
    tolerance = (
      self.default_x_grouping_tolerance if x_grouping_tolerance is None else x_grouping_tolerance
    )
    batches: List[ChannelBatch] = []
    for number, dealt in enumerate(cycles):
      first = number * cycle
      offsets = None if resource_offsets is None else resource_offsets[first : first + len(dealt)]
      for batch in plan_batches(
        use_channels=use_channels[: len(dealt)],
        containers=dealt,
        # One value per channel, as `plan_batches` reads it: a pair takes the larger of its two.
        channel_spacings=[
          self._min_pair_spacing(i=channel, j=channel) for channel in range(self.num_channels)
        ],
        wrt_resource=deck,
        x_tolerance=tolerance,
        resource_offsets=offsets,
      ):
        # The planner counts jobs within the cycle; the rest counts them over every container.
        batches.append(dataclasses.replace(batch, indices=[first + job for job in batch.indices]))
    return channels, overhangs, batches

  async def _execute_batched(
    self,
    func: Callable[[ChannelBatch], Awaitable[T]],
    batches: Sequence[ChannelBatch],
    minimum_traverse_height_during: Optional[float],
  ) -> List[T]:
    """Take the channels to each batch in turn and run `func` there; Z safety on any failure.

    Between batches: up to `minimum_traverse_height_during`, or Z safety when None, whatever the
    model has; then `X0 XP` and `C0 JY` to the batch.

    Args:
      func: what to do at a batch. It moves nothing in X or Y.
      batches: as planned, in ascending X.
      minimum_traverse_height_during: the height every low channel's lowest point is raised to
        between batches, in mm. Z safety when None.

    Returns:
      What `func` answered at each batch, in order.
    """
    results: List[T] = []
    try:
      for index, batch in enumerate(batches):
        if index > 0:
          if minimum_traverse_height_during is None:
            # Always, as legacy does: a liquid search records nothing, so the model can have the
            # channels up while they still stand in the container they searched.
            await self.move_to_safe_z()
          else:
            raises = await self._traverse_raise_targets(minimum_traverse_height_during)
            if raises:
              await self.move_stop_disc_to_z_positions(raises)
        # Raised already, so the move raises nothing more.
        await self.move_to_xy_positions(
          batch.x_position, batch.y_positions, make_space=True, minimum_traverse_height_start=0
        )
        results.append(await func(batch))
    except BaseException:
      # A firmware error, a cancellation, an interrupt: the channels come up before it goes on.
      await self.move_to_safe_z()
      raise
    return results

  async def _finish_batched_heights(
    self,
    per_batch: Sequence[Dict[int, List[Optional[float]]]],
    channels: Sequence[int],
    containers: Sequence[Container],
    z_cavity_bottom: Sequence[float],
    minimum_traverse_height_end: Optional[float],
    what: str,
  ) -> List[Optional[float]]:
    """Turn the rounds of every batch into one height per container, and leave the channels.

    Args:
      per_batch: what each batch's rounds found, in mm on the deck, by job index.
      channels: the channel each container got, per job.
      containers: per job.
      z_cavity_bottom: per job, on the deck in mm.
      minimum_traverse_height_end: where the tips are left, in mm. Z safety when None.
      what: what was searched for, for the error.

    Returns:
      The mean of the rounds above each container's cavity bottom, in mm; None where no round
      found anything.

    Raises:
      RuntimeError: If something was found in some rounds and not in others.
    """
    found: Dict[int, List[Optional[float]]] = {}
    for batch_found in per_batch:
      for job, heights in batch_found.items():
        found.setdefault(job, []).extend(heights)
    above_bottom: List[Optional[float]] = []
    inconsistent = []
    for job, (channel, container) in enumerate(zip(channels, containers)):
      rounds = found[job]
      valid = [height for height in rounds if height is not None]
      if not valid:
        above_bottom.append(None)
      elif len(valid) == len(rounds):
        above_bottom.append(round(sum(valid) / len(valid) - z_cavity_bottom[job], 2))
      else:
        inconsistent.append(
          f"channel {channel} in {container.name}: {len(valid)} of {len(rounds)} rounds"
        )
    if inconsistent:
      await self.move_to_safe_z()
      raise RuntimeError(
        f"{what} found in some rounds and not in others, so it may be at the detection limit: "
        + "; ".join(inconsistent)
      )
    if minimum_traverse_height_end is None:
      await self.move_to_safe_z()
    else:
      await self.move_tool_bottom_to_z_positions(
        {channel: minimum_traverse_height_end for channel in sorted(set(channels))}
      )
    return above_bottom

  def _get_stop_disc_search_windows(
    self,
    batch: ChannelBatch,
    overhangs: Dict[int, float],
    z_cavity_bottom: Sequence[float],
    z_start: Sequence[float],
    below_bottom: float,
  ) -> List[Tuple[int, int, float, float]]:
    """The stop disc window each channel of a batch searches, lowest channel number first.

    From `z_start`, capped at the drive's top, down to `below_bottom` under the cavity bottom,
    capped at the drive's bottom, both plus the channel's overhang.

    Args:
      batch: the channels and which container each has, by job index.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      z_cavity_bottom: per job, on the deck in mm.
      z_start: per job, tip bottom height the search starts from, on the deck in mm.
      below_bottom: how far under the cavity bottom it may go, in mm.

    Returns:
      (channel, job, end, start) per channel, the heights in mm.
    """
    bottom, top = self.configuration.z_range
    windows = []
    for channel, job in sorted(zip(batch.channels, batch.indices)):
      end = round(max(z_cavity_bottom[job] - below_bottom + overhangs[channel], bottom), 2)
      start = round(min(z_start[job] + overhangs[channel], top), 2)
      windows.append((channel, job, end, start))
    return windows

  async def _probe_batch_liquid_heights(
    self,
    batch: ChannelBatch,
    containers: Sequence[Container],
    *,
    overhangs: Dict[int, float],
    z_cavity_bottom: Sequence[float],
    z_start: Sequence[float],
    lld_modes: Sequence[LLDMode],
    search_speed: float,
    n_replicates: int,
    approach_speed: Optional[float] = None,
  ) -> Dict[int, List[Optional[float]]]:
    """Search for the liquid in every container of one batch, the channels together, n times.

    From `z_start` to `search_limit_below_cavity_bottom` under the cavity bottom, on the stop disc.
    One `C0 RL` per round; None where a channel found nothing. Each channel is then modelled where
    its search left it: its stop disc an overhang above the surface found, or at its window's end.
    A surface more than `surface_limit_above_top` above its container's top on the deck ends the
    round with an error.

    Args:
      batch: the channels and which container each has, by job index.
      containers: per job, what each channel searches in; their tops are read off the deck, and
        the simulator answers the searches from their trackers.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      z_cavity_bottom: per job, on the deck in mm.
      z_start: per job, tip bottom height the search starts from, on the deck in mm.
      lld_modes: per job, capacitive or pressure.
      search_speed: in mm/s.
      n_replicates: how many rounds.
      approach_speed: the channels go to their starts together first, at this speed in mm/s.
        None leaves the approach to the search command, at the drive's stored speed.

    Returns:
      The heights found, in mm on the deck, one list per job index; None where nothing was found.

    Raises:
      STARFirmwareError: Anything a channel answered other than that it found nothing.
      RuntimeError: No deck, or a surface found more than that above its container's top, every
        such channel of the round named.
    """
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("containers are placed from the deck; this driver was given none")
    z_top = {job: containers[job].get_location_wrt(deck, "c", "c", "t").z for job in batch.indices}
    searches = self._get_stop_disc_search_windows(
      batch, overhangs, z_cavity_bottom, z_start, self.search_limit_below_cavity_bottom
    )
    found: Dict[int, List[Optional[float]]] = {job: [] for job in batch.indices}
    for _ in range(n_replicates):
      if approach_speed is not None:
        await self.move_stop_disc_to_z_positions(
          {channel: start for channel, _, _, start in searches}, speed=approach_speed
        )
      results = await asyncio.gather(
        *(
          self._clld_search(channel, end, start, search_speed=search_speed)
          if lld_modes[job] == self.LLDMode.CAPACITIVE
          else self._plld_search(channel, end, start, search_speed=search_speed)
          for channel, job, end, start in searches
        ),
        return_exceptions=True,
      )
      heights = await self.request_last_lld_z_positions()
      above_top = []
      for (channel, job, end, _), result in zip(searches, results):
        if isinstance(result, STARFirmwareError) and self._found_nothing(
          result, self.channel_id(channel)
        ):
          found[job].append(None)
          stopped = end
        elif isinstance(result, BaseException):
          raise result
        else:
          found[job].append(heights[channel])
          stopped = heights[channel] + overhangs[channel]
          # A plate seated higher than modelled holds liquid above its modelled top.
          if heights[channel] > round(z_top[job] + self.surface_limit_above_top, 1):
            above_top.append(
              f"channel {channel} in {containers[job].name}: {heights[channel]:.1f} mm, its top "
              f"is at {z_top[job]:.2f} mm"
            )
        # No post-detection move, so the stop disc stays where the search left it: the model has
        # it there, not still up at the start.
        self.update_location_by_reference_point(channel, z=round(stopped, 2))
      if above_top:
        raise RuntimeError(
          "a surface found more than a plate's seating error above the top of its container "
          "cannot be a liquid surface in this container: " + "; ".join(above_top)
        )
    return found

  async def probe_liquid_heights(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    lld_mode: Union[LLDMode, Sequence[LLDMode], None] = None,
    search_speed: float = 10.0,
    n_replicates: int = 1,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_grouping_tolerance: Optional[float] = None,
    resource_offsets: Optional[List[Coordinate]] = None,
  ) -> List[float]:
    """Find the liquid surface in each container with a channel's tip, and say how high it stands.

    Containers dealt to channels in cycles, each cycle planned into batches; the channels of a
    batch search together, cLLD or pLLD, from just above the top to the cavity bottom. Every
    channel used carries a tip; Z safety at the end unless told where to stay.

    Args:
      containers: any number; a whole plate is fine.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None,
        up to every channel.
      offsets: added to where each channel goes in its container, in mm. Planned when
        None, spreading channels that share a container.
      lld_mode: how to search, one for all or one per container. Capacitive when None.
      search_speed: in mm/s.
      n_replicates: how many times each container is searched; the heights are averaged.
      minimum_traverse_height_start: the height every low channel's lowest point is raised to
        before the first batch, in mm. Z safety when None.
      minimum_traverse_height_during: the same, between batches. Z safety when None.
      minimum_traverse_height_end: where the tips used are left, in mm. Z safety when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.

    Returns:
      How high the liquid stands above each container's cavity bottom, in mm, in the order given.
      The bottom is known, so a container in which no liquid was met stands at 0.0.

    Raises:
      ValueError: If an argument is out of range, or the lists do not match.
      RuntimeError: If a channel used carries no tip, the driver was given no deck, liquid was
        found in some rounds and not in others, or a surface was found more than 1 mm above its
        container's top.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("containers are placed from the deck; this driver was given none")
    if n_replicates < 1:
      raise ValueError(f"n_replicates must be at least 1, is {n_replicates}")
    if lld_mode is None:
      modes = [self.LLDMode.CAPACITIVE] * len(containers)
    elif isinstance(lld_mode, self.LLDMode):
      modes = [lld_mode] * len(containers)
    else:
      modes = list(lld_mode)
    if len(modes) != len(containers):
      raise ValueError(f"{len(modes)} lld modes for {len(containers)} containers")
    unsupported = [
      mode for mode in modes if mode not in (self.LLDMode.CAPACITIVE, self.LLDMode.PRESSURE)
    ]
    if unsupported:
      raise ValueError(f"a liquid search is capacitive or pressure, not {unsupported[0]}")

    channels, overhangs, batches = await self._prepare_batched(
      deck,
      containers,
      use_channels,
      offsets,
      x_grouping_tolerance,
      minimum_traverse_height_start,
      minimum_traverse_height_end,
    )
    z_cavity_bottom = [c.get_location_wrt(deck, "c", "c", "cavity_bottom").z for c in containers]
    z_top = [c.get_location_wrt(deck, "c", "c", "t").z for c in containers]
    per_batch = await self._execute_batched(
      lambda batch: self._probe_batch_liquid_heights(
        batch,
        containers,
        overhangs=overhangs,
        z_cavity_bottom=z_cavity_bottom,
        z_start=[round(top + self.search_start_clearance, 2) for top in z_top],
        lld_modes=modes,
        search_speed=search_speed,
        n_replicates=n_replicates,
      ),
      batches,
      minimum_traverse_height_during,
    )
    heights = await self._finish_batched_heights(
      per_batch, channels, containers, z_cavity_bottom, minimum_traverse_height_end, "liquid"
    )
    # The bottom is known, so a container in which no liquid was met stands at 0.0.
    return [0.0 if height is None else height for height in heights]

  async def probe_liquid_volumes(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    lld_mode: Union[LLDMode, Sequence[LLDMode], None] = None,
    search_speed: float = 10.0,
    n_replicates: int = 1,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_grouping_tolerance: Optional[float] = None,
    resource_offsets: Optional[List[Coordinate]] = None,
  ) -> List[float]:
    """Find the liquid in each container as `probe_liquid_heights` does, and say how much there is.

    Every container has to know its height-volume functions.

    Args:
      As `probe_liquid_heights`.

    Returns:
      The volume in each container, in uL, in the order given; 0.0 where no liquid was met above
      the cavity bottom.

    Raises:
      ValueError: If a container has no height-to-volume function, or as `probe_liquid_heights`.
      RuntimeError: As `probe_liquid_heights`.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    without = [c.name for c in containers if not c.supports_compute_height_volume_functions()]
    if without:
      raise ValueError(f"no height-to-volume function for {without}")
    heights = await self.probe_liquid_heights(
      containers,
      use_channels,
      offsets,
      lld_mode,
      search_speed,
      n_replicates,
      minimum_traverse_height_start=minimum_traverse_height_start,
      minimum_traverse_height_during=minimum_traverse_height_during,
      minimum_traverse_height_end=minimum_traverse_height_end,
      x_grouping_tolerance=x_grouping_tolerance,
    )
    # No liquid above the cavity bottom holds nothing, whatever range the container's data covers.
    return [
      0.0 if height <= 0.0 else container.compute_volume_from_height(height)
      for container, height in zip(containers, heights)
    ]

  @staticmethod
  async def _after(delay: float, search: Awaitable[T]) -> T:
    """Run `search` once `delay` seconds have passed, so gathered searches set off in a cascade."""
    if delay > 0:
      await asyncio.sleep(delay)
    return await search

  def _get_ztouch_starts(
    self,
    containers: Sequence[Container],
    z_cavity_bottom: Sequence[float],
    z_top: Sequence[float],
  ) -> List[float]:
    """Where each Z-touch starts, the tip bottom in mm on the deck.

    `ztouch_search_start_fraction` of the cavity depth above the cavity bottom, raised to the
    tracked liquid plus its search clearance, and no higher than the top. The top when volume
    tracking is off, or a container holding liquid has no height-volume functions.

    Args:
      containers: per job.
      z_cavity_bottom: per job, on the deck in mm.
      z_top: per job, on the deck in mm.
    """
    tracking = does_volume_tracking()
    starts = []
    for container, bottom, top in zip(containers, z_cavity_bottom, z_top):
      start = top
      if tracking:
        start = bottom + self.ztouch_search_start_fraction * (top - bottom)
        used = container.tracker.get_used_volume()
        if used > 0:
          clearance = (
            self.well_search_start_clearance
            if isinstance(container, Well)
            else self.search_start_clearance
          )
          liquid = (
            bottom + container.compute_height_from_volume(used) + clearance
            if container.supports_compute_height_volume_functions()
            else top
          )
          start = max(start, liquid)
      starts.append(round(min(start, top), 2))
    return starts

  async def _probe_batch_floors(
    self,
    batch: ChannelBatch,
    *,
    overhangs: Dict[int, float],
    z_cavity_bottom: Sequence[float],
    z_start: Sequence[float],
    search_speed: float,
    approach_speed: float,
    n_replicates: int,
  ) -> Dict[int, List[Optional[float]]]:
    """Z-touch the floor of every container of one batch, the channels in a cascade, n times.

    From `z_start` to `ztouch_search_limit_below_cavity_bottom` under the cavity bottom, on the
    stop disc. The channels go to their starts together at `approach_speed`, then set off
    `ztouch_cascade_interval` apart, lowest channel first. None where a channel reached the limit.
    They stay where they stopped; the next round approaches again.

    Args:
      batch: the channels and which container each has, by job index.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      z_cavity_bottom: per job, on the deck in mm.
      z_start: per job, the tip bottom the touch starts from, on the deck in mm.
      search_speed: in mm/s.
      approach_speed: down to the starts, in mm/s.
      n_replicates: how many rounds.

    Returns:
      The tip bottom heights touched, in mm on the deck, one list per job index; None where
      nothing was touched.

    Raises:
      STARFirmwareError: As a channel answered.
    """
    searches = self._get_stop_disc_search_windows(
      batch, overhangs, z_cavity_bottom, z_start, self.ztouch_search_limit_below_cavity_bottom
    )
    found: Dict[int, List[Optional[float]]] = {job: [] for job in batch.indices}
    for _ in range(n_replicates):
      await self.move_stop_disc_to_z_positions(
        {channel: start for channel, _, _, start in searches}, speed=approach_speed
      )
      results = await asyncio.gather(
        *(
          self._after(
            index * self.ztouch_cascade_interval,
            self._ztouch_search(channel, end, start, search_speed=search_speed),
          )
          for index, (channel, job, end, start) in enumerate(searches)
        ),
        return_exceptions=True,
      )
      await self._record_where_they_stopped("z", batch.channels)
      failed = [result for result in results if isinstance(result, BaseException)]
      if failed:
        raise failed[0]
      for (channel, job, end, _), stop_disc in zip(searches, results):
        stop_disc = cast(float, stop_disc)
        touched = stop_disc - end > self._ztouch_end_allowance
        found[job].append(round(stop_disc - overhangs[channel], 2) if touched else None)
    return found

  async def probe_z_heights_using_ztouch(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    search_speed: float = 10.0,
    n_replicates: int = 1,
    *,
    approach_speed: float = 125.0,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_grouping_tolerance: Optional[float] = None,
    resource_offsets: Optional[List[Coordinate]] = None,
  ) -> List[Optional[float]]:
    """Touch the floor of each container with a channel's tip, and say how high it is.

    Batched as `probe_liquid_heights`, the z-touch in place of the liquid search: from the top to
    `ztouch_search_limit_below_cavity_bottom` under the cavity bottom, the channels of a batch to
    their starts together at `approach_speed`, then a cascade `ztouch_cascade_interval` apart.
    Channel firmware from 2022 on.

    Args:
      containers: any number; a whole plate is fine.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None,
        up to every channel.
      offsets: added to where each channel goes in its container, in mm. Planned when
        None, spreading channels that share a container.
      search_speed: in mm/s.
      n_replicates: how many times each container is touched; the heights are averaged.
      approach_speed: down to the search starts, in mm/s.
      minimum_traverse_height_start: the height every low channel's lowest point is raised to
        before the first batch, in mm. Z safety when None.
      minimum_traverse_height_during: the same, between batches. Z safety when None.
      minimum_traverse_height_end: where the tips used are left, in mm. Z safety when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.

    Returns:
      Where each floor was touched, above the container's modelled cavity bottom, in mm, in the
      order given: 0.0 is a floor where the model has it, negative is lower. None where nothing
      was touched within reach.

    Raises:
      ValueError: If an argument is out of range, or the lists do not match.
      RuntimeError: If a channel used carries no tip or old firmware, the driver was given no
        deck, or a floor was touched in some rounds and not in others.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("containers are placed from the deck; this driver was given none")
    if n_replicates < 1:
      raise ValueError(f"n_replicates must be at least 1, is {n_replicates}")
    touching = list(use_channels or range(min(len(containers), self.num_channels)))
    for channel in touching:
      self._require_ztouch_firmware(channel)
    self._warn_ztouch_on_soft_tips(touching)
    channels, overhangs, batches = await self._prepare_batched(
      deck,
      containers,
      use_channels,
      offsets,
      x_grouping_tolerance,
      minimum_traverse_height_start,
      minimum_traverse_height_end,
    )
    z_cavity_bottom = [c.get_location_wrt(deck, "c", "c", "cavity_bottom").z for c in containers]
    z_top = [c.get_location_wrt(deck, "c", "c", "t").z for c in containers]
    z_start = self._get_ztouch_starts(containers, z_cavity_bottom, z_top)
    per_batch = await self._execute_batched(
      lambda batch: self._probe_batch_floors(
        batch,
        overhangs=overhangs,
        z_cavity_bottom=z_cavity_bottom,
        z_start=z_start,
        search_speed=search_speed,
        approach_speed=approach_speed,
        n_replicates=n_replicates,
      ),
      batches,
      minimum_traverse_height_during,
    )
    return await self._finish_batched_heights(
      per_batch, channels, containers, z_cavity_bottom, minimum_traverse_height_end, "a floor"
    )

  # TODO: _unchecked_fw_ vs tip-presence-guarded versions

  # ----------------------------------------
  # Tip handling
  # ----------------------------------------

  # -- what every tip command shares ----------------------

  def _tip_command_positions(
    self, locations: Dict[int, Coordinate]
  ) -> Tuple[List[int], List[int], List[bool]]:
    """Where each channel goes for a tip command, in the form the command carries them.

    As legacy lays them out: one entry per channel up to the last one used, a channel not taking
    part given zeros, and one trailing unused entry when fewer than every channel is listed.

    Args:
      locations: where each channel goes, on the deck in mm, keyed by channel, ascending.

    Returns:
      X and Y in tenths of a millimetre, and which channels take part.

    Raises:
      ValueError: If the channels are not ascending, a channel is not fitted, a position is out of
        reach, or two channels in the same column would sit closer than the wider of the two.
    """
    use_channels = list(locations)
    if use_channels != sorted(use_channels):
      raise ValueError(f"the channels must be ascending, are {use_channels}")

    xs: List[int] = []
    ys: List[int] = []
    pattern: List[bool] = []
    placed: Dict[int, Tuple[float, float]] = {}
    for channel, centre in locations.items():
      self._require_channel(channel)
      while channel > len(pattern):
        pattern.append(False)
        xs.append(0)
        ys.append(0)
      self._check_reachable("x", round(centre.x, 1))
      self._check_reachable("y", round(centre.y, 1))
      pattern.append(True)
      xs.append(round(centre.x * 10))
      ys.append(round(centre.y * 10))
      placed[channel] = (centre.x, centre.y)

    # Each pair taking part by itself, as legacy checks them; the channels between are placed first,
    # except around a discard's places. Distances in tenths: 9.0 mm is 9.0 mm, float or not.
    for i, (xi, yi) in placed.items():
      for j, (xj, yj) in placed.items():
        # Channels in different columns are separate moves on the device.
        apart = round(abs(yi - yj), 1)
        if i < j and round(xi, 1) == round(xj, 1) and apart < self._min_pair_spacing(i, j):
          raise ValueError(
            f"channels {i} and {j} would be {apart} mm apart in Y, closer than "
            f"{self._min_pair_spacing(i, j)} mm"
          )

    if len(pattern) < self.num_channels:
      xs.append(0)
      ys.append(0)
      pattern.append(False)
    return xs, ys, pattern

  async def _record_after_command(self, channels: Optional[Iterable[int]] = None) -> None:
    """Read back where a command left the arm and the channels, and record it.

    Args:
      channels: the channels the command moved along Z; every channel when None. Y is one read
        for all channels either way.
    """
    try:
      await self.arm.request_position()
    except Exception:
      logger.warning("could not read where the arm stopped; its model is stale")
    await self._record_where_they_stopped("y")
    await self._record_where_they_stopped("z", channels)

  # -- tip pickup ----------------------------------------------------------------------------

  async def _reread_pistons_after_tip_command(self, channels: List[int]) -> None:
    """Read the pistons a tip command moved, and forget the air the old tips held.

    A device showed `C0 TP` taking the pistons to 0 and `C0 TR` leaving them 10 uL up.
    """
    await self.dispensing_drives_request_uL_positions(channels)
    for channel in channels:
      self._held_transport_air.pop(channel, None)

  async def _unchecked_fw_pick_up_tips(
    self,
    x_positions: List[int],
    y_positions: List[int],
    tip_pattern: List[bool],
    tip_type_index: int,
    begin_tip_pick_up_process: int,
    end_tip_pick_up_process: int,
    minimum_traverse_height_start: int,
    pickup_method: TipPickupMethod,
    read_timeout: int = 120,
  ):
    """Send the pick-up as it is given, in tenths of a millimetre. `C0 TP`."""
    return await self._driver.send_command(
      module="C0",
      command="TP",
      subsystem=_FirmwareLock.CHANNELS,
      tip_pattern=tip_pattern,
      read_timeout=read_timeout,
      xp=[f"{x:05}" for x in x_positions],
      yp=[f"{y:04}" for y in y_positions],
      tm=tip_pattern,
      tt=f"{tip_type_index:02}",
      tp=f"{begin_tip_pick_up_process:04}",
      tz=f"{end_tip_pick_up_process:04}",
      th=f"{minimum_traverse_height_start:04}",
      td=pickup_method.value,
    )

  def _tip_traverse_height(
    self, tips: Sequence[Tip], minimum_traverse_height_start: Optional[float]
  ) -> float:
    """How high the channels travel through a tip command, in mm.

    The command ends with the tip bottom at that height and the stop disc an overhang above it, so
    the longest tip decides how high the drive can take them. None travels as high as it can, and
    245.0 mm is the safety height: nothing travels below it, whatever is mounted.

    Args:
      tips: what the channels carry through the command.
      minimum_traverse_height_start: the height to travel at, in mm, or None for the highest.

    Returns:
      The height, in mm.

    Raises:
      ValueError: If the height is below the safety height or above what the tip can reach.
    """
    # Traverse height also applies to tips on unselected channels.
    tips = list(tips)
    for channel in range(self.num_channels):
      mounted = self.get_mounted_tip(channel)
      if mounted is not None:
        tips.append(mounted)
    overhang = max(tip.get_size_z() - tip.fitting_depth for tip in tips)
    ceiling = round(self.configuration.z_range[1] - overhang, 2)
    if ceiling < 245.0:
      raise ValueError(
        f"a tip {overhang:.1f} mm below the stop disc reaches only {ceiling} mm, below the "
        "245.0 mm safety height"
      )
    if minimum_traverse_height_start is None:
      return ceiling
    if minimum_traverse_height_start < 245.0:
      raise ValueError(
        f"the channels travel no lower than the 245.0 mm safety height, "
        f"not {minimum_traverse_height_start}"
      )
    if minimum_traverse_height_start > ceiling:
      raise ValueError(
        f"a tip {overhang:.1f} mm below the stop disc travels no higher than {ceiling} mm, "
        f"not {minimum_traverse_height_start}"
      )
    return minimum_traverse_height_start

  async def _pick_up_tips_in_one_move(
    self,
    locations: Dict[int, Coordinate],
    tips: Dict[int, HamiltonTip],
    begin_tip_pick_up_process: Optional[float] = None,
    end_tip_pick_up_process: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    pickup_method: Optional[TipPickupMethod] = None,
  ) -> Dict[int, bool]:
    """Pick a tip up at each place given, in one `C0 TP`, and say which channels came away with one.

    Knows nothing of spots: what it is given is where on the deck each channel collects, and what
    it collects there. `pick_up_tips` is the one that plans the batches and keeps the model.

    Args:
      locations: where each channel collects, on the deck in mm, keyed by channel, ascending.
      tips: what each channel collects, keyed by channel. All of the same model.
      begin_tip_pick_up_process: where the pick-up begins, in mm. The lowest location plus the
        collar height when None.
      end_tip_pick_up_process: where it ends, in mm. The lowest location when None.
      minimum_traverse_height_start: how high the channels travel first, in mm. As high as the
        tips allow when None; never below 245.0.
      pickup_method: out of a rack or out of wash liquid. The tip's own when None.

    Returns:
      Which channels came away with a tip, keyed by channel.

    Raises:
      ValueError: If the tips do not all have the same model, or a position cannot be reached.
    """
    use_channels = list(locations)
    hamilton_tips = [tips[channel] for channel in use_channels]
    if len({tip.model for tip in hamilton_tips}) > 1:
      raise ValueError("the tips picked up together must all have the same model")

    traverse = round(self._tip_traverse_height(hamilton_tips, minimum_traverse_height_start) * 10)

    xs, ys, pattern = self._tip_command_positions(locations)
    tip_type_index = await self._driver.get_or_assign_tip_type_index(hamilton_tips[0])

    spot_z = max(location.z for location in locations.values())
    collar_height = hamilton_tips[0].collar_height
    begin = (
      round((spot_z + collar_height) * 10)
      if begin_tip_pick_up_process is None
      else round(begin_tip_pick_up_process * 10)
    )
    end = (
      round(spot_z * 10) if end_tip_pick_up_process is None else round(end_tip_pick_up_process * 10)
    )

    picked_up: Dict[int, bool] = {channel: True for channel in use_channels}
    command_error: Optional[BaseException] = None
    try:
      await self._unchecked_fw_pick_up_tips(
        x_positions=xs,
        y_positions=ys,
        tip_pattern=pattern,
        tip_type_index=tip_type_index,
        begin_tip_pick_up_process=begin,
        end_tip_pick_up_process=end,
        minimum_traverse_height_start=traverse,
        pickup_method=pickup_method or hamilton_tips[0].pickup_method,
      )
    except BaseException as failure:
      command_error = failure
      # A command can stop part way, and both the device's answers say which channels it got to:
      # the error names the ones that faulted, and the channels themselves say what they carry now.
      # The sensed answer is the better one, and a cancelled command may not let them give it.
      faulted = channels_that_faulted(failure)
      picked_up = (
        {channel: channel not in faulted for channel in use_channels}
        if faulted
        else {channel: False for channel in use_channels}
      )
      presence = await self.sense_tip_presence()
      sensed = {channel: bool(presence[channel]) for channel in use_channels}
      disagreed = [
        channel for channel in use_channels if faulted and sensed[channel] != picked_up[channel]
      ]
      if disagreed:
        logger.warning(
          "channels %s carry something other than what the error said: the error named %s as "
          "faulted, and the channels sense %s. Taking what they sense.",
          disagreed,
          sorted(faulted),
          sensed,
        )
      # Out of the rack before anything else touches the deck: a channel below the traverse
      # height, by a device read, is raised to it; one already above stays where it is.
      try:
        raises = await self._traverse_raise_targets(traverse / 10)
        if raises:
          await self.move_stop_disc_to_z_positions(raises)
      except BaseException:
        logger.warning("could not raise the channels to %.1f mm after the failure", traverse / 10)
      picked_up = sensed
      raise
    finally:
      try:
        for channel, collected in picked_up.items():
          shaft = self.shaft(channel)
          if collected and shaft is not None:
            shaft.mount_tip(tips[channel])
      except Exception:
        # What the device said is the error worth having: this one only says the model is stale.
        if command_error is None:
          raise
        logger.exception("could not record which tips the channels collected")
      await self._record_after_command()
    await self._reread_pistons_after_tip_command(use_channels)
    return picked_up

  async def pick_up_tips(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    begin_tip_pick_up_process: Optional[float] = None,
    end_tip_pick_up_process: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    pickup_method: Optional[TipPickupMethod] = None,
    x_tolerance: Optional[float] = None,
  ) -> None:
    """Pick up a tip from each spot, one channel per spot, and move each onto its channel.

    The spots may hold tips of different models: a command carries one tip type, so the spots are
    grouped by the model of tip they hold and each group is planned into its own commands. The
    commands go out in ascending X, whichever group they came from, so the arm sweeps once. Before
    each one, every channel is placed in Y by its width, so the device moves none aside itself.

    Heights as legacy's `STARBackend.pick_up_tips`: the process begins a collar's height above the
    highest spot and ends at the spot. Once the device has picked them up, each tip is taken out of
    its spot and mounted on its channel's shaft. If the command fails, the channels are asked which
    of them carry a tip, and only those tips move.

    Args:
      tip_spots: where to pick up from, one per channel.
      use_channels: which channels, 0-indexed from the back, ascending. The first
        `len(tip_spots)` when None.
      offsets: added to each spot's centre, in mm. None for none.
      begin_tip_pick_up_process: where the pick-up begins, in mm. The spot plus the collar height
        when None.
      end_tip_pick_up_process: where it ends, in mm. The spot when None.
      minimum_traverse_height_start: how high the channels travel first, in mm. As high as the
        tips allow when None; never below 245.0.
      pickup_method: out of a rack or out of wash liquid. The tip's own when None.
      x_tolerance: how far apart in X two spots may be and still go out in one command, in mm.
        None lets any two share one, as legacy sends them: the firmware works through the columns
        itself. Spots in one column too close in Y for their channels are split either way.

    Raises:
      NoTipError: If a spot holds no tip while tip tracking is on.
      HasTipError: If a channel already carries a tip.
      ValueError: If a position cannot be reached.
      RuntimeError: If the CoRe grippers hold a resource.
    """
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("tip commands are placed from the deck; this driver was given none")
    # The channels are placed before each command: a gripped plate would be squeezed or let fall.
    grippers = self.arm.core_grippers
    if grippers is not None and grippers._held_resource is not None:
      raise RuntimeError(
        f"the CoRe grippers hold {grippers._held_resource.name}; place it before a tip command"
      )
    use_channels = list(range(len(tip_spots))) if use_channels is None else list(use_channels)
    offsets = [Coordinate.zero()] * len(tip_spots) if offsets is None else list(offsets)

    if not tip_spots:
      return
    check_tip_racks_available(tip_spots, "pick up tips from")
    tips = [spot.tip_for_pickup() for spot in tip_spots]
    if not all(isinstance(tip, HamiltonTip) for tip in tips):
      raise TypeError("the STAR picks up Hamilton tips")
    hamilton_tips = cast(List[HamiltonTip], tips)
    for channel in use_channels:
      mounted = self.get_mounted_tip(channel)
      if mounted is not None:
        raise HasTipError(f"channel {channel} already carries {mounted.name}")
      if self.shaft(channel) is None:
        # Nowhere to put the tip it collects, so it would come off its spot and belong to nothing.
        # A driver given its deck only after setup has no resource for a channel until setup runs
        # again with that deck.
        raise RuntimeError(f"channel {channel} is not modelled; set the driver up with its deck")

    # One command per set of spots the channels can take at once, planned per tip model: a
    # command names one tip type, so spots holding different tips cannot share one.
    of_each_model: Dict[Optional[str], List[int]] = {}
    for index, tip in enumerate(hamilton_tips):
      of_each_model.setdefault(tip.model, []).append(index)

    # Only Y decides within a model by default: spots in one column closer than their channels may
    # stand go in separate commands. The batches are run in ascending X, wherever they came from.
    planned: List[Tuple[ChannelBatch, List[int]]] = []
    for group in of_each_model.values():
      planned += [
        (batch, group)
        for batch in plan_batches(
          use_channels=[use_channels[index] for index in group],
          containers=cast(List[Container], [tip_spots[index] for index in group]),
          # One value per channel, as `plan_batches` reads it: a pair takes the larger of its two.
          channel_spacings=[
            self._min_pair_spacing(i=channel, j=channel) for channel in range(self.num_channels)
          ],
          wrt_resource=deck,
          x_tolerance=ANY_COLUMN if x_tolerance is None else x_tolerance,
          resource_offsets=[offsets[index] for index in group],
        )
      ]
    planned.sort(key=lambda p: (p[0].x_position, min(p[1][i] for i in p[0].indices)))

    for batch, group in planned:
      indices = [group[index] for index in batch.indices]
      spots = [tip_spots[index] for index in indices]
      in_batch = list(batch.channels)
      locations = {
        channel: spot.get_location_wrt(deck, x="c", y="c", z="b") + offsets[index]
        for spot, channel, index in zip(spots, in_batch, indices)
      }
      # Every channel placed first, by its width, over the batch's first column and at the height
      # the command travels at: the command then only goes down and up.
      await self.move_to_xy_positions(
        x=min(location.x for location in locations.values()),
        ys=batch.y_positions,
        make_space=True,
        minimum_traverse_height_start=self._tip_traverse_height(
          [hamilton_tips[index] for index in indices], minimum_traverse_height_start
        ),
      )
      batch_tips = {channel: hamilton_tips[index] for channel, index in zip(in_batch, indices)}
      try:
        await self._pick_up_tips_in_one_move(
          locations,
          batch_tips,
          begin_tip_pick_up_process=begin_tip_pick_up_process,
          end_tip_pick_up_process=end_tip_pick_up_process,
          minimum_traverse_height_start=minimum_traverse_height_start,
          pickup_method=pickup_method,
        )
      finally:
        # Remembered for each channel that now carries its tip, also after a failure part way.
        for channel, spot in zip(in_batch, spots):
          tip = batch_tips[channel]
          if self.get_mounted_tip(channel) is tip:
            self._remember_pick_up(channel, tip, spot)

  # -- tip drop --------------------------------------------------

  async def _unchecked_fw_drop_tips(
    self,
    x_positions: List[int],
    y_positions: List[int],
    tip_pattern: List[bool],
    begin_tip_deposit_process: int,
    end_tip_deposit_process: int,
    minimum_traverse_height_start: int,
    minimum_traverse_height_end: int,
    discarding_method: TipDropMethod,
  ):
    """Send the drop as it is given, in tenths of a millimetre. `C0 TR`.

    With `PLACE_SHIFT` the heights are where the tip's cone ends; with `DROP`, the stop disc's.
    """
    return await self._driver.send_command(
      module="C0",
      command="TR",
      subsystem=_FirmwareLock.CHANNELS,
      tip_pattern=tip_pattern,
      read_timeout=120,
      xp=[f"{x:05}" for x in x_positions],
      yp=[f"{y:04}" for y in y_positions],
      tm=tip_pattern,
      tp=begin_tip_deposit_process,
      tz=end_tip_deposit_process,
      th=minimum_traverse_height_start,
      te=minimum_traverse_height_end,
      ti=discarding_method.value,
    )

  async def _drop_tips_in_one_move(
    self,
    locations: Dict[int, Coordinate],
    drop_method: TipDropMethod,
    begin_tip_deposit_process: Optional[float] = None,
    end_tip_deposit_process: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Dict[int, bool]:
    """Let each channel's tip go at the place given, in one `C0 TR`, and say which let go.

    Knows nothing of spots: what it is given is where on the deck each channel drops. Heights as
    legacy's `STARBackend.drop_tips`: `DROP` from the place plus the collar height down by the
    fitting depth, `PLACE_SHIFT` from 59.9 mm down to 49.9 mm above it. A tip that went is taken
    off its shaft; where it belongs afterwards is `drop_tips`' to say.

    Args:
      locations: where each channel drops, on the deck in mm, keyed by channel, ascending.
      drop_method: how to let the tips go.
      begin_tip_deposit_process: where the deposit begins, in mm.
      end_tip_deposit_process: where it ends, in mm.
      minimum_traverse_height_start: how high the channels travel first, in mm. As high as the
        tips allow when None; never below 245.0.
      minimum_traverse_height_end: where the channels are left, in mm.

    Returns:
      Which channels let their tip go, keyed by channel.

    Raises:
      NoTipError: If a channel carries no tip in the model.
    """
    use_channels = list(locations)
    tips: List[Tip] = []
    for channel in use_channels:
      tip = self.get_mounted_tip(channel)
      if tip is None:
        raise NoTipError(f"channel {channel} carries no tip")
      tips.append(tip)

    xs, ys, pattern = self._tip_command_positions(locations)
    target_z = max(location.z for location in locations.values())
    if drop_method == TipDropMethod.PLACE_SHIFT:
      # Empirical, from legacy: https://github.com/PyLabRobot/pylabrobot/pull/63
      default_begin, default_end = target_z + 59.9, target_z + 49.9
    else:
      if not all(isinstance(tip, HamiltonTip) for tip in tips):
        raise TypeError("the STAR drops Hamilton tips into tip spots")
      if len({tip.collar_height for tip in tips}) > 1:
        raise ValueError("the tips dropped together must share a collar height")
      collar_height = tips[0].collar_height
      default_begin = target_z + collar_height
      default_end = target_z + collar_height - tips[0].fitting_depth
    begin = round(
      (default_begin if begin_tip_deposit_process is None else begin_tip_deposit_process) * 10
    )
    end = round((default_end if end_tip_deposit_process is None else end_tip_deposit_process) * 10)
    traverse = round(self._tip_traverse_height(tips, minimum_traverse_height_start) * 10)
    if minimum_traverse_height_end is not None:
      # Where the channels are left, bare: no lower than the safety height, within the drive.
      if minimum_traverse_height_end < 245.0:
        raise ValueError(
          f"the channels are left no lower than the 245.0 mm safety height, "
          f"not {minimum_traverse_height_end}"
        )
      self._check_reachable("z", minimum_traverse_height_end)
    # `traverse` is already in tenths; a height given is in mm.
    z_end = (
      traverse if minimum_traverse_height_end is None else round(minimum_traverse_height_end * 10)
    )

    dropped: Dict[int, bool] = {channel: True for channel in use_channels}
    command_error: Optional[BaseException] = None
    try:
      await self._unchecked_fw_drop_tips(
        x_positions=xs,
        y_positions=ys,
        tip_pattern=pattern,
        begin_tip_deposit_process=begin,
        end_tip_deposit_process=end,
        minimum_traverse_height_start=traverse,
        minimum_traverse_height_end=z_end,
        discarding_method=drop_method,
      )
    except BaseException as failure:
      command_error = failure
      # As the pick-up takes it, from the error and then from the channels: one that still carries
      # its tip has not dropped it.
      faulted = channels_that_faulted(failure)
      dropped = (
        {channel: channel not in faulted for channel in use_channels}
        if faulted
        else {channel: False for channel in use_channels}
      )
      presence = await self.sense_tip_presence()
      sensed = {channel: not presence[channel] for channel in use_channels}
      disagreed = [
        channel for channel in use_channels if faulted and sensed[channel] != dropped[channel]
      ]
      if disagreed:
        logger.warning(
          "channels %s carry something other than what the error said: the error named %s as "
          "faulted, and the channels still carry %s. Taking what they sense.",
          disagreed,
          sorted(faulted),
          {channel: bool(presence[channel]) for channel in use_channels},
        )
      # Out of the rack before anything else touches the deck: a channel below the traverse
      # height, by a device read, is raised to it; one already above stays where it is.
      try:
        raises = await self._traverse_raise_targets(traverse / 10)
        if raises:
          await self.move_stop_disc_to_z_positions(raises)
      except BaseException:
        logger.warning("could not raise the channels to %.1f mm after the failure", traverse / 10)
      dropped = sensed
      raise
    finally:
      try:
        for channel, let_go in dropped.items():
          if let_go:
            self._release_modelled_tip(channel)
      except Exception:
        # What the device said is the error worth having: this one only says the model is stale.
        if command_error is None:
          raise
        logger.exception("could not record which tips the channels let go of")
      await self._record_after_command()
    await self._reread_pistons_after_tip_command(use_channels)
    return dropped

  async def drop_tips(
    self,
    destinations: Sequence[Union[TipSpot, Coordinate]],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    drop_method: Optional[TipDropMethod] = None,
    begin_tip_deposit_process: Optional[float] = None,
    end_tip_deposit_process: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_tolerance: Optional[float] = None,
  ) -> None:
    """Drop each channel's tip into a tip spot, or anywhere on the deck, such as the waste.

    Spots are planned into the fewest commands the channels can take at once, as `pick_up_tips`
    plans them; places given as a coordinate go in one command, as legacy sends a discard. A tip
    dropped into a spot goes into that spot in the model, one dropped anywhere else belongs to
    nothing.

    The channels may carry tips of different kinds: a `DROP` lowers them all to one height, so the
    channels are grouped by the collar height of the tip they carry and each group is planned into
    its own commands, in ascending X. A `PLACE_SHIFT` lets go from a height of its own, so a
    discard takes whatever the channels carry in one command. Before each command into spots,
    every channel is placed in Y by its width, so the device moves none aside itself.

    Args:
      destinations: where each channel's tip goes: a `TipSpot`, which receives it, or a place on
        the deck in mm.
      use_channels: which channels, 0-indexed from the back, ascending. The first
        `len(destinations)` when None.
      offsets: added to each destination, in mm. None for none.
      drop_method: `DROP` when every destination is a tip spot and `PLACE_SHIFT` otherwise, when
        None.
      begin_tip_deposit_process: where the deposit begins, in mm.
      end_tip_deposit_process: where it ends, in mm.
      minimum_traverse_height_start: how high the channels travel first, in mm. As high as the
        tips allow when None; never below 245.0.
      minimum_traverse_height_end: where the channels are left, in mm.
      x_tolerance: how far apart in X two spots may be and still go out in one command, in mm.
        None lets any two share one, as legacy sends them.

    Raises:
      NoTipError: If a channel carries no tip in the model.
      HasTipError: If a tip spot already holds a tip.
      ValueError: If two tips would go into one spot.
      RuntimeError: If the CoRe grippers hold a resource.
    """
    if not destinations:
      return
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("tip commands are placed from the deck; this driver was given none")
    # The channels are placed before each command: a gripped plate would be squeezed or let fall.
    grippers = self.arm.core_grippers
    if grippers is not None and grippers._held_resource is not None:
      raise RuntimeError(
        f"the CoRe grippers hold {grippers._held_resource.name}; place it before a tip command"
      )
    use_channels = list(range(len(destinations))) if use_channels is None else list(use_channels)
    offsets = [Coordinate.zero()] * len(destinations) if offsets is None else list(offsets)

    spots = [place for place in destinations if isinstance(place, TipSpot)]
    check_tip_racks_available(spots, "drop tips into")
    if len({id(spot) for spot in spots}) != len(spots):
      raise ValueError("each tip must go into a spot of its own")
    for spot in spots:
      if spot.tracks_tips and spot.tip is not None:
        raise HasTipError(f"{spot.name} already holds a tip")
    if drop_method is None:
      drop_method = (
        TipDropMethod.DROP if len(spots) == len(destinations) else TipDropMethod.PLACE_SHIFT
      )

    def where(index: int) -> Coordinate:
      place = destinations[index]
      corner = (
        place.get_location_wrt(deck, x="c", y="c", z="b") if isinstance(place, TipSpot) else place
      )
      return corner + offsets[index]

    # Only spots can be planned: the planner asks a resource where it is and what is in the way.
    if len(spots) == len(destinations):
      # A `DROP` lowers every tip to one height, so tips whose collars differ cannot share one
      # command. `PLACE_SHIFT` lets go from a height of its own and takes them together.
      of_each_collar: Dict[Optional[float], List[int]] = {}
      for index, channel in enumerate(use_channels):
        held_tip = self.get_mounted_tip(channel)
        collar = (
          held_tip.collar_height
          if drop_method is TipDropMethod.DROP and isinstance(held_tip, HamiltonTip)
          else None
        )
        of_each_collar.setdefault(collar, []).append(index)

      planned: List[Tuple[ChannelBatch, List[int]]] = []
      for of_one_collar in of_each_collar.values():
        planned += [
          (batch, of_one_collar)
          for batch in plan_batches(
            use_channels=[use_channels[index] for index in of_one_collar],
            containers=cast(List[Container], [spots[index] for index in of_one_collar]),
            # One value per channel, as `plan_batches` reads it: a pair takes the larger of its two.
            channel_spacings=[
              self._min_pair_spacing(i=channel, j=channel) for channel in range(self.num_channels)
            ],
            wrt_resource=deck,
            x_tolerance=ANY_COLUMN if x_tolerance is None else x_tolerance,
            resource_offsets=[offsets[index] for index in of_one_collar],
          )
        ]
      planned.sort(key=lambda p: (p[0].x_position, min(p[1][i] for i in p[0].indices)))
      groups: List[Tuple[List[int], List[int], Optional[ChannelBatch]]] = [
        ([of_one_collar[index] for index in batch.indices], list(batch.channels), batch)
        for batch, of_one_collar in planned
      ]
    else:
      groups = [(list(range(len(destinations))), use_channels, None)]

    for indices, channels_in_group, batch in groups:
      # Spots: every channel placed first, by its width. Places given as coordinates, such as a
      # discard's, are not planned, and the firmware arranges the channels around them.
      locations = {channel: where(index) for channel, index in zip(channels_in_group, indices)}
      carried = [self.get_mounted_tip(channel) for channel in channels_in_group]
      # A channel without a tip is refused by the drop itself, before anything moves.
      if batch is not None and all(tip is not None for tip in carried):
        await self.move_to_xy_positions(
          x=min(location.x for location in locations.values()),
          ys=batch.y_positions,
          make_space=True,
          minimum_traverse_height_start=self._tip_traverse_height(
            [tip for tip in carried if tip is not None], minimum_traverse_height_start
          ),
        )
      # Held now, because the command takes each tip off its shaft: what is put into the spot is
      # the tip the channel came with.
      held = {channel: self.get_mounted_tip(channel) for channel in channels_in_group}
      dropped = await self._drop_tips_in_one_move(
        locations,
        drop_method,
        begin_tip_deposit_process=begin_tip_deposit_process,
        end_tip_deposit_process=end_tip_deposit_process,
        minimum_traverse_height_start=minimum_traverse_height_start,
        minimum_traverse_height_end=minimum_traverse_height_end,
      )
      for index, channel in zip(indices, channels_in_group):
        place = destinations[index]
        tip = held[channel]
        if (
          dropped[channel] and tip is not None and isinstance(place, TipSpot) and place.tracks_tips
        ):
          place.assign_tip(tip)

  def _remember_pick_up(self, channel: int, tip: Tip, spot: TipSpot) -> None:
    """A tip may have moved between channels. Only its last pick-up counts."""
    self._tip_pick_up_spots = {k: v for k, v in self._tip_pick_up_spots.items() if v[0] is not tip}
    self._tip_pick_up_spots[channel] = (tip, spot)

  def restore_tip_origin(self, channel: int, spot: TipSpot) -> None:
    """Restore a known pick-up spot for an already modelled tip after a restart.

    This only updates the model. Supply the recorded spot, which can differ from the
    spot that made the tip. Leave the origin unknown if no such record exists.
    `return_tips` still checks that the spot is on the deck when called.

    Args:
      channel: the channel carrying the tip, 0-indexed from the back.
      spot: the spot the mounted tip was last picked up from.

    Raises:
      RuntimeError: If there is no modelled tip on the channel.
      ValueError: If the spot is off the deck or already holds another tracked tip.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"invalid channel {channel}")
    tip = self.get_mounted_tip(channel)
    if not isinstance(tip, Tip):
      raise RuntimeError(f"channel {channel} carries no modelled tip")
    if self._driver.deck is None or not spot.is_in_subtree_of(self._driver.deck):
      raise ValueError("the recorded tip spot is not on the deck")
    if spot.tracks_tips and spot.has_tip():
      raise ValueError("the recorded tip spot already holds a tip")
    self._remember_pick_up(channel, tip, spot)

  async def return_tips(self, use_channels: Optional[List[int]] = None, **kwargs) -> None:
    """Put each channel's tip back in the tip spot it was picked up from, as legacy does.

    The spot is the one the channel picked the tip up from, wherever the tip was first
    made.

    Args:
      use_channels: which channels. Of these, only those carrying a tip return one. Every channel,
        when None.
      kwargs: passed on to `drop_tips`.

    Raises:
      RuntimeError: If no channel carries a tip, or a tip was not picked up by these channels
        from a spot on the deck.
    """
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("tip commands are placed from the deck; this driver was given none")
    channels = range(self.num_channels) if use_channels is None else use_channels
    spots: List[TipSpot] = []
    carrying: List[int] = []
    for channel in sorted(channels):
      tip = self.get_mounted_tip(channel)
      if tip is None:
        continue
      spot = next((s for picked, s in self._tip_pick_up_spots.values() if picked is tip), None)
      if spot is None or not spot.is_in_subtree_of(deck):
        raise RuntimeError(
          f"channel {channel}'s tip {tip.name} was not picked up by these channels from a spot on "
          "the deck, so where to return it is not known"
        )
      spots.append(spot)
      carrying.append(channel)
    if not spots:
      raise RuntimeError("No tips have been picked up.")
    await self.drop_tips(spots, use_channels=carrying, **kwargs)

  async def discard_tips(
    self,
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    **kwargs,
  ) -> None:
    """Discard each channel's tip into the deck's waste, spread across it as legacy spreads them.

    Args:
      use_channels: which channels. Every channel the model has a tip on, when None.
      offsets: added to where each channel is spread to, in mm.
      kwargs: passed on to `drop_tips`.
    """
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("tip commands are placed from the deck; this driver was given none")
    if use_channels is None:
      use_channels = [
        channel for channel in range(self.num_channels) if self.get_mounted_tip(channel) is not None
      ]
    if not use_channels:
      return
    trash = deck.get_trash_area()
    spread = compute_channel_offsets(trash, num_channels=len(use_channels), spread="tight")
    offsets = (
      spread if offsets is None else [offset + extra for offset, extra in zip(offsets, spread)]
    )
    # The waste is a place, not a spot: each tip is let go over it and belongs to nothing after.
    over_the_waste = trash.get_location_wrt(deck, x="c", y="c", z="b")
    await self.drop_tips(
      [over_the_waste] * len(use_channels),
      use_channels=use_channels,
      offsets=offsets,
      **kwargs,
    )

  async def consolidate_tip_inventory(
    self, tip_racks: List[TipRack], use_channels: Optional[List[int]] = None
  ) -> None:
    """Move tips between partly filled racks of one tip model until they fill the fewest racks.

    Planned by `plan_tip_consolidation` from the tracked tips; full and empty racks are left.

    Args:
      tip_racks: the racks to consolidate.
      use_channels: which channels, 0-indexed from the back. Every channel when None.
    """
    batches = plan_tip_consolidation(
      tip_racks,
      num_channels=self.num_channels,
      can_pick_up_tip=lambda _channel, tip: isinstance(tip, HamiltonTip),
      use_channels=use_channels,
    )
    for batch in batches:
      await self.pick_up_tips(batch.origin_tip_spots, use_channels=batch.use_channels)
      await self.drop_tips(batch.target_tip_spots, use_channels=batch.use_channels)

  async def _require_ready_to_probe(
    self, tip_spots: Sequence[TipSpot], use_channels: Sequence[int]
  ) -> None:
    """Refuse spots the model holds no tip in, and channels holding one, before anything moves.

    A channel that already holds a tip would read as one that took the spot's: it is refused, not
    put back into a spot it never came from.
    """
    empty = [spot.name for spot in tip_spots if not spot.tracker.has_tip]
    if empty:
      raise ValueError(
        f"the model holds no tip in {empty}; only spots it holds a tip in can be probed"
      )
    sensed = await self.sense_tip_presence()
    holding = [
      channel
      for channel in use_channels
      if self.get_mounted_tip(channel) is not None or sensed[channel]
    ]
    if holding:
      raise HasTipError(f"channels {holding} hold a tip: probe with empty channels")

  async def _require_emptied(self, use_channels: Sequence[int]) -> None:
    """Refuse to end a probe with a channel still sensing a tip: one the device said met none."""
    sensed = await self.sense_tip_presence()
    holding = [channel for channel in use_channels if sensed[channel]]
    if holding:
      raise HasTipError(f"channels {holding} still sense a tip after probing")

  async def _pick_up_to_probe(
    self, tip_spots: List[TipSpot], use_channels: List[int], heights: Dict[str, Optional[float]]
  ) -> None:
    """`pick_up_tips` as the probe calls it, at the probe's traverse height."""
    await self.pick_up_tips(
      tip_spots,
      use_channels=use_channels,
      minimum_traverse_height_start=heights["minimum_traverse_height_start"],
    )

  async def _drop_to_probe(
    self, tip_spots: List[TipSpot], use_channels: List[int], heights: Dict[str, Optional[float]]
  ) -> None:
    """`drop_tips` as the probe calls it, at the probe's traverse heights."""
    await self.drop_tips(
      tip_spots,
      use_channels=use_channels,
      minimum_traverse_height_start=heights["minimum_traverse_height_start"],
      minimum_traverse_height_end=heights["minimum_traverse_height_end"],
    )

  async def probe_tip_presence_via_pickup(
    self,
    tip_spots: List[TipSpot],
    use_channels: Optional[List[int]] = None,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Dict[str, bool]:
    """Find which spots hold a tip by picking each up and putting it back, as legacy's.

    After a pick-up that fails, a channel that answers `08/75` found no tip; any other error is
    raised, and so is a channel still sensing a tip at the end. The tips taken go back into their
    own spots. Only spots the model holds a tip in can be probed; the trackers are left as the
    pick-up and the drop leave them.

    Args:
      tip_spots: the spots to probe.
      use_channels: the channel for each spot, 0-indexed from the back. The first ones when None.
      minimum_traverse_height_start: the height each pick-up and each drop travels to its spots
        at, in mm. As high as the tips allow when None; never below 245.0.
      minimum_traverse_height_end: the height each drop leaves the channels at, in mm. As high as
        the tips allow when None; never below 245.0.

    Returns:
      Each spot's name, and whether it held a tip.

    Raises:
      ValueError: If the counts differ, a channel is given twice, or the model holds no tip in a
        spot, before anything moves.
      HasTipError: If a channel to probe with holds a tip, before anything moves, or still senses
        one at the end.
    """
    tip_spots = list(tip_spots)
    use_channels = list(range(len(tip_spots))) if use_channels is None else list(use_channels)
    await self._require_ready_to_probe(tip_spots, use_channels)
    heights = {
      "minimum_traverse_height_start": minimum_traverse_height_start,
      "minimum_traverse_height_end": minimum_traverse_height_end,
    }

    found = await _probe_tip_presence_via_pickup(
      tip_spots,
      use_channels,
      pick_up_tips=functools.partial(self._pick_up_to_probe, heights=heights),
      drop_tips=functools.partial(self._drop_to_probe, heights=heights),
      missed_channels=_get_channels_that_met_no_tip,
    )
    await self._require_emptied(use_channels)
    return found

  async def probe_tip_inventory(
    self,
    tip_spots: List[TipSpot],
    use_channels: Optional[List[int]] = None,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Dict[str, bool]:
    """Probe any number of spots in any order, dealt a column at a time as `plan_tip_inventory`.

    As `probe_tip_presence_via_pickup`.

    Args:
      tip_spots: the spots to probe, in any order; the result keeps it.
      use_channels: the channels to probe with, 0-indexed from the back. Every channel when None.
      minimum_traverse_height_start: as `probe_tip_presence_via_pickup`.
      minimum_traverse_height_end: as `probe_tip_presence_via_pickup`.

    Returns:
      Each spot's name, and whether it held a tip.

    Raises:
      ValueError: If a channel is given twice, or the model holds no tip in a spot, before
        anything moves.
      HasTipError: If a channel to probe with holds a tip, before anything moves, or still senses
        one at the end.
    """
    tip_spots = list(tip_spots)
    use_channels = list(range(self.num_channels)) if use_channels is None else list(use_channels)
    await self._require_ready_to_probe(tip_spots, use_channels)
    heights = {
      "minimum_traverse_height_start": minimum_traverse_height_start,
      "minimum_traverse_height_end": minimum_traverse_height_end,
    }

    found = await _probe_tip_inventory(
      tip_spots,
      use_channels,
      pick_up_tips=functools.partial(self._pick_up_to_probe, heights=heights),
      drop_tips=functools.partial(self._drop_to_probe, heights=heights),
      missed_channels=_get_channels_that_met_no_tip,
    )
    await self._require_emptied(use_channels)
    return found

  # ----------------------------------------
  # Pressure monitoring
  # ----------------------------------------

  # -- pressure sensor -----------------------------------------------------------------------------

  async def request_channel_pressure(self, channel: int) -> int:
    """Read a channel's pressure sensor now. `Px RP`.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      The signed pressure in Pa.
    """
    self._require_channel(channel)
    resp = await self._driver.send_command(module=self.channel_id(channel), command="RP")
    return int(resp.split("rp")[-1].strip())

  async def auto_adjust_pressure_sensors(self, use_channels: List[int]) -> None:
    """Auto-adjust each channel's pressure sensor gain and offset. `Px AC`.

    The channels must be open to the air, tips off; under pressure the firmware refuses with
    error 72. Run before TADM: a sensor stuck at its floor gives flat curves.

    Args:
      use_channels: which channels, 0-indexed from the back.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    await asyncio.gather(
      *(self._driver.send_command(module=self.channel_id(c), command="AC") for c in use_channels)
    )

  async def auto_adjust_pressure_sensor(self, channel: int) -> None:
    """Deprecated, removed in January 2027; use `auto_adjust_pressure_sensors`."""
    warnings.warn(
      "`auto_adjust_pressure_sensor` is deprecated and will be removed in January 2027: replace "
      "`auto_adjust_pressure_sensor(channel)` with "
      "`auto_adjust_pressure_sensors(use_channels=[channel])`.",
      DeprecationWarning,
      stacklevel=2,
    )
    await self.auto_adjust_pressure_sensors(use_channels=[channel])

  # -- total aspiration and dispense monitoring (TADM) ---------------------------------------------

  # Index is the `gk` wire value.
  _TADM_STORAGE_LEVELS = ("none", "errors_only", "all")

  def _check_tadm_storage_level(self, tadm_monitoring: bool, tadm_storage_level: str) -> None:
    """Refuse an unknown storage level, and any but "none" without TADM monitoring."""
    if tadm_storage_level not in self._TADM_STORAGE_LEVELS:
      raise ValueError(f"tadm_storage_level must be one of {self._TADM_STORAGE_LEVELS}")
    if tadm_storage_level != "none" and not tadm_monitoring:
      raise ValueError(
        f"tadm_storage_level={tadm_storage_level!r} stores nothing without TADM monitoring"
      )

  async def set_tadm_modes(
    self,
    use_channels: List[int],
    enabled: List[bool],
  ) -> None:
    """Switch channels between TADM mode and pressure/capacitive LLD mode. `Px AF`.

    Turn on before the tip pick-up: the aspirate's pressure reference is set there. A curve is
    kept only in TADM mode, and the FIFO is readable only while the mode stays on.

    Args:
      use_channels: which channels, 0-indexed from the back.
      enabled: True for TADM mode, False for LLD mode, per channel.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    if len(enabled) != len(use_channels):
      raise ValueError(f"enabled must be one per channel, is {enabled}")
    await asyncio.gather(
      *(
        self._driver.send_command(module=self.channel_id(c), command="AF", af="1" if on else "0")
        for c, on in zip(use_channels, enabled)
      )
    )

  async def set_tadm_mode(self, channel: int, enabled: bool = True) -> None:
    """Deprecated, removed in January 2027; use `set_tadm_modes`."""
    warnings.warn(
      "`set_tadm_mode` is deprecated and will be removed in January 2027: replace "
      "`set_tadm_mode(channel, enabled)` with "
      "`set_tadm_modes(use_channels=[channel], enabled=[enabled])`.",
      DeprecationWarning,
      stacklevel=2,
    )
    await self.set_tadm_modes(use_channels=[channel], enabled=[enabled])

  async def request_tadm_modes(self, use_channels: List[int]) -> List[bool]:
    """Whether each channel is in TADM mode. `Px QF`.

    Args:
      use_channels: which channels, 0-indexed from the back.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    replies = await asyncio.gather(
      *(self._driver.send_command(module=self.channel_id(c), command="QF") for c in use_channels)
    )
    return ["qf1" in reply for reply in replies]

  async def request_tadm_mode(self, channel: int) -> bool:
    """Deprecated, removed in January 2027; use `request_tadm_modes`."""
    warnings.warn(
      "`request_tadm_mode` is deprecated and will be removed in January 2027: replace "
      "`request_tadm_mode(channel)` with `request_tadm_modes(use_channels=[channel])[0]`.",
      DeprecationWarning,
      stacklevel=2,
    )
    return (await self.request_tadm_modes(use_channels=[channel]))[0]

  async def clear_tadm_fifos(self, use_channels: List[int]) -> None:
    """Empty each channel's TADM curve FIFO. `Px AN`.

    The FIFO gives its oldest curve first: clear it before the first stroke.

    Args:
      use_channels: which channels, 0-indexed from the back.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    await asyncio.gather(
      *(self._driver.send_command(module=self.channel_id(c), command="AN") for c in use_channels)
    )

  async def clear_tadm_fifo(self, channel: int) -> None:
    """Deprecated, removed in January 2027; use `clear_tadm_fifos`."""
    warnings.warn(
      "`clear_tadm_fifo` is deprecated and will be removed in January 2027: replace "
      "`clear_tadm_fifo(channel)` with `clear_tadm_fifos(use_channels=[channel])`.",
      DeprecationWarning,
      stacklevel=2,
    )
    await self.clear_tadm_fifos(use_channels=[channel])

  async def reset_tadm_limit_curves(
    self,
    use_channels: Union[List[int], int, None] = None,
    channel: Optional[int] = None,
  ) -> None:
    """Erase each channel's limit-curve bank and load the default curve at index 0. `Px AQ`.

    TADM monitoring fails with an invalid-index error until the default is loaded.

    Args:
      use_channels: which channels, 0-indexed from the back. A single int is deprecated, removed
        in January 2027.
      channel: deprecated, removed in January 2027; use `use_channels`.
    """
    if isinstance(use_channels, list) and channel is not None:
      raise ValueError("give use_channels or the deprecated channel, not both")
    if isinstance(use_channels, int) or channel is not None:
      one = use_channels if isinstance(use_channels, int) else cast(int, channel)
      warnings.warn(
        "`reset_tadm_limit_curves` with one channel is deprecated and will be removed in January "
        f"2027: replace `reset_tadm_limit_curves({one})` with "
        f"`reset_tadm_limit_curves(use_channels=[{one}])`.",
        DeprecationWarning,
        stacklevel=2,
      )
      use_channels = [one]
    if not use_channels:
      raise ValueError("use_channels must name at least one channel")
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    await asyncio.gather(
      *(self._driver.send_command(module=self.channel_id(c), command="AQ") for c in use_channels)
    )

  async def set_tadm_limit_curves(
    self,
    use_channels: List[int],
    name: str,
    sample_indices: List[int],
    lower_pressures: List[float],
    upper_pressures: List[float],
  ) -> List[int]:
    """Write a named limit curve into each channel's bank. `Px AG`, `Px AR`, `Px QQ`.

    With `tadm_monitoring`, a pressure outside the band aborts the aspirate or dispense: error 82
    below it, 83 above it. `reset_tadm_limit_curves` erases the bank.

    Args:
      use_channels: which channels, 0-indexed from the back.
      name: the curve's name in the bank: up to 36 capital letters and digits, padded with "0"
        to 36, so "AB" and "AB00" are the same name. Writing a name already stored is untested.
      sample_indices: the curve sample of each band point, 0 to 4999, rising; 1 to 2999 points.
      lower_pressures: the band's lower edge at each point, in Pa, -9999 to 9999. Rounded to
        whole Pa.
      upper_pressures: the band's upper edge at each point, in Pa, not below the lower. Rounded
        to whole Pa.

    Returns:
      Each channel's index of the curve, for `limit_curve_indices`.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    if re.fullmatch(r"[A-Z0-9]{1,36}", name) is None:
      raise ValueError(f"name must be 1 to 36 capital letters and digits, is {name!r}")
    n = len(sample_indices)
    if not 1 <= n <= 2999 or len(lower_pressures) != n or len(upper_pressures) != n:
      raise ValueError("sample_indices and both pressure lists must be equally long, 1 to 2999")
    if any(not 0 <= i <= 4999 for i in sample_indices) or any(
      a >= b for a, b in zip(sample_indices, sample_indices[1:])
    ):
      raise ValueError(f"sample_indices must rise within [0, 4999], is {sample_indices}")
    lower = [round(p) for p in lower_pressures]
    upper = [round(p) for p in upper_pressures]
    if any(not -9999 <= p <= 9999 for p in lower + upper):
      raise ValueError("pressures must be within [-9999, 9999] Pa")
    if any(low > high for low, high in zip(lower, upper)):
      raise ValueError("each lower pressure must not be above its upper pressure")
    curve_name = name.ljust(36, "0")
    pairs_per_write = 18  # `gr` holds at most 250 characters

    async def write(channel: int) -> int:
      module = self.channel_id(channel)
      await self._driver.send_command(
        module=module, command="AG", gd=curve_name, gb=f"{n:04}", gc=f"{n:04}"
      )
      for edge, pressures in (("0", lower), ("1", upper)):
        for start in range(0, n, pairs_per_write):
          gr = " ".join(
            f"{sample_indices[j]:04} {pressures[j]:+05}"
            for j in range(start, min(start + pairs_per_write, n))
          )
          await self._driver.send_command(
            module=module, command="AR", gd=curve_name, ga=edge, ll=f"{start:04}", gr=gr
          )
      resp = await self._driver.send_command(module=module, command="QQ", gd=curve_name)
      return int(resp.split("qq")[-1].split()[2])

    return list(await asyncio.gather(*(write(c) for c in use_channels)))

  async def start_tadm_monitoring(
    self,
    use_channels: Union[List[int], int, None] = None,
    *,
    tadm_monitoring: bool = True,
    tadm_storage_level: Literal["none", "errors_only", "all"] = "all",
    limit_curve_indices: Optional[List[int]] = None,
    measurement_ids: Optional[List[str]] = None,
    channel: Optional[int] = None,
    enforce_limit_curve_control: Optional[bool] = None,
    storage_level: Optional[Literal["none", "errors_only", "all"]] = None,
    limit_curve_index: Optional[int] = None,
    measurement_id: Optional[str] = None,
  ) -> None:
    """Monitor every aspirate and dispense on each channel until `stop_tadm_monitoring`. `Px BG`.

    Needs TADM mode on and a limit curve loaded.

    Args:
      use_channels: which channels, 0-indexed from the back. A single int is deprecated, removed
        in January 2027.
      tadm_monitoring: TADM on (`gj`): the pressure is measured and checked against
        `limit_curve_indices`. Nothing is stored with it off.
      tadm_storage_level: which curves the FIFO keeps (`gk`).
      limit_curve_indices: the limit curve each channel is checked against, 0 to 999 (`gi`). 0,
        the default curve, never trips. 0 when None.
      measurement_ids: a 4-character label stamped on each channel's curves (`nr`). Omitted when
        None.
      channel: deprecated, removed in January 2027; use `use_channels`.
      enforce_limit_curve_control: deprecated, removed in January 2027; use `tadm_monitoring`.
      storage_level: deprecated, removed in January 2027; use `tadm_storage_level`.
      limit_curve_index: deprecated, removed in January 2027; use `limit_curve_indices`.
      measurement_id: deprecated, removed in January 2027; use `measurement_ids`.
    """
    if isinstance(use_channels, list) and channel is not None:
      raise ValueError("give use_channels or the deprecated channel, not both")
    old = {
      "channel": channel if channel is not None else use_channels,
      "enforce_limit_curve_control": enforce_limit_curve_control,
      "storage_level": storage_level,
      "limit_curve_index": limit_curve_index,
      "measurement_id": measurement_id,
    }
    if isinstance(use_channels, int) or any(
      v is not None for k, v in old.items() if k != "channel"
    ):
      one = cast(int, old["channel"])
      warnings.warn(
        "`start_tadm_monitoring(channel, enforce_limit_curve_control=..., storage_level=..., "
        "limit_curve_index=..., measurement_id=...)` is deprecated and will be removed in January "
        "2027: replace it with `start_tadm_monitoring(use_channels=[channel], "
        "tadm_monitoring=..., tadm_storage_level=..., limit_curve_indices=[...], "
        "measurement_ids=[...])`.",
        DeprecationWarning,
        stacklevel=2,
      )
      if not isinstance(use_channels, list):
        use_channels = [one]
      if enforce_limit_curve_control is not None:
        tadm_monitoring = enforce_limit_curve_control
      if storage_level is not None:
        tadm_storage_level = storage_level
      if limit_curve_index is not None:
        limit_curve_indices = [limit_curve_index] * len(use_channels)
      if measurement_id is not None:
        measurement_ids = [measurement_id] * len(use_channels)
    elif channel is not None:
      warnings.warn(
        "`start_tadm_monitoring(channel=...)` is deprecated and will be removed in January 2027: "
        "replace `channel=c` with `use_channels=[c]`.",
        DeprecationWarning,
        stacklevel=2,
      )
      use_channels = [channel]
    if not use_channels:
      raise ValueError("use_channels must name at least one channel")
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    self._check_tadm_storage_level(
      tadm_monitoring=tadm_monitoring, tadm_storage_level=tadm_storage_level
    )
    indices = limit_curve_indices if limit_curve_indices is not None else [0] * len(use_channels)
    if len(indices) != len(use_channels):
      raise ValueError(f"limit_curve_indices must be one per channel, is {indices}")
    if any(not 0 <= i <= 999 for i in indices):
      raise ValueError(f"limit_curve_indices must be in [0, 999], is {indices}")
    if measurement_ids is not None and (
      len(measurement_ids) != len(use_channels) or any(len(m) != 4 for m in measurement_ids)
    ):
      raise ValueError(
        f"measurement_ids must be 4 characters, one per channel, is {measurement_ids}"
      )

    async def start(k: int, c: int) -> None:
      fields: Dict[str, Any] = {
        "gi": f"{indices[k]:03}",
        "gj": "1" if tadm_monitoring else "0",
        "gk": str(self._TADM_STORAGE_LEVELS.index(tadm_storage_level)),
      }
      if measurement_ids is not None:
        fields["nr"] = measurement_ids[k]
      await self._driver.send_command(module=self.channel_id(c), command="BG", **fields)

    await asyncio.gather(*(start(k, c) for k, c in enumerate(use_channels)))

  async def stop_tadm_monitoring(
    self,
    use_channels: Union[List[int], int, None] = None,
    channel: Optional[int] = None,
  ) -> None:
    """End the monitoring `start_tadm_monitoring` began on each channel. `Px BH`.

    Args:
      use_channels: which channels, 0-indexed from the back. A single int is deprecated, removed
        in January 2027.
      channel: deprecated, removed in January 2027; use `use_channels`.
    """
    if isinstance(use_channels, list) and channel is not None:
      raise ValueError("give use_channels or the deprecated channel, not both")
    if isinstance(use_channels, int) or channel is not None:
      one = use_channels if isinstance(use_channels, int) else cast(int, channel)
      warnings.warn(
        "`stop_tadm_monitoring` with one channel is deprecated and will be removed in January "
        f"2027: replace `stop_tadm_monitoring({one})` with "
        f"`stop_tadm_monitoring(use_channels=[{one}])`.",
        DeprecationWarning,
        stacklevel=2,
      )
      use_channels = [one]
    if not use_channels:
      raise ValueError("use_channels must name at least one channel")
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    await asyncio.gather(
      *(self._driver.send_command(module=self.channel_id(c), command="BH") for c in use_channels)
    )

  async def _advance_tadm_fifo(self, channel: int) -> bool:
    """Move the FIFO pointer to the next stored curve; whether there is one. `Px QM`."""
    resp = await self._driver.send_command(module=self.channel_id(channel), command="QM")
    return "qm1" in resp

  async def _request_tadm_curve_parameters(
    self, channel: int
  ) -> Tuple[int, Literal["aspirate", "dispense", "other"], bool, str]:
    """Point count, operation, error flag and label of the curve at the pointer. `Px QL`."""
    resp = await self._driver.send_command(module=self.channel_id(channel), command="QL")
    match = re.search(r"ql([\d ]+?)nr(.*?)gd", resp)
    if match is None:
      raise ValueError(f"could not parse QL reply: {resp!r}")
    fields = match.group(1).split()
    operation: Literal["aspirate", "dispense", "other"] = (
      "aspirate" if int(fields[1]) == 0 else "dispense" if int(fields[1]) == 1 else "other"
    )
    return int(fields[0]), operation, int(fields[2]) != 0, match.group(2).strip()

  async def _request_tadm_curve_data(self, channel: int, start: int, count: int) -> List[int]:
    """`count` signed pressures in Pa from index `start` of the curve at the pointer. `Px QN`."""
    resp = await self._driver.send_command(
      module=self.channel_id(channel), command="QN", li=f"{start:04}", ln=f"{count:02}"
    )
    return [int(value) for value in resp.split("qn")[-1].split()]

  async def read_tadm_curves(
    self, use_channels: List[int], points_per_read: int = 50
  ) -> List[Optional[TADMCurve]]:
    """Read the next recorded curve from each channel's TADM FIFO.

    Args:
      use_channels: which channels, 0-indexed from the back.
      points_per_read: pressures per `QN` request, 1 to 50.

    Returns:
      Each channel's curve, or None where its FIFO is empty.
    """
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must not repeat a channel, is {use_channels}")
    for c in use_channels:
      self._require_channel(c)
    if not 1 <= points_per_read <= 50:
      raise ValueError(f"points_per_read must be in [1, 50], is {points_per_read}")

    async def read(channel: int) -> Optional[TADMCurve]:
      if not await self._advance_tadm_fifo(channel):
        return None
      n_points, operation, had_error, measurement_id = await self._request_tadm_curve_parameters(
        channel
      )
      pressures: List[int] = []
      while len(pressures) < n_points:
        count = min(points_per_read, n_points - len(pressures))
        values = await self._request_tadm_curve_data(channel, len(pressures), count)
        if not values:  # an empty reply would otherwise loop forever
          break
        pressures.extend(values)
      return TADMCurve(measurement_id, operation, had_error, pressures)

    return list(await asyncio.gather(*(read(c) for c in use_channels)))

  async def read_tadm_curve(self, channel: int, points_per_read: int = 50) -> Optional[TADMCurve]:
    """Deprecated, removed in January 2027; use `read_tadm_curves`."""
    warnings.warn(
      "`read_tadm_curve` is deprecated and will be removed in January 2027: replace "
      "`read_tadm_curve(channel)` with `read_tadm_curves(use_channels=[channel])[0]`.",
      DeprecationWarning,
      stacklevel=2,
    )
    return (await self.read_tadm_curves(use_channels=[channel], points_per_read=points_per_read))[0]

  # ----------------------------------------
  # Liquid handling
  # ----------------------------------------

  # -- what aspirating and dispensing share --------------------------------------------------------

  def _get_channel_of_each_container(self, n: int, use_channels: Optional[List[int]]) -> List[int]:
    """The channel each of `n` containers is dealt to, in cycles, as `_prepare_batched` deals them.

    Args:
      n: how many containers.
      use_channels: which channels, 0-indexed from the back. The first `n` when None.

    Raises:
      ValueError: A channel this device does not have.
    """
    dealt = use_channels or list(range(min(n, self.num_channels)))
    for channel in dealt:
      self._require_channel(channel)
    return [dealt[job % len(dealt)] for job in range(n)]

  async def _check_channels_before_pipetting(
    self, channel_of: Sequence[int], touched: Sequence[int], pipetting: str
  ) -> Tuple[List[int], List[HamiltonTip]]:
    """What the channels carry, their pistons read, and the Z-touch checks, before anything moves.

    Args:
      channel_of: the channel of each container, per job.
      touched: the jobs on Z touch.
      pipetting: "an aspiration" or "a dispense", for the refusals.

    Returns:
      Per channel, 1 where a tip is sensed; and per job, its tip as the model has it.

    Raises:
      RuntimeError: A channel without a tip, sensed or modelled, or without the Z-touch firmware.
      TypeError: A tip that is not a Hamilton tip.
    """
    presence = await self.sense_tip_presence()
    bare = sorted({channel for channel in channel_of if not presence[channel]})
    if bare:
      raise RuntimeError(f"channels {bare} carry no tip; {pipetting} needs one on each")
    # Where the pistons stand, read once; each batch's command moves the model on from there.
    await self.dispensing_drives_request_uL_positions(sorted(set(channel_of)))
    for job in touched:
      self._require_ztouch_firmware(channel_of[job])
    self._warn_ztouch_on_soft_tips(channel_of[job] for job in touched)
    tips: List[HamiltonTip] = []
    for channel in channel_of:
      tip = self.get_mounted_tip(channel)
      if tip is None:
        raise RuntimeError(f"channel {channel} is not modelled with a tip; {pipetting} needs one")
      if not isinstance(tip, HamiltonTip):
        raise TypeError(f"channel {channel} carries {tip.name}, not a Hamilton tip")
      tips.append(tip)
    return presence, tips

  def _get_pipetting_heights(
    self,
    deck: Resource,
    containers: Sequence[Container],
    resource_offsets: Optional[List[Coordinate]],
    given_floors: Optional[Sequence[float]],
    liquid_heights: Sequence[Optional[float]],
    lld_modes: Sequence[LLDMode],
    searched: Sequence[int],
    immersion_depths: Optional[Sequence[float]],
  ) -> Tuple[List[float], List[float], List[float], List[float], List[float]]:
    """The liquid_heights per container on the deck, in mm, before any search moves them.

    Args:
      deck: what the containers are placed on.
      containers: per job.
      resource_offsets: per job, its z added to every height; None for none.
      given_floors: per job, the floor the caller wants sent; None for the cavity bottoms.
      liquid_heights: per job, where an OFF command goes above the cavity bottom; None for the
        bottom.
      lld_modes: per job.
      searched: the jobs whose liquid a search finds.
      immersion_depths: per job, in mm; None for the default.

    Returns:
      The cavity bottoms, the floors sent, the tops, the search starts, and the surfaces.

    Raises:
      ValueError: A height given for a job whose LLD mode finds the surface, or a floor given over
        an OFF surface.
      RuntimeError: A searched container without height-volume functions.
    """
    n = len(containers)
    dz = [0.0] * n if resource_offsets is None else [offset.z for offset in resource_offsets]
    floors = [
      round(c.get_location_wrt(deck, "c", "c", "cavity_bottom").z + z, 2)
      for c, z in zip(containers, dz)
    ]
    # The floor sent is the caller's when given; the heights are still measured from the cavity
    # bottom, since the liquid stands on that. Rounded as the surfaces are, so a start at the floor
    # is never sent under it.
    sent_floors = [round(floor, 2) for floor in (floors if given_floors is None else given_floors)]
    tops = [c.get_location_wrt(deck, "c", "c", "t").z + z for c, z in zip(containers, dz)]
    searches = [
      round(
        top
        + (
          self.well_search_start_clearance if isinstance(c, Well) else self.search_start_clearance
        ),
        2,
      )
      for c, top in zip(containers, tops)
    ]
    tops = [round(top, 2) for top in tops]
    # OFF goes where the caller says, the cavity bottom by default; a search finds its surface.
    told = [
      job
      for job in range(n)
      if liquid_heights[job] is not None and lld_modes[job] != self.LLDMode.OFF
    ]
    if told:
      raise ValueError(
        f"liquid_heights given for {[containers[job].name for job in told]}, whose LLD mode finds "
        "the surface itself; give None there"
      )
    surfaces = [round(floors[job] + (liquid_heights[job] or 0.0), 2) for job in range(n)]
    # Under OFF the surface is known: a floor given over it is refused before anything moves, unless
    # a negative immersion depth holds the tip there.
    for job, surface in enumerate(surfaces):
      if given_floors is None or lld_modes[job] != self.LLDMode.OFF:
        continue
      depth = 0.0 if immersion_depths is None else immersion_depths[job]
      if sent_floors[job] > max(surface, round(surface - depth, 2)):
        raise ValueError(
          f"the minimum height of {sent_floors[job]:.2f} mm holds the tip over the surface in "
          f"{containers[job].name} at {surface:.2f} mm"
        )
    # What a search finds becomes a volume by the container's own functions: refused here, before
    # anything moves, not at the batch that would need them.
    lacking = [
      containers[job].name
      for job in searched
      if not containers[job].supports_compute_height_volume_functions()
    ]
    if lacking:
      raise RuntimeError(
        f"{lacking} have no height-volume functions, so what a search finds in them cannot become "
        "a volume. Generate a height_volume_data dictionary for each and consider contributing "
        "it back to PyLabRobot :)"
      )
    return floors, sent_floors, tops, searches, surfaces

  def _get_immersed_starts(
    self,
    containers: Sequence[Container],
    jobs: Sequence[int],
    surfaced: Sequence[int],
    touched: Sequence[int],
    surfaces: Sequence[float],
    sent_floors: Sequence[float],
    immersion_depths: Optional[Sequence[float]],
    followings: Sequence[float],
  ) -> Tuple[List[float], List[float], List[float]]:
    """Where each tip of a batch starts its stroke, the immersion depth sent for it, and how far it
    follows the surface down: an immersion takes neither under the floor sent, with a warning.

    The firmware immerses only after a search of its own, and the driver sends its commands with
    the firmware's LLD off: a tip starts its immersion depth under its surface instead, and is
    sent 0. ZTOUCH starts on the floor it found: a depth given is ignored, with a warning.

    Args:
      containers: per job.
      jobs: the batch's jobs.
      surfaced: the jobs with liquid under the surface: found, or an OFF liquid height over 0.
      touched: the jobs whose floor ZTOUCH found.
      surfaces: per job, in mm on the deck.
      sent_floors: per job, the floor sent, in mm on the deck.
      immersion_depths: per job, in mm; None for `default_immersion_depth` where surfaced,
        else 0.0.
      followings: per job of the batch, how far the tip is to follow the surface down, in mm.

    Returns:
      Per job of the batch, the start height in mm on the deck, the immersion depth sent, and the
      following in mm.
    """
    starts: List[float] = []
    capped: List[float] = []
    for job, asked in zip(jobs, followings):
      given = None if immersion_depths is None else immersion_depths[job]
      if job in touched:
        if given is not None:
          logger.warning(
            "ZTOUCH and an immersion depth cannot be executed together: the immersion depth of "
            "%.2f mm in %s is ignored",
            given,
            containers[job].name,
          )
        depth = 0.0
      elif given is None:
        depth = self.default_immersion_depth if job in surfaced else 0.0
      else:
        depth = given
      surface, floor = surfaces[job], sent_floors[job]
      wanted = round(surface - depth, 2)
      start = max(wanted, floor) if job in surfaced or depth else wanted
      following = asked
      if depth:
        following = max(min(asked, int((start - floor) * 10 + 1e-9) / 10), 0.0)
      if start > wanted or following < asked - 1e-9:
        logger.warning(
          "the tip in %s is capped at %.2f mm: immersion depth %.2f -> %.2f mm, surface "
          "following %.1f -> %.1f mm",
          containers[job].name,
          floor,
          depth,
          surface - start,
          asked,
          following,
        )
      starts.append(start)
      capped.append(following)
    return starts, [0.0] * len(starts), capped

  async def _move_searched_tips_to_starts(
    self,
    channels: Sequence[int],
    jobs: Sequence[int],
    searched: Sequence[int],
    surfaces: Sequence[float],
    starts: Sequence[float],
    overhangs: Dict[int, float],
    speeds: Sequence[float],
  ) -> None:
    """Take each searched tip from the surface it found to where its stroke starts (`Px ZA`),
    together, at the slowest of their speeds.

    Args:
      channels: the batch's channels, in the order of `jobs`.
      jobs: the batch's jobs.
      searched: the jobs whose liquid the driver found.
      surfaces: per job, in mm on the deck.
      starts: per job of the batch, the tip bottom's start in mm on the deck.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      speeds: per job of the batch, in mm/s.
    """
    moving = [i for i, job in enumerate(jobs) if job in searched and starts[i] != surfaces[job]]
    speed = min((speeds[i] for i in moving), default=0.0)
    zs = {
      channel: round(start + overhangs[channel], 2)
      for channel, job, start in zip(channels, jobs, starts)
      if job in searched and start != surfaces[job]
    }
    if zs:
      # A `Px ZA` keeps its speed as the drive's: the defaults go back once the tips are in.
      async with self._temporary_z_drive_profile(speed=speed, channels=list(zs)):
        await self.move_stop_disc_to_z_positions(zs, speed=speed)

  async def _touch_floors_of_batch(
    self,
    batch: ChannelBatch,
    *,
    touched: Sequence[int],
    containers: Sequence[Container],
    overhangs: Dict[int, float],
    z_cavity_bottom: Sequence[float],
    z_top: Sequence[float],
    search_speed: float,
    approach_speed: float,
    surfaces: List[float],
    sent_floors: List[float],
    given_floors: Optional[Sequence[float]],
  ) -> None:
    """Z-touch the z_cavity_bottom under the batch's touched jobs, and put them into the model.

    Args:
      batch: the channels and which container each has, by job index.
      touched: the jobs on Z touch.
      containers: per job.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      z_cavity_bottom: per job, on the deck in mm.
      z_top: per job, on the deck in mm.
      search_speed: in mm/s.
      approach_speed: down to the tops, in mm/s.
      surfaces: per job, on the deck in mm; written with the floor touched.
      sent_floors: per job, on the deck in mm; written with the floor touched unless the caller
        gave one.
      given_floors: the floors the caller gave, per job; None when none.

    Raises:
      RuntimeError: A floor not met.
    """
    pairs = [(ch, job) for ch, job in zip(batch.channels, batch.indices) if job in touched]
    if not pairs:
      return
    subset = dataclasses.replace(
      batch, channels=[ch for ch, _ in pairs], indices=[job for _, job in pairs]
    )
    found = await self._probe_batch_floors(
      subset,
      overhangs=overhangs,
      z_cavity_bottom=z_cavity_bottom,
      z_start=self._get_ztouch_starts(containers, z_cavity_bottom, z_top),
      search_speed=search_speed,
      approach_speed=approach_speed,
      n_replicates=1,
    )
    for channel, job in pairs:
      height = found[job][0]
      if height is None:
        raise RuntimeError(
          f"channel {channel} met no floor in {containers[job].name} down to "
          f"{self.ztouch_search_limit_below_cavity_bottom} mm under its modelled cavity bottom"
        )
      logger.debug(
        "channel %d touched the floor of %s at %.2f mm, the model has it at %.2f mm",
        channel,
        containers[job].name,
        height,
        z_cavity_bottom[job],
      )
      surfaces[job] = height
      if given_floors is None:
        sent_floors[job] = height

  async def _search_liquid_of_batch(
    self,
    batch: ChannelBatch,
    *,
    searched: Sequence[int],
    containers: Sequence[Container],
    overhangs: Dict[int, float],
    z_cavity_bottom: Sequence[float],
    z_start: Sequence[float],
    lld_modes: Sequence[LLDMode],
    search_speed: float,
    approach_speed: float,
    surfaces: List[float],
    sent_floors: List[float],
    given_floors: Optional[Sequence[float]],
    tracking: bool,
  ) -> None:
    """Search for the liquid under the batch's searched jobs, and put what is found into the model.

    Args:
      batch: the channels and which container each has, by job index.
      searched: the jobs whose liquid a search finds.
      containers: per job.
      overhangs: each channel's tip overhang in mm, keyed by channel.
      z_cavity_bottom: per job, on the deck in mm.
      z_start: per job, tip bottom height the search starts from, on the deck in mm.
      lld_modes: per job, capacitive or pressure.
      search_speed: in mm/s.
      approach_speed: down to the starts, in mm/s.
      surfaces: per job, on the deck in mm; written with the surface found.
      sent_floors: per job, on the deck in mm; written with a surface found below the modelled
        cavity bottom, unless the caller gave a floor.
      given_floors: the floors the caller gave, per job; None when none.
      tracking: whether volumes are tracked; the container's tracker then takes the measured
        volume, warning when 20 % off.

    Raises:
      RuntimeError: No liquid found, or a surface found more than 1 mm above its container's top.
    """
    pairs = [(ch, job) for ch, job in zip(batch.channels, batch.indices) if job in searched]
    if not pairs:
      return
    subset = dataclasses.replace(
      batch, channels=[ch for ch, _ in pairs], indices=[job for _, job in pairs]
    )
    found = await self._probe_batch_liquid_heights(
      subset,
      containers,
      overhangs=overhangs,
      z_cavity_bottom=z_cavity_bottom,
      z_start=z_start,
      lld_modes=lld_modes,
      search_speed=search_speed,
      n_replicates=1,
      approach_speed=approach_speed,
    )
    for channel, job in pairs:
      height = found[job][0]
      if height is None:
        raise RuntimeError(f"channel {channel} found no liquid in {containers[job].name}")
      surfaces[job] = height
      above_bottom = round(height - z_cavity_bottom[job], 2)
      if above_bottom < 0:
        # The plate sits lower than the model: the floor sent follows the surface found, or the
        # firmware would hold the tip above it.
        if given_floors is None:
          sent_floors[job] = height
        logger.warning(
          "channel %d found the liquid of %s %.2f mm below its modelled cavity bottom; the floor "
          "sent is the surface found",
          channel,
          containers[job].name,
          -above_bottom,
        )
        continue
      try:
        measured = containers[job].compute_volume_from_height(above_bottom)
      except ValueError:
        # A plate seated off the model, or a fill past the data: the surface found still counts.
        logger.warning(
          "channel %d found the liquid of %s %.2f mm above its modelled cavity bottom, outside "
          "its height-volume data; the model keeps %.1f uL",
          channel,
          containers[job].name,
          above_bottom,
          containers[job].tracker.get_used_volume(),
        )
        continue
      if tracking:
        expected = containers[job].tracker.get_used_volume()
        # A measurement stacks the sensor, the 0.1 mm of the read, the well's model and where
        # the plate really sits, so it is only ever off by so much before it is worth a word.
        if abs(measured - expected) > 0.2 * expected:
          logger.warning(
            "channel %d measured %.1f uL in %s where the model had %.1f uL",
            channel,
            measured,
            containers[job].name,
            expected,
          )
        containers[job].tracker.set_volume(measured)

  async def _pipette_batch(
    self,
    batch: ChannelBatch,
    search: Callable[[ChannelBatch], Awaitable[None]],
    send: Callable[[ChannelBatch], Awaitable[None]],
    containers: Sequence[Container],
    liquid: Sequence[float],
    *,
    givers: Sequence[VolumeTracker],
    takers: Sequence[VolumeTracker],
    shortfall_expected: Sequence[int],
    air_before_liquid: Sequence[float],
    piston_sign: int,
    piston_after: Callable[[float, int], float],
    tracking: bool,
    held_less_message: str,
    moved_before_failure_message: str,
  ) -> None:
    """Run one batch: its search, the booking on the trackers, its command, and the piston model.

    The givers book before the device moves the liquid; a giver holding less gives what it holds,
    the rest is air. Committed as the command succeeds; rolled back on its failure, with a read of
    the pistons to book what did move.

    Args:
      batch: the channels and which container each has, by job index.
      search: puts the batch's tips where they search or touch, and the model with them.
      send: the batch's command, from the heights as they stand.
      containers: per job.
      liquid: per job, what is asked, in uL.
      givers: per job, the tracker the liquid leaves.
      takers: per job, the tracker it enters.
      shortfall_expected: the jobs whose giver holding less than asked is an info line, not a
        warning.
      air_before_liquid: per job, the air the piston moves before the liquid, in uL.
      piston_sign: 1 where the command moves the piston up its travel, -1 where down it.
      piston_after: where a channel's piston stands after the command, from where it stood and
        the job.
      tracking: whether volumes are tracked.
      held_less_message: the log line for a giver holding less than asked: channel, volume
        asked, container, what it holds.
      moved_before_failure_message: the log line for what a failed command still moved: channel,
        volume, container.
    """
    jobs = batch.indices
    await search(batch)
    moves: List[float] = []
    trackers: List[VolumeTracker] = []
    try:
      if tracking:
        for channel, job in zip(batch.channels, jobs):
          held = givers[job].get_used_volume()
          moved = min(liquid[job], held)
          if moved < liquid[job]:
            (logger.info if job in shortfall_expected else logger.warning)(
              held_less_message, channel, liquid[job], containers[job].name, held
            )
          # Booked before either tracker may refuse, so a refusal rolls back what came before it.
          trackers += [givers[job], takers[job]]
          givers[job].remove_liquid(moved)
          takers[job].add_liquid(moved)
          moves.append(moved)
      await send(batch)
    except BaseException:
      for tracker in trackers:
        tracker.rollback()
      # A command that failed part way moved liquid on some channels: each piston's travel past
      # the air before the liquid is liquid, up to what was booked.
      if tracking and len(moves) == len(jobs):
        for index, (channel, job) in enumerate(zip(batch.channels, jobs)):
          before = self.piston_positions[channel]
          try:
            now = await self.dispensing_drive_request_uL_position(channel)
          except Exception:
            logger.warning(
              "could not read channel %d's piston; what it moved is not in the model", channel
            )
            continue
          travel = piston_sign * (now - before) - air_before_liquid[job]
          moved = round(min(max(travel, 0.0), moves[index]), 1)
          if moved > 0:
            givers[job].remove_liquid(moved)
            takers[job].add_liquid(moved)
            givers[job].commit()
            takers[job].commit()
            logger.warning(moved_before_failure_message, channel, moved, containers[job].name)
      raise
    for tracker in trackers:
      tracker.commit()
    for channel, job in zip(batch.channels, jobs):
      self.piston_positions[channel] = piston_after(self.piston_positions[channel], job)

  # -- aspirating ---------------------------------------------------------------------------------

  def _check_pipetting_settings(
    self,
    channels: Sequence[int],
    settings: Mapping[str, Optional[Sequence[Any]]],
    mixes: Sequence[Optional[Mix]],
  ) -> None:
    """Raise unless the firmware takes every setting of an aspirate or dispense.

    Args:
      channels: the channel of each entry.
      settings: one value per entry, by name. None is the command's own default.
      mixes: one per entry, None without a mix.

    Raises:
      ValueError: Settings out of range, all of them named.
    """
    c = self.configuration
    z_range = (round(c.z_range[0], 1), round(c.z_range[1], 1))
    volume, speed = c.pipetting_volume_range, c.pipetting_speed_range
    distance = c.pipetting_distance_range
    sensitivity, above_floor = c.lld_sensitivity_range, c.z_touch_off_position_range
    ranges: Dict[str, Tuple[float, float]] = {
      "locations' z": z_range,
      "minimum_allowed_z_position_during": z_range,
      "lld_search_heights": z_range,
      "piston_volumes": volume,
      "flow_rates": speed,
      "cut_off_speeds": speed,
      "stop_back_volumes": c.stop_back_volume_range,
      "transport_air_volumes": c.transport_air_volume_range,
      "blow_out_air_volumes": c.blow_out_air_volume_range,
      "pre_wetting_volumes": c.pre_wetting_volume_range,
      "clot_detection_heights": c.clot_detection_height_range,
      "side_touch_off_distance": c.side_touch_off_distance_range,
      "swap_speeds": c.swap_speed_range,
      "settling_times": c.settling_time_range,
      "mix_volumes": volume,
      "mix_cycles": c.mix_cycles_range,
      "mix_speeds": speed,
      "mix_surface_following_distances": distance,
      "mix_positions_from_liquid_surface": c.mix_position_range,
      "immersion_depths": (-distance[1], distance[1]),
      "surface_following_distances": distance,
      "pull_out_distances_transport_air": distance,
      "second_section_heights": distance,
      "second_section_ratios": c.second_section_ratio_range,
      "clld_sensitivities": sensitivity,
      "plld_sensitivities": sensitivity,
      "aspirate_positions_above_z_touch_off": above_floor,
      "dispense_positions_above_z_touch_off": above_floor,
      "detection_height_differences_for_dual_lld": c.dual_lld_height_difference_range,
      "limit_curve_indices": c.limit_curve_index_range,
    }
    given = [
      (channel, name, value)
      for name, values in settings.items()
      for channel, value in zip(channels, values or [])
    ]
    for channel, mix in zip(channels, mixes):
      if mix is not None:
        given += [
          (channel, "mix_volumes", mix.volume),
          (channel, "mix_cycles", mix.repetitions),
          (channel, "mix_speeds", mix.flow_rate),
          (channel, "mix_surface_following_distances", mix.surface_following_distance),
        ]
    errors: List[str] = []
    for channel, name, value in given:
      if value is None:
        continue
      low, high = ranges[name]
      # The firmware takes one decimal.
      if not low <= round(value * 10) / 10 <= high:
        errors.append(f"channel {channel}: {name} must be between {low} and {high}, is {value}")
    if errors:
      raise ValueError("Invalid pipetting settings:\n" + "\n".join(errors))

  async def _unchecked_fw_aspirate(
    self,
    tip_pattern: List[bool],
    aspiration_type: List[int],
    x_positions: List[int],
    y_positions: List[int],
    minimum_traverse_height_start: int,
    minimum_z_end_position: int,
    lld_search_height: List[int],
    clot_detection_height: List[int],
    liquid_surface_no_lld: List[int],
    pull_out_distance_transport_air: List[int],
    second_section_height: List[int],
    second_section_ratio: List[int],
    minimum_height: List[int],
    immersion_depth: List[int],
    immersion_depth_direction: List[int],
    surface_following_distance: List[int],
    aspiration_volumes: List[int],
    aspiration_speed: List[int],
    transport_air_volume: List[int],
    blow_out_air_volume: List[int],
    pre_wetting_volume: List[int],
    lld_mode: List[int],
    clld_sensitivity: List[int],
    plld_sensitivity: List[int],
    aspirate_position_above_z_touch_off: List[int],
    detection_height_difference_for_dual_lld: List[int],
    swap_speed: List[int],
    settling_time: List[int],
    mix_volume: List[int],
    mix_cycles: List[int],
    mix_position_from_liquid_surface: List[int],
    mix_speed: List[int],
    mix_surface_following_distance: List[int],
    limit_curve_index: List[int],
    tadm_algorithm: bool,
    recording_mode: int,
    use_2nd_section_aspiration: List[bool],
    retract_height_over_2nd_section_to_empty_tip: List[int],
    dispensation_speed_during_emptying_tip: List[int],
    dosing_drive_speed_during_2nd_section_search: List[int],
    z_drive_speed_during_2nd_section_search: List[int],
    cup_upper_edge: List[int],
    read_timeout: int = 300,
  ):
    """Send the aspiration as it is given: heights and distances in tenths of a millimetre,
    volumes in tenths of a microlitre, speeds in tenths per second, times in tenths of a second,
    one value per channel of the pattern. `C0 AS`."""
    return await self._driver.send_command(
      module="C0",
      command="AS",
      subsystem=_FirmwareLock.CHANNELS,
      tip_pattern=tip_pattern,
      read_timeout=read_timeout,
      at=[f"{at:01}" for at in aspiration_type],
      tm=tip_pattern,
      xp=[f"{xp:05}" for xp in x_positions],
      yp=[f"{yp:04}" for yp in y_positions],
      th=f"{minimum_traverse_height_start:04}",
      te=f"{minimum_z_end_position:04}",
      lp=[f"{lp:04}" for lp in lld_search_height],
      ch=[f"{ch:03}" for ch in clot_detection_height],
      zl=[f"{zl:04}" for zl in liquid_surface_no_lld],
      po=[f"{po:04}" for po in pull_out_distance_transport_air],
      zu=[f"{zu:04}" for zu in second_section_height],
      zr=[f"{zr:05}" for zr in second_section_ratio],
      zx=[f"{zx:04}" for zx in minimum_height],
      ip=[f"{ip:04}" for ip in immersion_depth],
      it=[f"{it}" for it in immersion_depth_direction],
      fp=[f"{fp:04}" for fp in surface_following_distance],
      av=[f"{av:05}" for av in aspiration_volumes],
      as_=[f"{as_:04}" for as_ in aspiration_speed],
      ta=[f"{ta:03}" for ta in transport_air_volume],
      ba=[f"{ba:04}" for ba in blow_out_air_volume],
      oa=[f"{oa:03}" for oa in pre_wetting_volume],
      lm=[f"{lm}" for lm in lld_mode],
      ll=[f"{ll}" for ll in clld_sensitivity],
      lv=[f"{lv}" for lv in plld_sensitivity],
      zo=[f"{zo:03}" for zo in aspirate_position_above_z_touch_off],
      ld=[f"{ld:02}" for ld in detection_height_difference_for_dual_lld],
      de=[f"{de:04}" for de in swap_speed],
      wt=[f"{wt:02}" for wt in settling_time],
      mv=[f"{mv:05}" for mv in mix_volume],
      mc=[f"{mc:02}" for mc in mix_cycles],
      mp=[f"{mp:03}" for mp in mix_position_from_liquid_surface],
      ms=[f"{ms:04}" for ms in mix_speed],
      mh=[f"{mh:04}" for mh in mix_surface_following_distance],
      gi=[f"{gi:03}" for gi in limit_curve_index],
      gj=tadm_algorithm,
      gk=recording_mode,
      lk=[1 if lk else 0 for lk in use_2nd_section_aspiration],
      ik=[f"{ik:04}" for ik in retract_height_over_2nd_section_to_empty_tip],
      sd=[f"{sd:04}" for sd in dispensation_speed_during_emptying_tip],
      se=[f"{se:04}" for se in dosing_drive_speed_during_2nd_section_search],
      sz=[f"{sz:04}" for sz in z_drive_speed_during_2nd_section_search],
      io=[f"{io:04}" for io in cup_upper_edge],
    )

  async def _aspirate_in_one_move(
    self,
    use_channels: List[int],
    locations: List[Coordinate],
    lld_search_heights: List[float],
    minimum_allowed_z_position_during: List[float],
    piston_volumes: List[float],
    *,
    minimum_traverse_height_start: Optional[float] = None,
    lld_modes: Optional[List[LLDMode]] = None,
    clld_sensitivities: Optional[List[int]] = None,
    plld_sensitivities: Optional[List[int]] = None,
    detection_height_differences_for_dual_lld: Optional[List[float]] = None,
    aspirate_positions_above_z_touch_off: Optional[List[float]] = None,
    blow_out_air_volumes: Optional[List[float]] = None,
    immersion_depths: Optional[List[float]] = None,
    pre_wetting_volumes: Optional[List[float]] = None,
    pre_mixes: Optional[List[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[List[float]] = None,
    flow_rates: Optional[List[float]] = None,
    surface_following_distances: Optional[List[float]] = None,
    second_section_heights: Optional[List[float]] = None,
    second_section_ratios: Optional[List[float]] = None,
    settling_times: Optional[List[float]] = None,
    swap_speeds: Optional[List[float]] = None,
    clot_detection_heights: Optional[List[float]] = None,
    pull_out_distances_transport_air: Optional[List[float]] = None,
    transport_air_volumes: Optional[List[float]] = None,
    limit_curve_indices: Optional[List[int]] = None,
    tadm_monitoring: bool = False,
    tadm_storage_level: Literal["none", "errors_only", "all"] = "none",
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Aspirate at each place given, the channels together, in one `C0 AS`.

    Positions and heights on the deck in mm, volumes in uL, speeds in mm/s or uL/s, times in s.
    Arguments in the order the aspiration runs. No model update: `aspirate` does that. Fields
    legacy never varied (aspiration type, second-section search) go as it sent them.

    Args:
      use_channels: which channels, 0-indexed from the back, ascending. Every list below is one
        entry per channel, in this order.
      locations: where each tip bottom goes; the z is the liquid surface when no LLD runs.
      lld_search_heights: where each LLD search starts.
      minimum_allowed_z_position_during: how low each tip bottom may go.
      piston_volumes: what each piston draws.
      minimum_traverse_height_start: tip bottom height the channels are raised to before the
        command, if below it. `default_minimum_traverse_height` when None.
      lld_modes: how each channel finds the liquid. OFF when None. ZTOUCH finds a floor, not a
        liquid, and logs a warning.
      clld_sensitivities: capacitive LLD sensitivity, 1 high to 4 low. 1 when None.
      plld_sensitivities: pressure LLD sensitivity, 1 high to 4 low. 1 when None.
      detection_height_differences_for_dual_lld: allowed difference of the two detections. 0.0
        when None.
      aspirate_positions_above_z_touch_off: aspiration height above a Z touch. 0.0 when None.
      blow_out_air_volumes: air drawn before the liquid. 0.0 when None.
      immersion_depths: how far into the liquid each tip goes; negative is out of it. 0.0 when None.
      pre_wetting_volumes: drawn and returned first. 0.0 when None.
      pre_mixes: a `Mix` per channel, mixed before the draw, None for no mixing.
      mix_positions_from_liquid_surface: mixing depth under the surface. 0.0 when None.
      flow_rates: 100.0 when None.
      surface_following_distances: how far each tip follows the sinking surface. 0.0 when None.
      second_section_heights: height of each container's narrower lower section above
        `minimum_allowed_z_position_during`, for the surface following. 3.2 when None.
      second_section_ratios: that section's bottom to top ratio, in tenths. 618.0 when None.
      settling_times: wait in the liquid. 0.0 when None.
      swap_speeds: speed of leaving the liquid. `default_swap_speed` when None.
      clot_detection_heights: how far a clot may hold the tip back. 0.0 when None.
      pull_out_distances_transport_air: rise before drawing transport air. 10.0 when None.
      transport_air_volumes: air drawn after the liquid. 0.0 when None.
      limit_curve_indices: TADM limit curve index. 0, the default curve, never trips. 0 when None.
      tadm_monitoring: TADM on (`gj`): the pressure is measured and checked against
        `limit_curve_indices`. Nothing is stored with it off.
      tadm_storage_level: which curves the TADM FIFO keeps (`gk`).
      minimum_traverse_height_end: tip bottom height at the end. `default_minimum_traverse_height`
        when None.

    Raises:
      ValueError: A list not one entry per channel, a value out of the firmware's range, an
        unreachable position, or a tip filled past its capacity.
      RuntimeError: A channel used carries no tip.
    """
    self._check_tadm_storage_level(
      tadm_monitoring=tadm_monitoring, tadm_storage_level=tadm_storage_level
    )
    n = len(use_channels)

    def per_channel(name: str, given: Optional[Sequence[Any]], default: Any) -> List[Any]:
      if given is None:
        return [default] * n
      if len(given) != n:
        raise ValueError(f"{name} must have one entry per channel, {n}, has {len(given)}")
      return [default if value is None else value for value in given]

    def tenths(value: float) -> int:
      return round(value * 10)

    tips: Dict[int, Tip] = {}
    for channel in use_channels:
      tip = self.get_mounted_tip(channel)
      if tip is None:
        raise RuntimeError(f"channel {channel} carries no tip; an aspiration needs one")
      tips[channel] = tip
    modes = per_channel("lld_modes", lld_modes, self.LLDMode.OFF)
    on_ztouch = [ch for ch, mode in zip(use_channels, modes) if mode == self.LLDMode.ZTOUCH]
    if on_ztouch:
      logger.warning(
        "channels %s aspirate on Z touch, which finds a floor, not a liquid: the tips go to the "
        "bottom and draw whatever is there",
        on_ztouch,
      )

    places = per_channel("locations", locations, None)
    volume = per_channel("piston_volumes", piston_volumes, None)
    floor = per_channel(
      "minimum_allowed_z_position_during", minimum_allowed_z_position_during, None
    )
    search = per_channel("lld_search_heights", lld_search_heights, None)
    flow = per_channel("flow_rates", flow_rates, 100.0)
    transport = per_channel("transport_air_volumes", transport_air_volumes, 0.0)
    blow_out = per_channel("blow_out_air_volumes", blow_out_air_volumes, 0.0)
    pre_wet = per_channel("pre_wetting_volumes", pre_wetting_volumes, 0.0)
    clot = per_channel("clot_detection_heights", clot_detection_heights, 0.0)
    immersion = per_channel("immersion_depths", immersion_depths, 0.0)
    following = per_channel("surface_following_distances", surface_following_distances, 0.0)
    swap = per_channel("swap_speeds", swap_speeds, self.default_swap_speed)
    settling = per_channel("settling_times", settling_times, 0.0)
    clld = per_channel("clld_sensitivities", clld_sensitivities, 1)
    plld = per_channel("plld_sensitivities", plld_sensitivities, 1)
    dual_difference = per_channel(
      "detection_height_differences_for_dual_lld", detection_height_differences_for_dual_lld, 0.0
    )
    above_touch_off = per_channel(
      "aspirate_positions_above_z_touch_off", aspirate_positions_above_z_touch_off, 0.0
    )
    mix_position = per_channel(
      "mix_positions_from_liquid_surface", mix_positions_from_liquid_surface, 0.0
    )
    section_height = per_channel("second_section_heights", second_section_heights, 3.2)
    section_ratio = per_channel("second_section_ratios", second_section_ratios, 618.0)
    pull_out = per_channel(
      "pull_out_distances_transport_air", pull_out_distances_transport_air, 10.0
    )
    limit_curve = per_channel("limit_curve_indices", limit_curve_indices, 0)
    mixes = per_channel("pre_mixes", pre_mixes, None)
    if any(m is not None and m.auto_surface_following for m in mixes):
      raise ValueError(
        "a mix's auto_surface_following is resolved by `aspirate`, which knows the surface; "
        "give this layer a surface_following_distance"
      )
    mix_volume = [m.volume if m is not None else 0.0 for m in mixes]
    mix_count = [m.repetitions if m is not None else 0 for m in mixes]
    mix_speed = [m.flow_rate if m is not None else 100.0 for m in mixes]
    mix_following = [(m.surface_following_distance or 0.0) if m is not None else 0.0 for m in mixes]

    # A tip fills to one of two peaks that never coexist: the volume with the pre-wetting drawn
    # first, or the volume with the transport air drawn after it, over what the tip holds already.
    for index, channel in enumerate(use_channels):
      held = tips[channel].tracker.volume
      for label, extra in (("pre-wetting", pre_wet[index]), ("transport air", transport[index])):
        peak = held + volume[index] + extra
        if peak > tips[channel].maximal_volume:
          raise ValueError(
            f"channel {channel} would hold {peak:.1f} uL with its {label}, {held:.1f} uL in the "
            f"tip already, over its tip's {tips[channel].maximal_volume:.1f} uL"
          )

    xs, ys, pattern = self._tip_command_positions(dict(zip(use_channels, places)))
    # Both heights are the firmware's fields, any height the tips reach: the start is a floor the
    # channels are raised to if below it, so one under them raises nothing. `aspirate` travels.
    default = self.default_minimum_traverse_height
    start = default if minimum_traverse_height_start is None else minimum_traverse_height_start
    end = default if minimum_traverse_height_end is None else minimum_traverse_height_end
    for channel, tip in tips.items():
      overhang = tip.get_size_z() - tip.fitting_depth
      self._check_reachable("z", round(start + overhang, 2))
      self._check_reachable("z", round(end + overhang, 2))
    traverse_start, traverse_end = tenths(start), tenths(end)

    # A master command takes heights in tenths of a millimetre, not the Z drive's own increments.
    surfaces = [tenths(location.z) for location in places]
    floors = [tenths(z) for z in floor]
    searches = [tenths(z) for z in search]
    self._check_pipetting_settings(
      channels=use_channels,
      settings={
        "locations' z": [location.z for location in places],
        "minimum_allowed_z_position_during": floor,
        "lld_search_heights": search,
        "piston_volumes": volume,
        "flow_rates": flow,
        "transport_air_volumes": transport,
        "blow_out_air_volumes": blow_out,
        "pre_wetting_volumes": pre_wet,
        "clot_detection_heights": clot,
        "aspirate_positions_above_z_touch_off": above_touch_off,
        "detection_height_differences_for_dual_lld": dual_difference,
        "swap_speeds": swap,
        "settling_times": settling,
        "immersion_depths": immersion,
        "surface_following_distances": following,
        "pull_out_distances_transport_air": pull_out,
        "second_section_heights": section_height,
        "second_section_ratios": section_ratio,
        "clld_sensitivities": clld,
        "plld_sensitivities": plld,
        "mix_positions_from_liquid_surface": mix_position,
        "limit_curve_indices": limit_curve,
      },
      mixes=mixes,
    )

    try:
      await self._unchecked_fw_aspirate(
        tip_pattern=pattern,
        aspiration_type=[0] * n,
        x_positions=xs,
        y_positions=ys,
        minimum_traverse_height_start=traverse_start,
        minimum_z_end_position=traverse_end,
        lld_search_height=searches,
        clot_detection_height=[tenths(v) for v in clot],
        liquid_surface_no_lld=surfaces,
        pull_out_distance_transport_air=[tenths(v) for v in pull_out],
        second_section_height=[tenths(v) for v in section_height],
        second_section_ratio=[tenths(v) for v in section_ratio],
        minimum_height=floors,
        immersion_depth=[abs(tenths(v)) for v in immersion],
        immersion_depth_direction=[1 if v < 0 else 0 for v in immersion],
        surface_following_distance=[tenths(v) for v in following],
        aspiration_volumes=[tenths(v) for v in volume],
        aspiration_speed=[tenths(v) for v in flow],
        transport_air_volume=[tenths(v) for v in transport],
        blow_out_air_volume=[tenths(v) for v in blow_out],
        pre_wetting_volume=[tenths(v) for v in pre_wet],
        lld_mode=[mode.value for mode in modes],
        clld_sensitivity=list(clld),
        plld_sensitivity=list(plld),
        aspirate_position_above_z_touch_off=[tenths(v) for v in above_touch_off],
        detection_height_difference_for_dual_lld=[tenths(v) for v in dual_difference],
        swap_speed=[tenths(v) for v in swap],
        settling_time=[tenths(v) for v in settling],
        mix_volume=[tenths(v) for v in mix_volume],
        mix_cycles=list(mix_count),
        mix_position_from_liquid_surface=[tenths(v) for v in mix_position],
        mix_speed=[tenths(v) for v in mix_speed],
        mix_surface_following_distance=[tenths(v) for v in mix_following],
        limit_curve_index=list(limit_curve),
        tadm_algorithm=tadm_monitoring,
        recording_mode=self._TADM_STORAGE_LEVELS.index(tadm_storage_level),
        use_2nd_section_aspiration=[False] * n,
        retract_height_over_2nd_section_to_empty_tip=[0] * n,
        dispensation_speed_during_emptying_tip=[500] * n,
        dosing_drive_speed_during_2nd_section_search=[500] * n,
        z_drive_speed_during_2nd_section_search=[300] * n,
        cup_upper_edge=[0] * n,
      )
    finally:
      await self._record_after_command(use_channels)

  def _get_lld_modes(
    self,
    containers: Sequence[Container],
    lld_mode: Union[LLDMode, Sequence[LLDMode], None],
    auto_surface_following: bool,
    surface_following_distances: Optional[Sequence[float]],
    liquid_heights: Optional[Sequence[Optional[float]]],
    mixes: Optional[Sequence[Optional[Mix]]],
    mixes_name: str,
  ) -> List[LLDMode]:
    """Each container's LLD mode: CAPACITIVE when None under auto surface following, else OFF.

    Args:
      containers: per job.
      lld_mode: one for all, one per job, or None.
      auto_surface_following: whether the tips follow by what the volume moves.
      surface_following_distances: per job, or None.
      liquid_heights: per job, or None.
      mixes: per job, or None.
      mixes_name: what the caller calls them, for a list that does not match.

    Raises:
      ValueError: Auto surface following beside a distance; auto surface following, the call's
        or a mix's, under OFF without a liquid height.
      RuntimeError: Auto surface following in a container without height-volume functions.
    """
    n = len(containers)
    if lld_mode is None:
      lld_mode = LLDMode.CAPACITIVE if auto_surface_following else LLDMode.OFF
    modes = per_container(
      "lld_mode", [lld_mode] * n if isinstance(lld_mode, LLDMode) else list(lld_mode), n
    )
    assert modes is not None
    distances = per_container("surface_following_distances", surface_following_distances, n)
    if auto_surface_following and distances is not None and any(d != 0.0 for d in distances):
      raise ValueError(
        "auto_surface_following beside surface_following_distances: give one of them"
      )
    heights = per_container("liquid_heights", liquid_heights, n) or [None] * n
    mixed = per_container(mixes_name, mixes, n) or [None] * n
    following = [
      job
      for job in range(n)
      if auto_surface_following or (mixed[job] is not None and mixed[job].auto_surface_following)
    ]
    bare = [
      containers[job].name
      for job in following
      if modes[job] == LLDMode.OFF and heights[job] is None
    ]
    if bare:
      raise ValueError(
        f"auto_surface_following under lld_mode OFF needs a liquid_height to follow from: {bare}"
      )
    unmodelled = [
      containers[job].name
      for job in following
      if not containers[job].supports_compute_height_volume_functions()
    ]
    if unmodelled:
      raise RuntimeError(
        f"{unmodelled} have no height-volume functions, so a surface cannot become a volume"
      )
    return modes

  @staticmethod
  def _get_surface_change(container: Container, height: float, volume: float) -> float:
    """How far `volume` uL added moves a surface `height` mm over the cavity bottom, in mm.

    A negative volume is drawn, and lowers it.

    Raises:
      ValueError: The surface is outside the container's height-volume data.
    """
    try:
      held = container.compute_volume_from_height(height)
    except ValueError as error:
      raise ValueError(
        f"{container.name}'s surface at {height} mm is outside its height-volume data, so the "
        "following it takes cannot be worked out"
      ) from error
    return round(container.compute_height_from_volume(max(held + volume, 0.0)) - height, 1)

  def _get_auto_followings(
    self,
    containers: Sequence[Container],
    volumes: Sequence[float],
    heights: Sequence[float],
    limits: Sequence[float],
  ) -> List[float]:
    """How far each tip follows the surface one batch moves, in mm, within its limit.

    Channels in one container move its surface together; never less than 0.

    Args:
      containers: per channel of the batch.
      volumes: per channel, in uL; negative is drawn.
      heights: per channel, the surface over the cavity bottom, in mm.
      limits: per channel, the travel it has: down to its floor, or up to the container's top.
    """
    followings = []
    for container, height, limit in zip(containers, heights, limits):
      moved = sum(v for c, v in zip(containers, volumes) if c is container)
      change = abs(self._get_surface_change(container, height, moved))
      followings.append(round(max(min(change, limit), 0.0), 1))
    return followings

  def _get_mix_followings(
    self,
    containers: Sequence[Container],
    mixes: Sequence[Optional[Mix]],
    heights: Sequence[float],
    limits: Sequence[float],
  ) -> List[Optional[Mix]]:
    """Each mix, its auto surface following made a distance: what one draw lowers the surface.

    Args:
      containers: per channel of the batch.
      mixes: per channel, or None.
      heights: per channel, the surface over the cavity bottom when the mix runs, in mm.
      limits: per channel, how far down the tip has to go, in mm.
    """
    resolved: List[Optional[Mix]] = []
    for container, mix, height, limit in zip(containers, mixes, heights, limits):
      if mix is None or not mix.auto_surface_following:
        resolved.append(mix)
        continue
      # One draw on every channel mixing in this container lowers its surface together.
      drawn = sum(m.volume for c, m in zip(containers, mixes) if c is container and m is not None)
      drop = -self._get_surface_change(container, height, -drawn)
      distance = round(max(min(drop, limit), 0.0), 1)
      resolved.append(
        dataclasses.replace(mix, surface_following_distance=distance, auto_surface_following=False)
      )
    return resolved

  async def aspirate(
    self,
    containers: Sequence[Container],
    volumes: Optional[Sequence[float]] = None,
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Union[LLDMode, Sequence[LLDMode], None] = None,
    flow_rates: Optional[Sequence[float]] = None,
    *,
    hamilton_liquid_classes: Optional[Sequence[HamiltonLiquidClass]] = None,
    jet: Optional[Sequence[bool]] = None,
    blow_out: Optional[Sequence[bool]] = None,
    piston_volumes: Optional[Sequence[float]] = None,
    search_speed: Optional[float] = None,
    approach_speed: Optional[float] = None,
    blow_out_air_volumes: Optional[Sequence[float]] = None,
    immersion_depths: Optional[Sequence[float]] = None,
    minimum_allowed_z_positions_during: Optional[Sequence[float]] = None,
    pre_wetting_volumes: Optional[Sequence[float]] = None,
    pre_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[Sequence[float]] = None,
    surface_following_distances: Optional[Sequence[float]] = None,
    auto_surface_following: bool = False,
    second_section_heights: Optional[Sequence[float]] = None,
    second_section_ratios: Optional[Sequence[float]] = None,
    settling_times: Optional[Sequence[float]] = None,
    swap_speeds: Optional[Sequence[float]] = None,
    clot_detection_heights: Optional[Sequence[float]] = None,
    pull_out_distances_transport_air: Optional[Sequence[float]] = None,
    transport_air_volumes: Optional[Sequence[float]] = None,
    limit_curve_indices: Optional[Sequence[int]] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_grouping_tolerance: Optional[float] = None,
    resource_offsets: Optional[List[Coordinate]] = None,
    tadm_monitoring: bool = False,
    tadm_storage_level: Literal["none", "errors_only", "all"] = "none",
  ) -> None:
    """Draw liquid from each container with a channel's tip.

    Batched as `probe_liquid_heights`, one `C0 AS` per batch. Every height in the command is
    what is given, or 0: OFF takes `liquid_heights` above the cavity bottom as the surface
    and draws `default_immersion_depth` under it, at the cavity bottom with no immersion when
    None, no following unless given. The firmware never searches: CAPACITIVE and PRESSURE search
    first, as `probe_liquid_heights`, from `well_search_start_clearance` above a well's top or
    `search_start_clearance` above any other's, draw `default_immersion_depth` under the surface
    found, set the tracker to the measured volume, warning when it is 20 % off, and refuse a
    container without liquid; their blow-out air is drawn beforehand at the traverse height, by `Px
    DC`, since the command would draw it with the tip on the liquid; ZTOUCH touches the floor first,
    as `probe_z_heights_using_ztouch`, draws `ztouch_aspirate_height_above_bottom` above it, and
    refuses a container whose floor is not met; DUAL is not implemented. A draw past what a
    container holds goes ahead and takes air, with a warning, an info line under ZTOUCH, where
    emptying is the point. `volumes` with a liquid class, which corrects the piston volume and fills
    what is not given, or `piston_volumes` as given. The tracker books what moved per batch, before
    its command, committed on success; it never places a tip. Keyword arguments in the order the
    aspiration runs; per-container lists in the containers' order.

    Args:
      containers: any number.
      volumes: liquid to take from each container, corrected by a liquid class. One of this and
        `piston_volumes`.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None.
      offsets: offset of each channel in its container, in mm. Planned when None. The z
        shifts the heights.
      liquid_heights: the surface each OFF draw goes under, above the cavity bottom, in mm. The
        cavity bottom when None. Refused for a container with an LLD mode, whose search finds the
        surface.
      lld_mode: how the liquid, or under ZTOUCH the floor, is found, one for all or one per
        container. OFF goes under the liquid height given. DUAL refuses. OFF when None; CAPACITIVE
        under `auto_surface_following`.
      flow_rates: in uL/s. The class's, else 100.0, when None.
      hamilton_liquid_classes: one per container. Looked up for the channel's tip, water, `jet`
        and `blow_out` when None.
      jet: whether the later dispense is a jet, for the lookup. False when None.
      blow_out: whether the later dispense blows out, for the lookup. False when None.
      piston_volumes: what each piston draws, in uL, as given. One of this and `volumes`.
      search_speed: of the driver's own search, liquid or floor, in mm/s.
        `default_lld_search_speed` when None.
      approach_speed: down to that search's start, `lp` or the top, in mm/s.
        `default_approach_speed` when None.
      blow_out_air_volumes: air drawn before the liquid, in uL. The class's, else 0.0, when None.
        Under an LLD mode drawn beforehand, at most 468.7 uL.
      immersion_depths: how far under the surface each tip goes, in mm; negative is over it.
        `default_immersion_depth` when None, under a surface found or an OFF liquid height over 0;
        else 0.0. Capped at the floor, with a warning; ignored under ZTOUCH, with a warning.
      minimum_allowed_z_positions_during: how low each tip bottom may go, in mm on the deck. The
        cavity bottom plus the offset's z when None. Below the cavity bottom is allowed: the tip
        then presses onto the well's floor and draws with suction, as a harvest wants. Refused over
        the surface under OFF, unless a negative immersion depth holds the tip there.
      pre_wetting_volumes: drawn and returned first, in uL. The class's over-aspirate volume, else
        0.0, when None.
      pre_mixes: a `Mix` per container, mixed before the draw, None for no mixing. Its auto
        surface following needs a surface, as the call's.
      mix_positions_from_liquid_surface: how far under where each tip starts it mixes, in mm, per
        container. 0.0 when None.
      surface_following_distances: how far each tip follows the sinking surface, in mm. 0.0 when
        None.
      auto_surface_following: follow by how far each batch's draw lowers the surface found, or the
        one at `liquid_heights` under OFF; never below the floor, so nothing under ZTOUCH. Refused
        beside a distance.
      second_section_heights: height of each container's narrower lower section, in mm. 3.2 when
        None.
      second_section_ratios: that section's bottom to top ratio, in tenths. 618.0 when None.
      settling_times: wait in the liquid, in s. The class's, else 0.0, when None.
      swap_speeds: into the liquid after a search and out of it, in mm/s. The class's, else
        `default_swap_speed`, when None.
      clot_detection_heights: how far a clot may hold the tip back, in mm. The class's, else 0.0,
        when None.
      pull_out_distances_transport_air: rise before drawing transport air, in mm, per container.
        10.0 when None.
      transport_air_volumes: air drawn after the liquid, in uL. The class's, else 0.0, when None.
      limit_curve_indices: TADM limit curve index, per container. 0, the default curve, never
        trips. 0 when None.
      minimum_traverse_height_start: raise of every low channel before the first batch, in mm.
        `default_minimum_traverse_height` when None.
      minimum_traverse_height_during: the same between batches, and each batch's end height.
        `default_minimum_traverse_height` when None.
      minimum_traverse_height_end: where the tips are left, in mm. `default_minimum_traverse_height`
        when None.
      x_grouping_tolerance: X distance within which containers share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.
      tadm_monitoring: TADM on for the whole command (`gj`): the pressure is measured and
        checked against `limit_curve_indices`. Nothing is stored with it off.
      tadm_storage_level: which curves the TADM FIFO keeps (`gk`), read with `read_tadm_curves`.
        Needs `set_tadm_modes` before the tip pick-up, and `reset_tadm_limit_curves`.

    Raises:
      ValueError: An argument out of range, lists that do not match, both or neither of `volumes`
        and `piston_volumes`, a class beside `piston_volumes`, no class for a channel's tip, a
        liquid height beside an LLD mode, a piston or a tip without room for its draws from where
        it stands, or auto surface following beside a distance, under OFF without a liquid height,
        or over a surface outside the container's height-volume data.
      RuntimeError: A channel without a tip, or without the firmware a ZTOUCH needs, no deck, a
        container without height-volume functions under CAPACITIVE, PRESSURE or auto surface
        following, no liquid found where the channels searched, a surface found more than 1 mm
        above its container's top, or no floor met where they touched.
      NotImplementedError: DUAL.
      TooLittleVolumeError: A tip without room for what it is to draw.
    """
    self._check_tadm_storage_level(
      tadm_monitoring=tadm_monitoring, tadm_storage_level=tadm_storage_level
    )
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("containers are placed from the deck; this driver was given none")
    n = len(containers)
    if search_speed is None:
      search_speed = self.default_lld_search_speed
    if approach_speed is None:
      approach_speed = self.default_approach_speed
    # As legacy travels: at the default height, not Z safety, unless told otherwise.
    default = self.default_minimum_traverse_height
    start = default if minimum_traverse_height_start is None else minimum_traverse_height_start
    during = default if minimum_traverse_height_during is None else minimum_traverse_height_during
    end = default if minimum_traverse_height_end is None else minimum_traverse_height_end

    modes = self._get_lld_modes(
      containers,
      lld_mode,
      auto_surface_following,
      surface_following_distances,
      liquid_heights,
      pre_mixes,
      "pre_mixes",
    )
    if self.LLDMode.DUAL in modes:
      raise NotImplementedError("DUAL is not implemented; use CAPACITIVE or PRESSURE")
    touched = [job for job in range(n) if modes[job] == self.LLDMode.ZTOUCH]
    searched = [
      job for job in range(n) if modes[job] in (self.LLDMode.CAPACITIVE, self.LLDMode.PRESSURE)
    ]
    check_volume_arguments(volumes, piston_volumes, hamilton_liquid_classes, "drawn")

    channel_of = self._get_channel_of_each_container(n, use_channels)
    presence, tips = await self._check_channels_before_pipetting(
      channel_of, touched, "an aspiration"
    )
    if touched:
      logger.warning(
        "channels %s aspirate on Z touch: from the floor of %s, air where no liquid is",
        sorted({channel_of[job] for job in touched}),
        [containers[job].name for job in touched],
      )
    jets = per_container("jet", jet, n) or [False] * n
    blow_outs = per_container("blow_out", blow_out, n) or [False] * n
    liquid, drawn, classes = get_volumes_and_classes(
      containers,
      channel_of,
      tips,
      volumes,
      piston_volumes,
      hamilton_liquid_classes,
      jets,
      blow_outs,
    )
    heights = per_container("liquid_heights", liquid_heights, n) or [None] * n
    mixes = per_container("pre_mixes", pre_mixes, n) or [None] * n

    def by_class(name: str, given: Optional[Sequence[Any]]) -> Optional[List[Any]]:
      """What is given, else what the liquid classes say, else nothing: legacy's own defaults."""
      return from_class(name, given, n, classes, ASPIRATE_CLASS_ATTRIBUTES)

    per_container_settings = {
      "flow_rates": by_class("flow_rates", flow_rates),
      "clot_detection_heights": by_class("clot_detection_heights", clot_detection_heights),
      "blow_out_air_volumes": by_class("blow_out_air_volumes", blow_out_air_volumes),
      "pre_wetting_volumes": by_class("pre_wetting_volumes", pre_wetting_volumes),
      "immersion_depths": per_container("immersion_depths", immersion_depths, n),
      "mix_positions_from_liquid_surface": per_container(
        "mix_positions_from_liquid_surface", mix_positions_from_liquid_surface, n
      ),
      "second_section_heights": per_container("second_section_heights", second_section_heights, n),
      "second_section_ratios": per_container("second_section_ratios", second_section_ratios, n),
      "pull_out_distances_transport_air": per_container(
        "pull_out_distances_transport_air", pull_out_distances_transport_air, n
      ),
      "limit_curve_indices": per_container("limit_curve_indices", limit_curve_indices, n),
      "settling_times": by_class("settling_times", settling_times),
      "swap_speeds": by_class("swap_speeds", swap_speeds),
      "transport_air_volumes": by_class("transport_air_volumes", transport_air_volumes),
    }
    # What each piston travels besides the liquid: blow-out air before it, transport air after.
    blow_out_air = per_container_settings["blow_out_air_volumes"] or [0.0] * n
    transport_air = per_container_settings["transport_air_volumes"] or [0.0] * n
    pre_wetting = per_container_settings["pre_wetting_volumes"] or [0.0] * n
    # The command draws its blow-out air first, before the descent. A searched or touched job
    # starts with its tip on the liquid, so its air is drawn beforehand, at the traverse height.
    air_in_command = [
      blow_out_air[job] if modes[job] == self.LLDMode.OFF else 0.0 for job in range(n)
    ]
    air_beforehand = [blow_out_air[job] - air_in_command[job] for job in range(n)]
    per_container_settings["blow_out_air_volumes"] = air_in_command
    most = self.configuration.dispensing_drive_increments_to_uL(
      self.configuration.blow_out_air_draw_range_increments[1]
    )
    for job in range(n):
      if air_beforehand[job] > most:
        raise ValueError(
          f"{containers[job].name} asks for {air_beforehand[job]:.1f} uL of blow-out air under "
          f"an LLD mode, more than the {most:.1f} uL one draw takes"
        )
    # From where it stands, each piston has to have room for its draws, in the order they come:
    # the blow-out air, then the pre-wetting drawn and returned, then the liquid and transport air.
    # Each tip the same, from what it holds.
    c = self.configuration
    room = c.dispensing_drive_increments_to_uL(c.dispensing_drive_volume_range_increments[1])
    standing = {channel: self.piston_positions[channel] for channel in channel_of}
    filled = {channel: tips[job].tracker.volume for job, channel in enumerate(channel_of)}
    for job, channel in enumerate(channel_of):
      travel = blow_out_air[job] + max(pre_wetting[job], drawn[job] + transport_air[job])
      if standing[channel] + travel > room:
        raise ValueError(
          f"channel {channel}'s piston would stand at {standing[channel] + travel:.1f} uL drawing "
          f"from {containers[job].name}, past its drive's {room:.1f} uL; it holds "
          f"{self.piston_positions[channel]:.1f} uL now"
        )
      if filled[channel] + travel > tips[job].maximal_volume:
        raise ValueError(
          f"channel {channel}'s tip would hold {filled[channel] + travel:.1f} uL drawing from "
          f"{containers[job].name}, over its {tips[job].maximal_volume:.1f} uL; it holds "
          f"{tips[job].tracker.volume:.1f} uL now"
        )
      standing[channel] += blow_out_air[job] + drawn[job] + transport_air[job]
      filled[channel] += blow_out_air[job] + drawn[job] + transport_air[job]

    following = per_container("surface_following_distances", surface_following_distances, n)
    self._check_pipetting_settings(
      channels=channel_of,
      settings={
        **per_container_settings,
        "piston_volumes": drawn,
        "surface_following_distances": following,
        "blow_out_air_volumes": blow_out_air,
      },
      mixes=mixes,
    )
    given_floors = per_container(
      "minimum_allowed_z_positions_during", minimum_allowed_z_positions_during, n
    )
    floors, sent_floors, tops, searches, surfaces = self._get_pipetting_heights(
      deck,
      containers,
      offsets,
      given_floors,
      heights,
      modes,
      searched,
      per_container_settings["immersion_depths"],
    )
    tracking = does_volume_tracking()
    _, overhangs, batches = await self._prepare_batched(
      deck,
      containers,
      use_channels,
      offsets,
      x_grouping_tolerance,
      start,
      end,
      presence=presence,
    )

    async def search(batch: ChannelBatch) -> None:
      """Draw the blow-out air, touch the floors and find the liquid where the batch's channels
      are to, model included."""
      drawing = [
        (ch, job) for ch, job in zip(batch.channels, batch.indices) if air_beforehand[job] > 0
      ]
      if drawing:
        # Together, where the tips stand in air. A draw that failed part way leaves the pistons
        # wherever they stopped: the model takes what the drives say before the failure goes on.
        results = await asyncio.gather(
          *(self._aspirate_blow_out_air(ch, air_beforehand[job]) for ch, job in drawing),
          return_exceptions=True,
        )
        failed = [result for result in results if isinstance(result, BaseException)]
        if failed:
          await self.dispensing_drives_request_uL_positions([ch for ch, _ in drawing])
          raise failed[0]
      await self._touch_floors_of_batch(
        batch,
        touched=touched,
        containers=containers,
        overhangs=overhangs,
        z_cavity_bottom=floors,
        z_top=tops,
        search_speed=search_speed,
        approach_speed=approach_speed,
        surfaces=surfaces,
        sent_floors=sent_floors,
        given_floors=given_floors,
      )
      # The tip lifts off the bottom it touched, and so does the floor sent, so the draw does not
      # press on it.
      for job in batch.indices:
        if job in touched:
          surfaces[job] = round(surfaces[job] + self.ztouch_aspirate_height_above_bottom, 2)
          if given_floors is None:
            sent_floors[job] = surfaces[job]
      await self._search_liquid_of_batch(
        batch,
        searched=searched,
        containers=containers,
        overhangs=overhangs,
        z_cavity_bottom=floors,
        z_start=searches,
        lld_modes=modes,
        search_speed=search_speed,
        approach_speed=approach_speed,
        surfaces=surfaces,
        sent_floors=sent_floors,
        given_floors=given_floors,
        tracking=tracking,
      )

    async def send(batch: ChannelBatch) -> None:
      """One `C0 AS` for the batch, from the heights as they stand."""
      jobs = batch.indices
      # The last batch ends where the caller wants the channels left; the others at the height
      # the next batch starts from.
      last = batch is batches[-1]
      # After the driver's own search the tips rest on their surfaces: the command starts at the
      # lowest of them, which raises none, with the firmware's LLD off, the surfaces being known.
      per_channel_settings: Dict[str, Any] = {
        name: [values[job] for job in jobs]
        for name, values in per_container_settings.items()
        if values is not None
      }
      # The surfaces the tips start from are known only now, after the batch's search.
      here = [containers[job] for job in jobs]
      heights_now = [max(round(surfaces[job] - floors[job], 2), 0.0) for job in jobs]
      surfaced = [
        job
        for job in jobs
        if job in searched or (modes[job] == self.LLDMode.OFF and (heights[job] or 0.0) > 0)
      ]
      starts, immersion, capped = self._get_immersed_starts(
        containers,
        jobs,
        surfaced,
        touched,
        surfaces,
        sent_floors,
        per_container_settings["immersion_depths"],
        [0.0] * len(jobs) if following is None else [following[job] for job in jobs],
      )
      per_channel_settings["immersion_depths"] = immersion
      # The firmware immerses only after a search of its own: the searched tips go in here, at the
      # swap speed, and the command starts from where they stand.
      swap = per_container_settings["swap_speeds"]
      await self._move_searched_tips_to_starts(
        batch.channels,
        jobs,
        searched,
        surfaces,
        starts,
        overhangs,
        [
          self.default_swap_speed if swap is None or swap[job] is None else swap[job]
          for job in jobs
        ],
      )
      down = [i for i, job in enumerate(jobs) if job in searched or job in touched]
      raised_to = start if batch is batches[0] else during
      kwargs_to_start_from_current_positions: Dict[str, Any] = {
        "minimum_traverse_height_start": min(starts[i] for i in down) if down else raised_to,
        "lld_modes": [self.LLDMode.OFF] * len(jobs),
      }
      mix_depth = per_container_settings["mix_positions_from_liquid_surface"] or [0.0] * n
      if auto_surface_following:
        batch_following: Optional[List[float]] = self._get_auto_followings(
          here,
          [-liquid[job] for job in jobs],
          heights_now,
          [start - sent_floors[job] for start, job in zip(starts, jobs)],
        )
      else:
        batch_following = None if following is None else capped
      batch_mixes = self._get_mix_followings(
        here,
        [mixes[job] for job in jobs],
        heights_now,
        [start - mix_depth[job] - sent_floors[job] for start, job in zip(starts, jobs)],
      )
      await self._aspirate_in_one_move(
        batch.channels,
        [
          Coordinate(batch.x_position, batch.y_positions[ch], start)
          for ch, start in zip(batch.channels, starts)
        ],
        [searches[job] for job in jobs],
        [sent_floors[job] for job in jobs],
        [drawn[job] for job in jobs],
        pre_mixes=batch_mixes,
        surface_following_distances=batch_following,
        minimum_traverse_height_end=end if last else during,
        tadm_monitoring=tadm_monitoring,
        tadm_storage_level=tadm_storage_level,
        **kwargs_to_start_from_current_positions,
        **per_channel_settings,
      )

    def piston_after(standing: float, job: int) -> float:
      return float(round(standing + drawn[job] + air_in_command[job] + transport_air[job], 1))

    async def run(batch: ChannelBatch) -> None:
      # The container gives before the device draws; a draw past what it holds takes the rest as
      # air, which is how a well is emptied on purpose, so under ZTOUCH that is an info line.
      await self._pipette_batch(
        batch,
        search,
        send,
        containers,
        liquid,
        givers=[container.tracker for container in containers],
        takers=[tip.tracker for tip in tips],
        shortfall_expected=touched,
        air_before_liquid=air_in_command,
        piston_sign=1,
        piston_after=piston_after,
        tracking=tracking,
        held_less_message=(
          "channel %d draws %.1f uL from %s, which holds %.1f uL; the rest is air"
        ),
        moved_before_failure_message=(
          "channel %d drew %.1f uL from %s before the command failed; the model has it"
        ),
      )
      for channel, job in zip(batch.channels, batch.indices):
        held = self._held_transport_air.get(channel, 0.0)
        self._held_transport_air[channel] = round(held + transport_air[job], 1)

    await self._execute_batched(run, batches, during)

  # -- dispensing ---------------------------------------------------------------------------------

  @staticmethod
  def _get_dispensing_mode(jet: bool, blow_out: bool, empty: bool) -> int:
    """The firmware's dispensing mode: 0 jet, 1 jet with blow-out, 2 at the surface, 3 at the
    surface with blow-out, 4 empty the tip where it stands."""
    if empty:
      return 4
    if jet:
      return 1 if blow_out else 0
    return 3 if blow_out else 2

  async def _unchecked_fw_dispense(
    self,
    tip_pattern: List[bool],
    dispensing_mode: List[int],
    x_positions: List[int],
    y_positions: List[int],
    minimum_height: List[int],
    lld_search_height: List[int],
    liquid_surface_no_lld: List[int],
    pull_out_distance_transport_air: List[int],
    immersion_depth: List[int],
    immersion_depth_direction: List[int],
    surface_following_distance: List[int],
    second_section_height: List[int],
    second_section_ratio: List[int],
    minimum_traverse_height_start: int,
    minimum_z_end_position: int,
    dispense_volumes: List[int],
    dispense_speed: List[int],
    cut_off_speed: List[int],
    stop_back_volume: List[int],
    transport_air_volume: List[int],
    blow_out_air_volume: List[int],
    lld_mode: List[int],
    side_touch_off_distance: int,
    dispense_position_above_z_touch_off: List[int],
    clld_sensitivity: List[int],
    plld_sensitivity: List[int],
    swap_speed: List[int],
    settling_time: List[int],
    mix_volume: List[int],
    mix_cycles: List[int],
    mix_position_from_liquid_surface: List[int],
    mix_speed: List[int],
    mix_surface_following_distance: List[int],
    limit_curve_index: List[int],
    tadm_algorithm: bool,
    recording_mode: int,
    read_timeout: int = 300,
  ):
    """Send the dispense as it is given: heights and distances in tenths of a millimetre, volumes
    in tenths of a microlitre, speeds in tenths per second, times in tenths of a second, one value
    per channel of the pattern. `C0 DS`."""
    return await self._driver.send_command(
      module="C0",
      command="DS",
      subsystem=_FirmwareLock.CHANNELS,
      tip_pattern=tip_pattern,
      read_timeout=read_timeout,
      dm=[f"{dm:01}" for dm in dispensing_mode],
      tm=tip_pattern,
      xp=[f"{xp:05}" for xp in x_positions],
      yp=[f"{yp:04}" for yp in y_positions],
      zx=[f"{zx:04}" for zx in minimum_height],
      lp=[f"{lp:04}" for lp in lld_search_height],
      zl=[f"{zl:04}" for zl in liquid_surface_no_lld],
      po=[f"{po:04}" for po in pull_out_distance_transport_air],
      ip=[f"{ip:04}" for ip in immersion_depth],
      it=[f"{it}" for it in immersion_depth_direction],
      fp=[f"{fp:04}" for fp in surface_following_distance],
      zu=[f"{zu:04}" for zu in second_section_height],
      zr=[f"{zr:05}" for zr in second_section_ratio],
      th=f"{minimum_traverse_height_start:04}",
      te=f"{minimum_z_end_position:04}",
      dv=[f"{dv:05}" for dv in dispense_volumes],
      ds=[f"{ds:04}" for ds in dispense_speed],
      ss=[f"{ss:04}" for ss in cut_off_speed],
      rv=[f"{rv:03}" for rv in stop_back_volume],
      ta=[f"{ta:03}" for ta in transport_air_volume],
      ba=[f"{ba:04}" for ba in blow_out_air_volume],
      lm=[f"{lm}" for lm in lld_mode],
      dj=f"{side_touch_off_distance:02}",
      zo=[f"{zo:03}" for zo in dispense_position_above_z_touch_off],
      ll=[f"{ll}" for ll in clld_sensitivity],
      lv=[f"{lv}" for lv in plld_sensitivity],
      de=[f"{de:04}" for de in swap_speed],
      wt=[f"{wt:02}" for wt in settling_time],
      mv=[f"{mv:05}" for mv in mix_volume],
      mc=[f"{mc:02}" for mc in mix_cycles],
      mp=[f"{mp:03}" for mp in mix_position_from_liquid_surface],
      ms=[f"{ms:04}" for ms in mix_speed],
      mh=[f"{mh:04}" for mh in mix_surface_following_distance],
      gi=[f"{gi:03}" for gi in limit_curve_index],
      gj=tadm_algorithm,
      gk=recording_mode,
    )

  async def _dispense_in_one_move(
    self,
    use_channels: List[int],
    locations: List[Coordinate],
    lld_search_heights: List[float],
    minimum_allowed_z_position_during: List[float],
    piston_volumes: List[float],
    *,
    jets: Optional[List[bool]] = None,
    blow_outs: Optional[List[bool]] = None,
    empties: Optional[List[bool]] = None,
    minimum_traverse_height_start: Optional[float] = None,
    lld_modes: Optional[List[LLDMode]] = None,
    clld_sensitivities: Optional[List[int]] = None,
    plld_sensitivities: Optional[List[int]] = None,
    dispense_positions_above_z_touch_off: Optional[List[float]] = None,
    side_touch_off_distance: float = 0.0,
    immersion_depths: Optional[List[float]] = None,
    transport_air_volumes: Optional[List[float]] = None,
    flow_rates: Optional[List[float]] = None,
    cut_off_speeds: Optional[List[float]] = None,
    stop_back_volumes: Optional[List[float]] = None,
    surface_following_distances: Optional[List[float]] = None,
    second_section_heights: Optional[List[float]] = None,
    second_section_ratios: Optional[List[float]] = None,
    blow_out_air_volumes: Optional[List[float]] = None,
    post_mixes: Optional[List[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[List[float]] = None,
    settling_times: Optional[List[float]] = None,
    swap_speeds: Optional[List[float]] = None,
    pull_out_distances_transport_air: Optional[List[float]] = None,
    limit_curve_indices: Optional[List[int]] = None,
    tadm_monitoring: bool = False,
    tadm_storage_level: Literal["none", "errors_only", "all"] = "none",
    minimum_traverse_height_end: Optional[float] = None,
  ) -> None:
    """Dispense at each place given, the channels together, in one `C0 DS`.

    Positions and heights on the deck in mm, volumes in uL, speeds in mm/s or uL/s, times in s.
    Arguments in the order the dispense runs. No model update: `dispense` does that.

    Args:
      use_channels: which channels, 0-indexed from the back, ascending. Every list below is one
        entry per channel, in this order.
      locations: where each tip bottom goes; the z is the liquid surface when no LLD runs.
      lld_search_heights: where each LLD search starts.
      minimum_allowed_z_position_during: how low each tip bottom may go.
      piston_volumes: what each piston pushes out.
      jets: whether each dispense is a jet from above the liquid. False when None: at the surface.
      blow_outs: whether the blow-out air follows the liquid out. False when None.
      empties: whether the tip is emptied where it stands, air and all. False when None.
      minimum_traverse_height_start: tip bottom height the channels are raised to before the
        command, if below it. `default_minimum_traverse_height` when None.
      lld_modes: how each channel finds the liquid. OFF when None. PRESSURE and DUAL are for
        aspirating only. ZTOUCH finds a floor, not a liquid, and logs a warning.
      clld_sensitivities: capacitive LLD sensitivity, 1 high to 4 low. 1 when None.
      plld_sensitivities: pressure LLD sensitivity, 1 high to 4 low. 1 when None.
      dispense_positions_above_z_touch_off: dispense height above a Z touch. 0.0 when None.
      side_touch_off_distance: sideways move against the wall to shed the drop; 0 for none.
      immersion_depths: how far into the liquid each tip goes; negative is out of it. 0.0 when None.
      transport_air_volumes: air drawn after the dispense, pushed out ahead of the next. 0.0 when
        None.
      flow_rates: 120.0 when None.
      cut_off_speeds: the flow the dispense ends at. 5.0 when None.
      stop_back_volumes: drawn back after the dispense. 0.0 when None.
      surface_following_distances: how far each tip follows the rising surface. 0.0 when None.
      second_section_heights: height of each container's narrower lower section above
        `minimum_allowed_z_position_during`, for the surface following. 3.2 when None.
      second_section_ratios: that section's bottom to top ratio, in tenths. 618.0 when None.
      blow_out_air_volumes: air pushed out after the liquid, in a blow-out mode. 0.0 when None.
      post_mixes: a `Mix` per channel, mixed after the dispense, None for no mixing.
      mix_positions_from_liquid_surface: mixing depth under the surface. 0.0 when None.
      settling_times: wait after the dispense. 0.0 when None.
      swap_speeds: speed of leaving the liquid. `default_swap_speed` when None.
      pull_out_distances_transport_air: rise before drawing transport air. 10.0 when None.
      limit_curve_indices: TADM limit curve index. 0, the default curve, never trips. 0 when None.
      tadm_monitoring: TADM on (`gj`): the pressure is measured and checked against
        `limit_curve_indices`. Nothing is stored with it off.
      tadm_storage_level: which curves the TADM FIFO keeps (`gk`).
      minimum_traverse_height_end: tip bottom height at the end. `default_minimum_traverse_height`
        when None.

    Raises:
      ValueError: A list not one entry per channel, a value out of the firmware's range, an
        unreachable position, or a pressure or dual LLD mode.
      RuntimeError: A channel used carries no tip.
    """
    self._check_tadm_storage_level(
      tadm_monitoring=tadm_monitoring, tadm_storage_level=tadm_storage_level
    )
    n = len(use_channels)

    def per_channel(name: str, given: Optional[Sequence[Any]], default: Any) -> List[Any]:
      if given is None:
        return [default] * n
      if len(given) != n:
        raise ValueError(f"{name} must have one entry per channel, {n}, has {len(given)}")
      return [default if value is None else value for value in given]

    def tenths(value: float) -> int:
      return round(value * 10)

    tips: Dict[int, Tip] = {}
    for channel in use_channels:
      tip = self.get_mounted_tip(channel)
      if tip is None:
        raise RuntimeError(f"channel {channel} carries no tip; a dispense needs one")
      tips[channel] = tip
    modes = per_channel("lld_modes", lld_modes, self.LLDMode.OFF)
    for channel, mode in zip(use_channels, modes):
      if mode in (self.LLDMode.PRESSURE, self.LLDMode.DUAL):
        raise ValueError(
          f"channel {channel} asks for {mode.name}: pressure LLD is for aspirating; a dispense "
          "finds the liquid by CAPACITIVE or ZTOUCH"
        )
    on_ztouch = [ch for ch, mode in zip(use_channels, modes) if mode == self.LLDMode.ZTOUCH]
    if on_ztouch:
      logger.debug(
        "channels %s dispense on Z touch, which finds a floor, not a liquid: the tips go to the "
        "bottom and dispense there",
        on_ztouch,
      )

    places = per_channel("locations", locations, None)
    volume = per_channel("piston_volumes", piston_volumes, None)
    floor = per_channel(
      "minimum_allowed_z_position_during", minimum_allowed_z_position_during, None
    )
    search = per_channel("lld_search_heights", lld_search_heights, None)
    jet = per_channel("jets", jets, False)
    blow_out = per_channel("blow_outs", blow_outs, False)
    empty = per_channel("empties", empties, False)
    dispensing_modes = [self._get_dispensing_mode(jet[i], blow_out[i], empty[i]) for i in range(n)]
    flow = per_channel("flow_rates", flow_rates, 120.0)
    cut_off = per_channel("cut_off_speeds", cut_off_speeds, 5.0)
    stop_back = per_channel("stop_back_volumes", stop_back_volumes, 0.0)
    transport = per_channel("transport_air_volumes", transport_air_volumes, 0.0)
    blow_out_air = per_channel("blow_out_air_volumes", blow_out_air_volumes, 0.0)
    immersion = per_channel("immersion_depths", immersion_depths, 0.0)
    following = per_channel("surface_following_distances", surface_following_distances, 0.0)
    swap = per_channel("swap_speeds", swap_speeds, self.default_swap_speed)
    settling = per_channel("settling_times", settling_times, 0.0)
    clld = per_channel("clld_sensitivities", clld_sensitivities, 1)
    plld = per_channel("plld_sensitivities", plld_sensitivities, 1)
    above_touch_off = per_channel(
      "dispense_positions_above_z_touch_off", dispense_positions_above_z_touch_off, 0.0
    )
    mix_position = per_channel(
      "mix_positions_from_liquid_surface", mix_positions_from_liquid_surface, 0.0
    )
    section_height = per_channel("second_section_heights", second_section_heights, 3.2)
    section_ratio = per_channel("second_section_ratios", second_section_ratios, 618.0)
    pull_out = per_channel(
      "pull_out_distances_transport_air", pull_out_distances_transport_air, 10.0
    )
    limit_curve = per_channel("limit_curve_indices", limit_curve_indices, 0)
    mixes = per_channel("post_mixes", post_mixes, None)
    if any(m is not None and m.auto_surface_following for m in mixes):
      raise ValueError(
        "a mix's auto_surface_following is resolved by `dispense`, which knows the surface; "
        "give this layer a surface_following_distance"
      )
    mix_volume = [m.volume if m is not None else 0.0 for m in mixes]
    mix_count = [m.repetitions if m is not None else 0 for m in mixes]
    # Idle without a mix; 1.0, as legacy's dispense sends it, so the commands match.
    mix_speed = [m.flow_rate if m is not None else 1.0 for m in mixes]
    mix_following = [(m.surface_following_distance or 0.0) if m is not None else 0.0 for m in mixes]

    xs, ys, pattern = self._tip_command_positions(dict(zip(use_channels, places)))
    # Both heights are the firmware's fields, any height the tips reach: the start is a floor the
    # channels are raised to if below it, so one under them raises nothing. `dispense` travels.
    default = self.default_minimum_traverse_height
    start = default if minimum_traverse_height_start is None else minimum_traverse_height_start
    end = default if minimum_traverse_height_end is None else minimum_traverse_height_end
    for channel, tip in tips.items():
      overhang = tip.get_size_z() - tip.fitting_depth
      self._check_reachable("z", round(start + overhang, 2))
      self._check_reachable("z", round(end + overhang, 2))
    traverse_start, traverse_end = tenths(start), tenths(end)

    # A master command takes heights in tenths of a millimetre, not the Z drive's own increments.
    surfaces = [tenths(location.z) for location in places]
    floors = [tenths(z) for z in floor]
    searches = [tenths(z) for z in search]
    self._check_pipetting_settings(
      channels=use_channels,
      settings={
        "locations' z": [location.z for location in places],
        "minimum_allowed_z_position_during": floor,
        "lld_search_heights": search,
        "piston_volumes": volume,
        "flow_rates": flow,
        "cut_off_speeds": cut_off,
        "stop_back_volumes": stop_back,
        "transport_air_volumes": transport,
        "blow_out_air_volumes": blow_out_air,
        "side_touch_off_distance": [side_touch_off_distance] * n,
        "dispense_positions_above_z_touch_off": above_touch_off,
        "swap_speeds": swap,
        "settling_times": settling,
        "immersion_depths": immersion,
        "surface_following_distances": following,
        "pull_out_distances_transport_air": pull_out,
        "second_section_heights": section_height,
        "second_section_ratios": section_ratio,
        "clld_sensitivities": clld,
        "plld_sensitivities": plld,
        "mix_positions_from_liquid_surface": mix_position,
        "limit_curve_indices": limit_curve,
      },
      mixes=mixes,
    )

    try:
      await self._unchecked_fw_dispense(
        tip_pattern=pattern,
        dispensing_mode=dispensing_modes,
        x_positions=xs,
        y_positions=ys,
        minimum_height=floors,
        lld_search_height=searches,
        liquid_surface_no_lld=surfaces,
        pull_out_distance_transport_air=[tenths(v) for v in pull_out],
        immersion_depth=[abs(tenths(v)) for v in immersion],
        immersion_depth_direction=[1 if v < 0 else 0 for v in immersion],
        surface_following_distance=[tenths(v) for v in following],
        second_section_height=[tenths(v) for v in section_height],
        second_section_ratio=[tenths(v) for v in section_ratio],
        minimum_traverse_height_start=traverse_start,
        minimum_z_end_position=traverse_end,
        dispense_volumes=[tenths(v) for v in volume],
        dispense_speed=[tenths(v) for v in flow],
        cut_off_speed=[tenths(v) for v in cut_off],
        stop_back_volume=[tenths(v) for v in stop_back],
        transport_air_volume=[tenths(v) for v in transport],
        blow_out_air_volume=[tenths(v) for v in blow_out_air],
        lld_mode=[mode.value for mode in modes],
        side_touch_off_distance=tenths(side_touch_off_distance),
        dispense_position_above_z_touch_off=[tenths(v) for v in above_touch_off],
        clld_sensitivity=list(clld),
        plld_sensitivity=list(plld),
        swap_speed=[tenths(v) for v in swap],
        settling_time=[tenths(v) for v in settling],
        mix_volume=[tenths(v) for v in mix_volume],
        mix_cycles=list(mix_count),
        mix_position_from_liquid_surface=[tenths(v) for v in mix_position],
        mix_speed=[tenths(v) for v in mix_speed],
        mix_surface_following_distance=[tenths(v) for v in mix_following],
        limit_curve_index=list(limit_curve),
        tadm_algorithm=tadm_monitoring,
        recording_mode=self._TADM_STORAGE_LEVELS.index(tadm_storage_level),
      )
    finally:
      await self._record_after_command(use_channels)

  async def dispense(
    self,
    containers: Sequence[Container],
    volumes: Optional[Sequence[float]] = None,
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Union[LLDMode, Sequence[LLDMode], None] = None,
    flow_rates: Optional[Sequence[float]] = None,
    *,
    hamilton_liquid_classes: Optional[Sequence[HamiltonLiquidClass]] = None,
    jets: Optional[Sequence[bool]] = None,
    empty: Optional[Sequence[bool]] = None,
    piston_volumes: Optional[Sequence[float]] = None,
    search_speed: Optional[float] = None,
    approach_speed: Optional[float] = None,
    side_touch_off_distance: float = 0.0,
    immersion_depths: Optional[Sequence[float]] = None,
    minimum_allowed_z_positions_during: Optional[Sequence[float]] = None,
    transport_air_volumes: Optional[Sequence[float]] = None,
    cut_off_speeds: Optional[Sequence[float]] = None,
    stop_back_volumes: Optional[Sequence[float]] = None,
    surface_following_distances: Optional[Sequence[float]] = None,
    auto_surface_following: bool = False,
    second_section_heights: Optional[Sequence[float]] = None,
    second_section_ratios: Optional[Sequence[float]] = None,
    blow_out_air_volumes: Optional[Sequence[float]] = None,
    post_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[Sequence[float]] = None,
    settling_times: Optional[Sequence[float]] = None,
    swap_speeds: Optional[Sequence[float]] = None,
    pull_out_distances_transport_air: Optional[Sequence[float]] = None,
    limit_curve_indices: Optional[Sequence[int]] = None,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_grouping_tolerance: Optional[float] = None,
    resource_offsets: Optional[List[Coordinate]] = None,
    tadm_monitoring: bool = False,
    tadm_storage_level: Literal["none", "errors_only", "all"] = "none",
    jet: Optional[Sequence[bool]] = None,
    blow_out: Optional[Sequence[bool]] = None,
  ) -> None:
    """Dispense liquid into each container from a channel's tip.

    Batched as `aspirate`, one `C0 DS` per batch. Every height in the command is what is given,
    or 0: OFF takes `liquid_heights` above the cavity bottom as the surface and dispenses
    `default_immersion_depth` under it, at the cavity bottom with no immersion when None, no
    following unless given. The firmware never searches:
    CAPACITIVE searches first, as `probe_liquid_heights`, dispenses
    `default_immersion_depth` under the surface found and sets the tracker to the
    measured volume, warning when it is 20 % off; ZTOUCH touches the cavity bottom first and
    dispenses `ztouch_dispense_height_above_bottom` above it; PRESSURE
    and DUAL are for aspirating. A dispense past what a tip holds goes ahead and pushes air,
    with a warning. `volumes` with a liquid class, which corrects the piston volume and fills
    what is not given, or `piston_volumes` as given; `jets`, `blow_out_air_volumes` and `empty`
    pick the firmware's mode, a blow-out mode where the air, given or from a given class, is over
    0. The tracker books what moved per batch, before its command, committed on success; it never
    places a tip. Keyword arguments in the order the dispense runs; per-container lists in the
    containers' order.

    Args:
      containers: any number.
      volumes: liquid to put into each container, corrected by a liquid class. One of this and
        `piston_volumes`.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None.
      offsets: offset of each channel in its container, in mm. Planned when None. The z
        shifts the heights.
      liquid_heights: the surface each OFF dispense goes under, above the cavity bottom, in mm.
        The cavity bottom when None. Refused for a container with an LLD mode, whose search finds
        the surface.
      lld_mode: how the liquid, or under ZTOUCH the floor, is found, one for all or one per
        container. OFF goes under the liquid height given. PRESSURE and DUAL refuse. OFF when None;
        CAPACITIVE under `auto_surface_following`.
      flow_rates: in uL/s. The class's, else 120.0, when None.
      hamilton_liquid_classes: one per container. Looked up for the channel's tip, water, `jets`
        and `blow_out` when None.
      jets: whether each dispense is a jet from above the liquid. False when None: at the surface.
      empty: whether the tip is emptied where it stands, air and all; the model then books what
        the tip holds. False when None.
      piston_volumes: what each piston pushes out, in uL, as given. One of this and `volumes`.
      search_speed: of the driver's own search, liquid or floor, in mm/s.
        `default_lld_search_speed` when None.
      approach_speed: down to that search's start, `lp` or the top, in mm/s.
        `default_approach_speed` when None.
      side_touch_off_distance: sideways move against the wall to shed the drop, in mm; 0 for none.
      immersion_depths: how far under the surface each tip goes, in mm; negative is over it.
        `default_immersion_depth` when None, under a surface found or an OFF liquid height over 0;
        else 0.0. Capped at the floor, with a warning; ignored under ZTOUCH, with a warning.
      minimum_allowed_z_positions_during: how low each tip bottom may go, in mm on the deck. The
        cavity bottom plus the offset's z when None. Refused over the surface under OFF, unless a
        negative immersion depth holds the tip there.
      transport_air_volumes: air drawn after each dispense, in uL, pushed out ahead of the next.
        The class's, else 0.0, when None.
      cut_off_speeds: the flow each dispense ends at, in uL/s. The class's, else 5.0, when None.
      stop_back_volumes: drawn back after each dispense, in uL. The class's, else 0.0, when None.
      surface_following_distances: how far each tip follows the rising surface, in mm. 0.0 when
        None.
      auto_surface_following: follow by how far each batch's dispense raises the surface found, or
        the one at `liquid_heights` under OFF; never above the top. Refused beside a distance. An
        empty container has no surface to find: give OFF and `liquid_heights` there.
      second_section_heights: height of each container's narrower lower section, in mm. 3.2 when
        None.
      second_section_ratios: that section's bottom to top ratio, in tenths. 618.0 when None.
      blow_out_air_volumes: air pushed out after the liquid, in uL; over 0, given or from a given
        class, is a blow-out mode. The class's, else 0.0, when None.
      post_mixes: a `Mix` per container, mixed after the dispense, None for no mixing. Its auto
        surface following needs a surface, as the call's.
      mix_positions_from_liquid_surface: how far under where each tip starts it mixes, in mm, per
        container. 0.0 when None.
      settling_times: wait after the dispense, in s. The class's, else 0.0, when None.
      swap_speeds: into the liquid after a search and out of it, in mm/s. The class's, else
        `default_swap_speed`, when None.
      pull_out_distances_transport_air: rise before drawing transport air, in mm, per container.
        10.0 when None.
      limit_curve_indices: TADM limit curve index, per container. 0, the default curve, never
        trips. 0 when None.
      minimum_traverse_height_start: raise of every low channel before the first batch, in mm.
        `default_minimum_traverse_height` when None.
      minimum_traverse_height_during: the same between batches, and each batch's end height.
        `default_minimum_traverse_height` when None.
      minimum_traverse_height_end: where the tips are left, in mm. `default_minimum_traverse_height`
        when None.
      x_grouping_tolerance: X distance within which containers share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.
      tadm_monitoring: TADM on for the whole command (`gj`): the pressure is measured and
        checked against `limit_curve_indices`. Nothing is stored with it off.
      tadm_storage_level: which curves the TADM FIFO keeps (`gk`), read with `read_tadm_curves`.
        Needs `set_tadm_modes` before the tip pick-up, and `reset_tadm_limit_curves`.
      jet: deprecated, use `jets`.
      blow_out: deprecated, give `blow_out_air_volumes`.

    Raises:
      ValueError: An argument out of range, lists that do not match, both or neither of `volumes`
        and `piston_volumes`, a class beside `piston_volumes`, no class for a channel's tip, a
        liquid height beside an LLD mode, a pressure or dual LLD mode, a piston pushed past its
        bottom limit, a container without room for them, auto surface following beside a
        distance, under OFF without a liquid height, or over a surface outside the container's
        height-volume data, or `blow_out` contradicting `blow_out_air_volumes`.
      RuntimeError: A channel without a tip, or without the firmware a ZTOUCH needs, no deck, a
        container without height-volume functions under CAPACITIVE or auto surface following, no
        liquid found where the channels searched, a surface found more than 1 mm above its
        container's top, a container the search found without the room, or no floor met where
        they touched.
    """
    self._check_tadm_storage_level(
      tadm_monitoring=tadm_monitoring, tadm_storage_level=tadm_storage_level
    )
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    if jet is not None:
      warnings.warn("`jet` is deprecated, use `jets`.", DeprecationWarning, stacklevel=2)
      if jets is None:
        jets = jet
    if blow_out is not None:
      warnings.warn(
        "`blow_out` is deprecated, give `blow_out_air_volumes`.",
        DeprecationWarning,
        stacklevel=2,
      )
    deck = self._driver.deck
    if deck is None:
      raise RuntimeError("containers are placed from the deck; this driver was given none")
    n = len(containers)
    if search_speed is None:
      search_speed = self.default_lld_search_speed
    if approach_speed is None:
      approach_speed = self.default_approach_speed
    blow_out = per_container("blow_out", blow_out, n)
    blow_out_air_volumes = per_container("blow_out_air_volumes", blow_out_air_volumes, n)
    if blow_out is not None and blow_out_air_volumes is not None:
      for job, air in enumerate(blow_out_air_volumes):
        if air is not None and blow_out[job] != (air > 0):
          raise ValueError(
            f"blow_out={blow_out[job]} contradicts blow_out_air_volumes={air} for "
            f"{containers[job].name}; give only blow_out_air_volumes"
          )
    # As legacy travels: at the default height, not Z safety, unless told otherwise.
    default = self.default_minimum_traverse_height
    start = default if minimum_traverse_height_start is None else minimum_traverse_height_start
    during = default if minimum_traverse_height_during is None else minimum_traverse_height_during
    end = default if minimum_traverse_height_end is None else minimum_traverse_height_end

    modes = self._get_lld_modes(
      containers,
      lld_mode,
      auto_surface_following,
      surface_following_distances,
      liquid_heights,
      post_mixes,
      "post_mixes",
    )
    for job, mode in enumerate(modes):
      if mode in (self.LLDMode.PRESSURE, self.LLDMode.DUAL):
        raise ValueError(
          f"{containers[job].name} asks for {mode.name}: pressure LLD is for aspirating; a "
          "dispense finds the liquid by CAPACITIVE or ZTOUCH"
        )
    touched = [job for job in range(n) if modes[job] == self.LLDMode.ZTOUCH]
    searched = [job for job in range(n) if modes[job] == self.LLDMode.CAPACITIVE]
    check_volume_arguments(volumes, piston_volumes, hamilton_liquid_classes, "pushed out")

    channel_of = self._get_channel_of_each_container(n, use_channels)
    presence, tips = await self._check_channels_before_pipetting(channel_of, touched, "a dispense")
    if touched:
      logger.debug(
        "channels %s dispense on Z touch: onto the floor of %s",
        sorted({channel_of[job] for job in touched}),
        [containers[job].name for job in touched],
      )
    jets = per_container("jets", jets, n) or [False] * n
    empties = per_container("empty", empty, n) or [False] * n
    liquid, pushed, classes = get_volumes_and_classes(
      containers,
      channel_of,
      tips,
      volumes,
      piston_volumes,
      hamilton_liquid_classes,
      jets,
      blow_out or [False] * n,
    )
    # An empty pushes out whatever the tip holds: that is what moves, whatever volume was asked.
    liquid = [tips[job].tracker.volume if empties[job] else liquid[job] for job in range(n)]
    heights = per_container("liquid_heights", liquid_heights, n) or [None] * n
    mixes = per_container("post_mixes", post_mixes, n) or [None] * n

    def by_class(name: str, given: Optional[Sequence[Any]]) -> Optional[List[Any]]:
      """What is given, else what the liquid classes say, else nothing: legacy's own defaults."""
      return from_class(name, given, n, classes, DISPENSE_CLASS_ATTRIBUTES)

    per_container_settings = {
      "flow_rates": by_class("flow_rates", flow_rates),
      "transport_air_volumes": by_class("transport_air_volumes", transport_air_volumes),
      "cut_off_speeds": by_class("cut_off_speeds", cut_off_speeds),
      "stop_back_volumes": by_class("stop_back_volumes", stop_back_volumes),
      "blow_out_air_volumes": by_class("blow_out_air_volumes", blow_out_air_volumes),
      "immersion_depths": per_container("immersion_depths", immersion_depths, n),
      "mix_positions_from_liquid_surface": per_container(
        "mix_positions_from_liquid_surface", mix_positions_from_liquid_surface, n
      ),
      "second_section_heights": per_container("second_section_heights", second_section_heights, n),
      "second_section_ratios": per_container("second_section_ratios", second_section_ratios, n),
      "pull_out_distances_transport_air": per_container(
        "pull_out_distances_transport_air", pull_out_distances_transport_air, n
      ),
      "limit_curve_indices": per_container("limit_curve_indices", limit_curve_indices, n),
      "settling_times": by_class("settling_times", settling_times),
      "swap_speeds": by_class("swap_speeds", swap_speeds),
    }
    # Each piston pushes out its tip's transport air, the liquid and, in a blow-out mode, the air;
    # then draws this dispense's transport air, after an empty too. The stop-back leaves it there.
    transport_air = per_container_settings["transport_air_volumes"] or [0.0] * n
    blow_out_air = per_container_settings["blow_out_air_volumes"] or [0.0] * n
    # Air after the liquid, given or from a given class, is a blow-out mode; a looked-up class's
    # air leaves the mode as it was, and a deprecated `blow_out` still decides.
    deciding_air = blow_out_air if hamilton_liquid_classes is not None else blow_out_air_volumes
    blow_outs = blow_out or [(air or 0.0) > 0 for air in deciding_air or [None] * n]
    dispensing_modes = [
      self._get_dispensing_mode(jets[job], blow_outs[job], empties[job]) for job in range(n)
    ]
    # From where it stands, each piston has to have the travel for its dispenses, and each
    # container the room for them, cycle by cycle.
    c = self.configuration
    bottom = c.dispensing_drive_increments_to_uL(c.dispensing_drive_position_range_increments[0])
    standing = {channel: self.piston_positions[channel] for channel in channel_of}
    air = {channel: self._held_transport_air.get(channel, 0.0) for channel in channel_of}
    air_ahead: List[float] = []
    travels: List[float] = []
    room = {id(container): container.tracker.get_free_volume() for container in containers}
    for job, channel in enumerate(channel_of):
      air_ahead.append(air[channel])
      travels.append(
        air[channel] + pushed[job] + (blow_out_air[job] if dispensing_modes[job] in (1, 3) else 0.0)
      )
      air[channel] = transport_air[job]
      # Past where it stood is air, and a drive rests a few increments off zero: only the drive's
      # bottom limit stops a piston.
      if dispensing_modes[job] != 4 and standing[channel] - travels[job] < bottom - 1e-6:
        raise ValueError(
          f"channel {channel}'s piston stands at {standing[channel]:.1f} uL and cannot push out "
          f"{travels[job]:.1f} uL into {containers[job].name}: past its {bottom:.1f} uL limit"
        )
      if liquid[job] > room[id(containers[job])] + 1e-6:
        raise ValueError(
          f"{containers[job].name} has room for {room[id(containers[job])]:.1f} uL, not the "
          f"{liquid[job]:.1f} uL channel {channel} is to dispense"
        )
      standing[channel] = air[channel] + (
        0.0 if dispensing_modes[job] == 4 else standing[channel] - travels[job]
      )
      room[id(containers[job])] -= liquid[job]

    following = per_container("surface_following_distances", surface_following_distances, n)
    self._check_pipetting_settings(
      channels=channel_of,
      settings={
        **per_container_settings,
        "piston_volumes": pushed,
        "surface_following_distances": following,
        "side_touch_off_distance": [side_touch_off_distance] * n,
      },
      mixes=mixes,
    )
    given_floors = per_container(
      "minimum_allowed_z_positions_during", minimum_allowed_z_positions_during, n
    )
    floors, sent_floors, tops, searches, surfaces = self._get_pipetting_heights(
      deck,
      containers,
      offsets,
      given_floors,
      heights,
      modes,
      searched,
      per_container_settings["immersion_depths"],
    )
    tracking = does_volume_tracking()
    _, overhangs, batches = await self._prepare_batched(
      deck,
      containers,
      use_channels,
      offsets,
      x_grouping_tolerance,
      start,
      end,
      presence=presence,
    )

    async def search(batch: ChannelBatch) -> None:
      """Touch the floors and find the liquid where the batch's channels are to, model included."""
      await self._touch_floors_of_batch(
        batch,
        touched=touched,
        containers=containers,
        overhangs=overhangs,
        z_cavity_bottom=floors,
        z_top=tops,
        search_speed=search_speed,
        approach_speed=approach_speed,
        surfaces=surfaces,
        sent_floors=sent_floors,
        given_floors=given_floors,
      )
      # The tip lifts off the bottom it touched, or its orifice would be sealed on it.
      for job in batch.indices:
        if job in touched:
          surfaces[job] = round(surfaces[job] + self.ztouch_dispense_height_above_bottom, 2)
      await self._search_liquid_of_batch(
        batch,
        searched=searched,
        containers=containers,
        overhangs=overhangs,
        z_cavity_bottom=floors,
        z_start=searches,
        lld_modes=modes,
        search_speed=search_speed,
        approach_speed=approach_speed,
        surfaces=surfaces,
        sent_floors=sent_floors,
        given_floors=given_floors,
        tracking=tracking,
      )
      # The search may have found more liquid than the model had: the room is checked again.
      for channel, job in zip(batch.channels, batch.indices):
        if job in searched and liquid[job] > containers[job].tracker.get_free_volume() + 1e-6:
          raise RuntimeError(
            f"{containers[job].name} holds {containers[job].tracker.get_used_volume():.1f} uL as "
            f"measured, room for {containers[job].tracker.get_free_volume():.1f} uL, not the "
            f"{liquid[job]:.1f} uL channel {channel} is to dispense"
          )

    async def send(batch: ChannelBatch) -> None:
      """One `C0 DS` for the batch, from the heights as they stand."""
      jobs = batch.indices
      last = batch is batches[-1]
      per_channel_settings: Dict[str, Any] = {
        name: [values[job] for job in jobs]
        for name, values in per_container_settings.items()
        if values is not None
      }
      # The surfaces the tips start from are known only now, after the batch's search.
      here = [containers[job] for job in jobs]
      heights_now = [max(round(surfaces[job] - floors[job], 2), 0.0) for job in jobs]
      surfaced = [
        job
        for job in jobs
        if job in searched or (modes[job] == self.LLDMode.OFF and (heights[job] or 0.0) > 0)
      ]
      # A dispense follows the surface up: no following toward the floor.
      starts, immersion, _ = self._get_immersed_starts(
        containers,
        jobs,
        surfaced,
        touched,
        surfaces,
        sent_floors,
        per_container_settings["immersion_depths"],
        [0.0] * len(jobs),
      )
      per_channel_settings["immersion_depths"] = immersion
      # The firmware immerses only after a search of its own: the searched tips go in here, at the
      # swap speed, and the command starts from where they stand.
      swap = per_container_settings["swap_speeds"]
      await self._move_searched_tips_to_starts(
        batch.channels,
        jobs,
        searched,
        surfaces,
        starts,
        overhangs,
        [
          self.default_swap_speed if swap is None or swap[job] is None else swap[job]
          for job in jobs
        ],
      )
      down = [i for i, job in enumerate(jobs) if job in searched or job in touched]
      raised_to = start if batch is batches[0] else during
      kwargs_to_start_from_current_positions: Dict[str, Any] = {
        "minimum_traverse_height_start": min(starts[i] for i in down) if down else raised_to,
        "lld_modes": [self.LLDMode.OFF] * len(jobs),
      }
      if auto_surface_following:
        batch_following: Optional[List[float]] = self._get_auto_followings(
          here,
          [liquid[job] for job in jobs],
          heights_now,
          [tops[job] - surfaces[job] for job in jobs],
        )
      else:
        batch_following = None if following is None else [following[job] for job in jobs]
      # Only a post-mix that follows needs where the dispense left the surface.
      rises = [0.0] * len(jobs)
      for i, job in enumerate(jobs):
        mix = mixes[job]
        if mix is not None and mix.auto_surface_following:
          given = sum(liquid[j] for j in jobs if containers[j] is containers[job])
          rises[i] = max(self._get_surface_change(containers[job], heights_now[i], given), 0.0)
      mix_depth = per_container_settings["mix_positions_from_liquid_surface"] or [0.0] * n
      # A post-mix runs in the surface the dispense raised.
      batch_mixes = self._get_mix_followings(
        here,
        [mixes[job] for job in jobs],
        [height + rise for height, rise in zip(heights_now, rises)],
        [
          start + rise - mix_depth[job] - sent_floors[job]
          for start, rise, job in zip(starts, rises, jobs)
        ],
      )
      await self._dispense_in_one_move(
        batch.channels,
        [
          Coordinate(batch.x_position, batch.y_positions[ch], start)
          for ch, start in zip(batch.channels, starts)
        ],
        [searches[job] for job in jobs],
        [sent_floors[job] for job in jobs],
        [pushed[job] for job in jobs],
        jets=[jets[job] for job in jobs],
        blow_outs=[blow_outs[job] for job in jobs],
        empties=[empties[job] for job in jobs],
        side_touch_off_distance=side_touch_off_distance,
        post_mixes=batch_mixes,
        surface_following_distances=batch_following,
        minimum_traverse_height_end=end if last else during,
        tadm_monitoring=tadm_monitoring,
        tadm_storage_level=tadm_storage_level,
        **kwargs_to_start_from_current_positions,
        **per_channel_settings,
      )

    def piston_after(standing: float, job: int) -> float:
      left = 0.0 if dispensing_modes[job] == 4 else standing - travels[job]
      return float(round(left + transport_air[job], 1))

    async def run(batch: ChannelBatch) -> None:
      # The tip gives before the device pushes; a tip holding less gives what it holds, the rest
      # is air.
      await self._pipette_batch(
        batch,
        search,
        send,
        containers,
        liquid,
        givers=[tip.tracker for tip in tips],
        takers=[container.tracker for container in containers],
        shortfall_expected=[],
        air_before_liquid=air_ahead,
        piston_sign=-1,
        piston_after=piston_after,
        tracking=tracking,
        held_less_message=(
          "channel %d dispenses %.1f uL into %s from a tip holding %.1f uL; the rest is air"
        ),
        moved_before_failure_message=(
          "channel %d gave %.1f uL into %s before the command failed; the model has it"
        ),
      )
      for channel, job in zip(batch.channels, batch.indices):
        self._held_transport_air[channel] = transport_air[job]

    await self._execute_batched(run, batches, during)
