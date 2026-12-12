"""Pipettes: dual-channel pipettor ops plus per-channel discovery.

Channel-scoped topology discovery, bounds parsing, and per-channel firmware
queries live alongside tip pickup/drop and aspirate/dispense orchestration.

The firmware object tree exposes channel internals as a single template under
``MLPrepRoot.Channel Root.Channel`` (and an analogous ``MLPrepRoot.MPH Channel
Root.Channel`` for MPH). Individual physical channels share that template —
per-channel identity lives in the node-ID component of the Address. We probe
the full object tree and match children by **path prefix**
(``"<root>.Channel Root.Channel.Squeeze.SDrive"``) rather than computing node
IDs directly.
"""

from __future__ import annotations

import asyncio
import enum
import functools
import logging
import math
import struct as _struct
import warnings
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import (
  TYPE_CHECKING,
  Any,
  AsyncIterator,
  Awaitable,
  Callable,
  Collection,
  Dict,
  Generic,
  Iterable,
  List,
  Literal,
  NamedTuple,
  Optional,
  Sequence,
  Tuple,
  TypedDict,
  TypeVar,
  Union,
  cast,
)

from pylabrobot.hamilton.liquid_class_resolver import (
  ASPIRATE_CLASS_ATTRIBUTES,
  DISPENSE_CLASS_ATTRIBUTES,
  check_volume_arguments,
  from_class,
  get_volumes_and_classes,
)
from pylabrobot.hamilton.liquid_classes import HamiltonLiquidClass
from pylabrobot.hamilton.transport.tcp.commands import HoiEntryError, TCPCommand
from pylabrobot.hamilton.transport.tcp.hoi_error import HoiError
from pylabrobot.hamilton.transport.tcp.messages import HoiParamsParser, parse_into_struct
from pylabrobot.hamilton.transport.tcp.packets import Address
from pylabrobot.legacy.liquid_handling.errors import ChannelizedError
from pylabrobot.lib.liquid_handling.channel_positioning import (
  compute_nonconsecutive_channel_offsets,
)
from pylabrobot.lib.liquid_handling.liquid_height import get_liquid_height_from_volume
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
from pylabrobot.resources import Container, Coordinate, Tip, TipRack, does_volume_tracking
from pylabrobot.resources.errors import (
  HasTipError,
  NoTipError,
  TooLittleVolumeError,
)
from pylabrobot.resources.hamilton import HamiltonTip, PrepDeck, TipSize
from pylabrobot.resources.hamilton.core_grippers import HamiltonCoreGrippers
from pylabrobot.resources.n_channel_pipettes import TipMountingShaft
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.resource_state import (
  VolumeTransferIntent,
  all_channels_succeeded,
  finalize_volume_ops,
  queue_volume_transfers,
  successes_from_failed_channels,
)
from pylabrobot.resources.tip_rack import TipSpot, check_tip_racks_available
from pylabrobot.resources.trash import Trash
from pylabrobot.resources.well import CrossSectionType, Well, WellBottomType

from .. import prep_commands as PrepCmd
from ..prep_commands import PIPETTOR_OBJECT_PATH
from .x_arm import XArmConfiguration

if TYPE_CHECKING:
  from pylabrobot.resources.deck import Deck

  from ..configuration import DeviceConfiguration
  from ..master import PrepDriver

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


@dataclass
class _PipetteTransfer:
  """Private snapshot for aspirate/dispense resolution (not a public standard op)."""

  resource: Container
  tip: Tip
  volume: float
  offset: Coordinate
  liquid_height: Optional[float] = None
  flow_rate: Optional[float] = None
  blow_out_air_volume: Optional[float] = None


_OpT = TypeVar("_OpT", bound=_PipetteTransfer)


# =============================================================================
# Shared pure helpers (also imported by Head8)
# =============================================================================


def fill_in_defaults(val: Optional[List[_T]], default: List[_T]) -> List[_T]:
  """Convert optional per-channel overrides into a full list matching ``default`` length."""
  if val is None:
    return default
  if len(val) != len(default):
    raise ValueError(f"Value length must equal num operations ({len(default)}), but is {len(val)}")
  return [v if v is not None else d for v, d in zip(val, default)]


def default_lld_params(
  effective_lld: bool,
  p_lld: Optional[PrepCmd.PLldParameters] = None,
  c_lld: Optional[PrepCmd.CLldParameters] = None,
  *,
  lld_mode: Optional[Pipettes.LLDMode] = None,
) -> Pipettes._LldDefaults:
  """Build resolved pLLD / cLLD defaults.

  With LLD active, cLLD gets non-default parameters so the firmware triggers detection; pLLD stays
  on firmware defaults unless given.

  Args:
    effective_lld: Whether this call uses any LLD seek.
    p_lld: Caller override for pressure LLD parameters; required for PRESSURE and DUAL.
    c_lld: Caller override for capacitive LLD parameters.
    lld_mode: Which LLD mode the call resolved to.

  Raises:
    ValueError: If a pressure mode has no `p_lld`, or a non-default `p_lld` seeks outside 1 to
      630 uL/s.
  """
  if p_lld is not None and not p_lld.default_values:
    if not 1.0 <= p_lld.dispenser_seek_speed <= 630.0:
      raise ValueError(
        f"p_lld dispenser_seek_speed must be 1 to 630 uL/s, is {p_lld.dispenser_seek_speed}"
      )
  resolved_p = p_lld or PrepCmd.PLldParameters.default()
  if not effective_lld:
    resolved_c = c_lld or PrepCmd.CLldParameters.default()
    return Pipettes._LldDefaults(p_lld=resolved_p, c_lld=resolved_c)

  pressure = (Pipettes.LLDMode.PRESSURE, Pipettes.LLDMode.DUAL)
  if lld_mode is not None and lld_mode in pressure and p_lld is None:
    raise ValueError(
      f"{lld_mode.name} LLD needs p_lld with a dispenser seek speed of 1 to 630 uL/s"
    )
  resolved_c = c_lld or PrepCmd.CLldParameters(
    default_values=False,
    sensitivity=3,
    clot_check_enable=False,
    z_clot_check=0.0,
    detect_mode=0,
  )
  return Pipettes._LldDefaults(p_lld=resolved_p, c_lld=resolved_c)


def lld_for_well(
  effective_lld: bool, lld: Optional[PrepCmd.LldParameters], top_of_well_z: float
) -> PrepCmd.LldParameters:
  """Per-channel LLD seek parameters from caller override or well geometry."""
  if effective_lld and lld is None:
    return PrepCmd.LldParameters(
      default_values=False,
      search_start_position=top_of_well_z,
      channel_speed=5.0,
      z_submerge=2.0,
      z_out_of_liquid=0.0,
    )
  return lld or PrepCmd.LldParameters.default()


def segments_to_cone_geometry(
  segments: list[PrepCmd.SegmentDescriptor], fallback_radius: float
) -> Tuple[float, float, float]:
  """Convert v2 frustum segments to v1 cone model (tube_radius, cone_height, cone_bottom_radius)."""
  if not segments:
    return (fallback_radius, 0.0, 0.0)
  total_height = sum(s.height for s in segments)
  if total_height <= 0:
    return (fallback_radius, 0.0, 0.0)
  weighted_area = sum(s.height * (s.area_top + s.area_bottom) / 2.0 for s in segments)
  avg_area = weighted_area / total_height
  tube_radius = math.sqrt(avg_area / math.pi)
  bot = segments[0]
  if abs(bot.area_bottom - bot.area_top) > 1e-6:
    cone_height = bot.height
    cone_bottom_radius = math.sqrt(bot.area_bottom / math.pi)
  else:
    cone_height = 0.0
    cone_bottom_radius = 0.0
  return (tube_radius, cone_height, cone_bottom_radius)


def patch_common_with_cone(
  common: PrepCmd.CommonParameters, segments: list[PrepCmd.SegmentDescriptor]
) -> PrepCmd.CommonParameters:
  """Return CommonParameters with cone geometry derived from segments (v2→v1 downgrade)."""
  if len(segments) > 1:
    logger.warning(
      "v1 command selected: collapsing %d container segments into single cone approximation. "
      "Liquid following accuracy may be reduced for complex container geometries.",
      len(segments),
    )
  tube_r, cone_h, cone_br = segments_to_cone_geometry(segments, common.tube_radius)
  return PrepCmd.CommonParameters(
    default_values=common.default_values,
    empty=common.empty,
    z_minimum=common.z_minimum,
    z_final=common.z_final,
    z_liquid_exit_speed=common.z_liquid_exit_speed,
    liquid_volume=common.liquid_volume,
    liquid_speed=common.liquid_speed,
    transport_air_volume=common.transport_air_volume,
    tube_radius=tube_r,
    cone_height=cone_h,
    cone_bottom_radius=cone_br,
    settling_time=common.settling_time,
    additional_probes=common.additional_probes,
  )


def channels_named(channels: Sequence[int]) -> str:
  """The channels, as an error names them: "channel 0", or "channels 0 and 1"."""
  named = [str(channel) for channel in channels]
  if len(named) == 1:
    return f"channel {named[0]}"
  return f"channels {', '.join(named[:-1])} and {named[-1]}"


def _get_move_to_safe_z_position_after(
  move_to_safe_z_position_after: bool, move_channels_to_safe_pos_after: Optional[bool]
) -> bool:
  """`move_to_safe_z_position_after`, or the deprecated `move_channels_to_safe_pos_after`."""
  if move_channels_to_safe_pos_after is None:
    return move_to_safe_z_position_after
  warnings.warn(
    "`move_channels_to_safe_pos_after` is deprecated, use `move_to_safe_z_position_after`.",
    DeprecationWarning,
    stacklevel=3,
  )
  return move_channels_to_safe_pos_after


def resolve_command_version(
  supports_v2: Optional[bool],
  use_v1_flag: bool,
  override: Optional[Literal["v1", "v2"]],
  *,
  v2_error_hint: str = "v2 commands are not supported by this firmware.",
) -> bool:
  """Resolve whether to use v2 commands for a pipetting call. Returns True for v2.

  Resolution order:
  1. Per-call ``override`` ("v1" / "v2") — takes precedence.
  2. Backend-level ``use_v1_flag`` / ``supports_v2`` probe result from setup.
  """
  if override == "v1":
    return False
  if override == "v2":
    if supports_v2 is False:
      raise ValueError(v2_error_hint)
    return True
  return supports_v2 is True


# LLD command read-timeout budget (shared by head8 and pipettes).
# Floor matches PrepDriver.default_read_timeout so LLD never undercuts a
# non-LLD command. Pad covers XY approach, settle, and dual-channel work
# that is not in the vertical seek alone.
LLD_READ_TIMEOUT_PAD_S: float = 30.0
LLD_READ_TIMEOUT_FLOOR_S: float = 60.0


def lld_seek_timeout(
  lld_params: PrepCmd.LldParameters,
  z_minimum: float,
  *,
  approach_from_z: Optional[float] = None,
) -> Optional[float]:
  """Read timeout (s) for an LLD aspirate/dispense, or None if not applicable.

  Both head8 and pipettes use this same budget:

  1. **Travel** — vertical distance from ``approach_from_z`` (or the seek
     start when omitted) down to ``z_minimum``, timed at ``channel_speed``.
     Using seek speed for the whole descent is a deliberate overestimate;
     the real approach is faster.
  2. **Pad** — ``LLD_READ_TIMEOUT_PAD_S`` for XY, settle, and dual-channel
     work outside that Z travel.
  3. **Floor** — at least ``LLD_READ_TIMEOUT_FLOOR_S`` so a shallow well
     cannot produce a shorter wait than a non-LLD command.
  """
  if lld_params.channel_speed <= 0:
    return None
  speed: float = float(lld_params.channel_speed)
  search_start: float = float(lld_params.search_start_position)
  top: float = (
    search_start if approach_from_z is None else max(search_start, float(approach_from_z))
  )
  distance: float = top - float(z_minimum)
  if distance <= 0:
    return None
  return max(distance / speed + LLD_READ_TIMEOUT_PAD_S, LLD_READ_TIMEOUT_FLOOR_S)


def get_mix_parameters(
  pre_mixes: Optional[Sequence[Optional[Mix]]],
  n: int,
  mix_positions_from_liquid_surface: Optional[Sequence[float]] = None,
) -> List[PrepCmd.MixParameters]:
  """One mix block per container; the default, which mixes nothing, where there is no `Mix`.

  Args:
    pre_mixes: a `Mix` per container, None for none.
    n: how many containers.
    mix_positions_from_liquid_surface: mixing depth under the aspirate height, in mm, per
      container. 0.0 when None.

  Returns:
    One mix block per container, in the containers' order.

  Raises:
    ValueError: If a list and the containers differ in number, or a `Mix` repeats fewer than 1 or
      more than 255 times.
  """
  mixes = list(pre_mixes) if pre_mixes is not None else [None] * n
  if len(mixes) != n:
    raise ValueError(f"pre_mixes length must match containers ({n})")
  depths = fill_in_defaults(
    None if mix_positions_from_liquid_surface is None else list(mix_positions_from_liquid_surface),
    [0.0] * n,
  )
  blocks: List[PrepCmd.MixParameters] = []
  for m, depth in zip(mixes, depths):
    if m is None:
      blocks.append(PrepCmd.MixParameters.default())
      continue
    if not 1 <= m.repetitions <= 255:
      raise ValueError(f"a Mix repeats 1 to 255 times, is {m.repetitions}")
    blocks.append(
      PrepCmd.MixParameters(
        default_values=False,
        z_offset=depth,
        volume=m.volume,
        cycles=m.repetitions,
        speed=m.flow_rate,
      )
    )
  return blocks


def _effective_radius(resource) -> float:
  """Effective radius for PrepCmd.CommonParameters.tube_radius.

  For circular wells uses the actual radius; for rectangular wells computes the
  radius of a circle with equivalent area so tube_radius is meaningful to the
  firmware's conical liquid-following model.
  """
  if isinstance(resource, Well) and resource.cross_section_type == CrossSectionType.RECTANGLE:
    return float(math.sqrt(resource.get_size_x() * resource.get_size_y() / math.pi))
  return float(resource.get_size_x() / 2)


# Containers already warned about following a V- or U-bottom as a cylinder, by name.
_warned_cylinder_fallback: set = set()

# The most segments one channel has been sent and the device took; 150 were refused (0x0011).
MAX_CONTAINER_SEGMENTS = 9


def _merge_segments(
  segments: Sequence[PrepCmd.SegmentDescriptor], limit: int = MAX_CONTAINER_SEGMENTS
) -> list[PrepCmd.SegmentDescriptor]:
  """The segments with neighbours of one area joined, then the closest pairs until `limit` are left.

  A joined pair keeps its volume: its area is their volume over their height.

  Args:
    segments: bottom up, each of constant area.
    limit: how many segments may be left.

  Returns:
    At most `limit` segments over the same height, holding the same volume.
  """
  merged = list(segments)

  def join(i: int) -> None:
    a, b = merged[i], merged[i + 1]
    height = a.height + b.height
    area = (a.area_bottom * a.height + b.area_bottom * b.height) / height
    merged[i : i + 2] = [PrepCmd.SegmentDescriptor(area_top=area, area_bottom=area, height=height)]

  i = 0
  while i < len(merged) - 1:
    if math.isclose(merged[i].area_bottom, merged[i + 1].area_bottom, rel_tol=1e-9):
      join(i)
    else:
      i += 1
  while len(merged) > limit:
    differences = [
      abs(merged[i].area_bottom - merged[i + 1].area_bottom) for i in range(len(merged) - 1)
    ]
    join(differences.index(min(differences)))
  return merged


def _get_profile_segments(resource: object) -> list[PrepCmd.SegmentDescriptor]:
  """A container's cross-section as firmware segments, bottom up from the cavity bottom.

  One step per `height_volume_data` knot interval; else one per 0.5 mm of cavity depth from its
  height-volume functions; else its footprint as one cylinder. Steps of one area are joined, and
  the closest pairs, until `MAX_CONTAINER_SEGMENTS` are left.

  Args:
    resource: the container.

  Returns:
    The segments, each of constant area (dV/dh, in mm2); [] for a shape it cannot tell.

  Raises:
    ValueError: If the volume does not rise with height.
  """
  if not isinstance(resource, Container):
    return []
  try:
    depth = resource.get_size_z() - resource.material_z_thickness
  except NotImplementedError:
    depth = resource.get_size_z()
  if resource.height_volume_data:
    knots = sorted(resource.height_volume_data.items())
  elif resource.supports_compute_height_volume_functions():
    steps = max(1, math.ceil(depth / 0.5))
    heights = [depth * i / steps for i in range(steps + 1)]
    knots = [(h, resource.compute_volume_from_height(h)) for h in heights]
  else:
    cross_section = resource.cross_section_type if isinstance(resource, Well) else None
    if cross_section == CrossSectionType.CIRCLE:
      area = math.pi * (resource.get_size_x() / 2) ** 2
    elif cross_section == CrossSectionType.RECTANGLE:
      area = resource.get_size_x() * resource.get_size_y()
    else:
      return []
    bottom = resource.bottom_type if isinstance(resource, Well) else None
    if (
      bottom in (WellBottomType.V, WellBottomType.U)
      and resource.name not in _warned_cylinder_fallback
    ):
      _warned_cylinder_fallback.add(resource.name)
      logger.warning(
        "%s has a %s-bottom but no height-volume data, so the tip follows it as a cylinder",
        resource.name,
        bottom.value,
      )
    return [PrepCmd.SegmentDescriptor(area_top=area, area_bottom=area, height=depth)]
  segments = []
  for (h0, v0), (h1, v1) in zip(knots, knots[1:]):
    if h1 <= h0:
      continue
    if v1 <= v0:
      raise ValueError(f"{resource.name}: the volume does not rise between {h0} and {h1} mm")
    area = (v1 - v0) / (h1 - h0)
    segments.append(PrepCmd.SegmentDescriptor(area_top=area, area_bottom=area, height=h1 - h0))
  return _merge_segments(segments)


def _get_profile_drop(
  segments: Sequence[PrepCmd.SegmentDescriptor], liquid_height: float, volume: float
) -> float:
  """How far a surface sinks through the segments when `volume` leaves, in mm.

  Args:
    segments: bottom up from the cavity bottom; the top one extends upwards.
    liquid_height: above the cavity bottom, in mm.
    volume: drawn, in uL.

  Returns:
    The drop, down to the cavity bottom at most.
  """
  bases = [0.0]
  for segment in segments[:-1]:
    bases.append(bases[-1] + segment.height)
  height, left, drop = liquid_height, volume, 0.0
  for base, segment in reversed(list(zip(bases, segments))):
    if height <= base:
      continue
    room = (height - base) * segment.area_bottom
    if left <= room:
      return drop + left / segment.area_bottom
    left -= room
    drop += height - base
    height = base
  return drop


def _scale_areas(
  segments: Sequence[PrepCmd.SegmentDescriptor], scale: float
) -> list[PrepCmd.SegmentDescriptor]:
  """The segments with every area multiplied by `scale`."""
  return [
    PrepCmd.SegmentDescriptor(
      area_top=s.area_top * scale, area_bottom=s.area_bottom * scale, height=s.height
    )
    for s in segments
  ]


def _cut_profile(
  segments: Sequence[PrepCmd.SegmentDescriptor], start: float
) -> list[PrepCmd.SegmentDescriptor]:
  """The profile from `start` up, as the firmware counts it: its segment 0 begins at `z_minimum`.

  Args:
    segments: bottom up from the cavity bottom.
    start: `z_minimum` above the cavity bottom, in mm; below it, the first segment is extended.

  Returns:
    The segments from `start` up.

  Raises:
    ValueError: If `start` lies at or above the top of the profile.
  """
  if start <= 0:
    first = segments[0]
    extended = PrepCmd.SegmentDescriptor(
      area_top=first.area_top, area_bottom=first.area_bottom, height=first.height - start
    )
    return [extended, *segments[1:]]
  base = 0.0
  for index, segment in enumerate(segments):
    top = base + segment.height
    if top > start:
      shortened = PrepCmd.SegmentDescriptor(
        area_top=segment.area_top, area_bottom=segment.area_bottom, height=top - start
      )
      return [shortened, *segments[index + 1 :]]
    base = top
  raise ValueError(f"z_minimum {start} mm above the cavity bottom lies above the profile")


def _get_container_segments(
  resource: object,
  liquid_height: Optional[float] = None,
  piston_volume: Optional[float] = None,
  surface_following_distance: Optional[float] = None,
  profile_start: float = 0.0,
) -> list[PrepCmd.SegmentDescriptor]:
  """The segments the firmware follows the surface by, for one channel's container.

  Args:
    resource: the container.
    liquid_height: above the cavity bottom, in mm, where the draw starts. Needed with a distance.
    piston_volume: what the piston moves, in uL. Needed with a distance.
    surface_following_distance: how far the tip is to sink, in mm. None follows the profile as it
      is; 0 returns no segments, for the caller to send with `tube_radius` 0.
    profile_start: `z_minimum` above the cavity bottom, in mm, where the firmware's segment 0 begins.

  Returns:
    The profile from `profile_start` up; with a distance, its areas scaled so the tip sinks that.

  Raises:
    ValueError: If a distance is negative or given without the height and volume, or the profile
      draws nothing.
  """
  segments = _get_profile_segments(resource)
  if segments:
    segments = _cut_profile(segments, profile_start)
  if surface_following_distance is None or not segments:
    return segments
  if surface_following_distance < 0:
    raise ValueError(
      f"surface_following_distance must be at least 0, is {surface_following_distance}"
    )
  if surface_following_distance == 0:
    return []
  if liquid_height is None or piston_volume is None:
    raise ValueError("a surface following distance needs the liquid height and piston volume")
  above_start = liquid_height - profile_start
  if _get_profile_drop(segments, above_start, piston_volume) <= 0:
    raise ValueError(f"nothing is drawn from {liquid_height} mm, so there is no drop to scale")
  # Scaled areas change which heights the draw spans, so the scale is solved, not divided out.
  low, high = 1e-4, 1e4
  for _ in range(80):
    scale = math.sqrt(low * high)
    drop = _get_profile_drop(_scale_areas(segments, scale), above_start, piston_volume)
    low, high = (scale, high) if drop > surface_following_distance else (low, scale)
  return _scale_areas(segments, math.sqrt(low * high))


class _WellGeometry(NamedTuple):
  """Absolute Z positions derived from well geometry."""

  well_bottom: float
  liquid_surface: float
  top_of_well: float
  z_air: float


def _absolute_z_from_well(
  resource,
  deck: "Deck",
  liquid_height: Optional[float] = None,
  offset_z: float = 0.0,
  z_air_margin_mm: float = 2.0,
) -> _WellGeometry:
  """Compute absolute Z values from well/container geometry for aspirate/dispense.

  Args:
    resource: Well or Container with get_size_z().
    deck: the deck the Z values are measured from, which is what the firmware counts from.
    liquid_height: Distance from well bottom to liquid surface (mm). None = 0.
    offset_z: Additional Z applied to the bottom position (e.g. from op.offset.z).
    z_air_margin_mm: Clearance above well opening for z_air (approach/exit height).

  Returns:
    _WellGeometry with well_bottom, liquid_surface, top_of_well, z_air.
  """
  if not isinstance(resource, Container):
    raise ValueError(
      "Resource must have get_size_z() to derive absolute Z (e.g. a Well or Container). "
      "Pass z_minimum, z_fluid, z_air explicitly for this operation."
    )
  loc = resource.get_location_wrt(deck, "c", "c", "cavity_bottom")
  well_bottom_z = loc.z + offset_z
  liquid_surface_z = well_bottom_z + (liquid_height or 0.0)
  top_of_well_z = resource.get_location_wrt(deck, "c", "c", "t").z
  z_air_z = top_of_well_z + z_air_margin_mm
  return _WellGeometry(well_bottom_z, liquid_surface_z, top_of_well_z, z_air_z)


@dataclass
class PipetteConfiguration:
  """What a single pipetting channel reports about itself.

  Read off the channel at setup. Every field is None until it has been read.
  """

  firmware_version: Optional[str] = None
  """What the channel's node runs, from its NodeInformation."""
  x_range: Optional[Tuple[float, float]] = None
  """The X window the channel reaches, in mm, lowest first. From GetChannelBounds."""
  y_range: Optional[Tuple[float, float]] = None
  """The Y window the channel reaches, in mm, lowest first. From GetChannelBounds."""
  z_range: Optional[Tuple[float, float]] = None
  """The Z window the channel reaches, in mm, lowest first. From GetChannelBounds."""


@dataclass
class PipettesConfiguration:
  """Configuration for the pipetting channels, and for each channel in turn.

  `channels` holds what each individual channel reports. It is empty until setup has counted the
  channels; only the device reports how many there are.
  """

  # -- how the caller wants them driven --
  use_v1_aspirate_dispense: bool = False
  """Whether to aspirate and dispense with the v1 commands (cmd 1-6) rather than the v2 ones."""

  # -- what the device holds --
  z_drive_acceleration: float = 800.0
  """What each channel's Z drive holds as its acceleration, in mm/s2: read with `ZDrive.GetAcceleration` on
  PRPAA1087 (V1.2.2). The driver reads the drives themselves; a simulated device answers with this."""

  # -- what the pipettor answered --
  supports_v2_pipetting: Optional[bool] = None
  """Whether the pipettor carries the v2 aspirate/dispense commands. None until probed; False when
  the probe was skipped for v1."""
  v2_pipetting_command_ids: Tuple[int, ...] = (38, 39, 40, 41, 42, 43)
  """The v2 aspirate/dispense command ids, on the pipettor's interface 1."""

  # -- device facts --
  x_reference_anchor: str = "c"
  """Along X the channels sit at the gantry's reported position: centred across the channel."""
  y_reference_anchor: str = "c"
  z_reference_anchor: str = "b"
  """Along Z the positions refer to the end of the tip mounting shaft. A channel carrying a shaft is
  anchored on the shaft's end rather than on this, which then applies only to one that carries none."""
  channel_width: float = 8.9826
  """How wide to model a channel, in mm. Not reported by the Prep: the width the STAR's channels
  report."""
  channel_size_z: float = 140.0
  """How tall to model a channel, in mm. Not reported by the Prep: the height the STAR models its
  channels at."""
  channel_model: str = "hamilton_star_pipette_channel"
  """Which 3D model draws a channel."""
  z_speed_range: Tuple[float, float] = (10.0, 142.0)
  """The Z speeds a `MoveZAbsolute` is sent at, in mm/s, lowest first. The top is the drive's own
  speed, fitted from timed moves; the bottom the slowest sent to date. The firmware reports neither,
  and where it refuses is not yet read."""
  default_y_ranges: Tuple[Tuple[float, float], ...] = ((0.0, 385.0), (-9.0, 376.0))
  """The Y window each channel reaches when its device reports none, in mm, lowest first, by channel back to
  front. A legacy Prep's without an 8-channel head: what GetChannelBounds reports on PRPAA1087 (V1.2.2) and
  PRPBD1394 (V3.0.20). Setup replaces a channel's window with the one its device reports. Not applied on a
  device with an 8-channel head, which rides the same Y rail and leaves both channels less reach."""
  channels: List[PipetteConfiguration] = field(default_factory=list)
  """One entry per channel, in channel order."""

  def default_y_range(self, channel: int) -> Optional[Tuple[float, float]]:
    """The Y window `default_y_ranges` gives a channel, 0-indexed from the back, or None when it gives none."""
    return self.default_y_ranges[channel] if 0 <= channel < len(self.default_y_ranges) else None

  def check_channels_agree(self) -> None:
    """Warn if the channels are not all running the same firmware.

    Channels are replaced individually. A device repaired piecemeal is the case this catches.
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
    logger.warning("the pipetting channels are not all on the same firmware (%s)", reported)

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
      self.channels.extend(
        PipetteConfiguration(y_range=self.default_y_range(i)) for i in range(num_channels)
      )
    elif len(self.channels) != num_channels:
      raise ValueError(f"configuration has {len(self.channels)} channels, expected {num_channels}")


class ChannelBounds(TypedDict):
  """Firmware-reported movement limits for one pipettor channel (mm)."""

  x_min: float
  x_max: float
  y_min: float
  y_max: float
  z_min: float
  z_max: float


# ---------------------------------------------------------------------------
# PipetteChannel — thin per-channel facade owned by Pipettes.channels
# ---------------------------------------------------------------------------


class PipetteChannel:
  """Per-channel facade: drive addresses, movement bounds, firmware-version queries.

  Instances are constructed by :meth:`Pipettes.discover` during :meth:`PrepDriver.setup`
  and exposed as ``prep.pipettes.channels[i]`` (or the dual-channel peer).
  """

  def __init__(
    self,
    *,
    index: int,
    driver: "PrepDriver",
    sleeve_sensor: Optional[Address] = None,
    zdrive: Optional[Address] = None,
    node_info: Optional[Address] = None,
    bounds: Optional[ChannelBounds] = None,
    yaxis: Optional[Address] = None,
    ydrive: Optional[Address] = None,
    calibration: Optional[Address] = None,
    clld: Optional[Address] = None,
    zaxis: Optional[Address] = None,
    tadm: Optional[Address] = None,
    ddrive: Optional[Address] = None,
  ) -> None:
    self.index = index
    self._driver = driver
    self.sleeve_sensor = sleeve_sensor
    self.zdrive = zdrive
    self.node_info = node_info
    self.yaxis = yaxis
    self.ydrive = ydrive
    self.calibration = calibration
    self.clld = clld
    self.zaxis = zaxis
    self.tadm = tadm
    self.ddrive = ddrive
    self.bounds = bounds  # x_min..z_max from firmware, or None if unavailable

  def __repr__(self) -> str:
    return (
      f"PipetteChannel(index={self.index}, node_info={self.node_info!r}, "
      f"bounds={'set' if self.bounds else 'unset'})"
    )

  async def request_firmware_version(self) -> Optional[str]:
    """Per-channel firmware version string (NodeInformation cmd=8).

    Serial number is intentionally not exposed here — NodeInformation's
    GetSerialNumber endpoint is unpopulated on shipped instruments, and the
    canonical instrument serial (pipettor module) is already surfaced via
    :meth:`PrepDriver.request_device_serial_number`.
    """
    if self.node_info is None:
      return None
    return await self._driver.request_firmware_string(self.node_info, method_id=8, interface_id=1)

  async def _request_y_drive_position(self) -> float:
    """Read the raw drive position for internal axis-offset calculations."""
    if self.ydrive is None:
      raise RuntimeError(f"channel {self.index} has no Y drive in the firmware tree")
    response = await self._driver.send_command(PrepCmd.PrepYDriveGetPosition(dest=self.ydrive))
    return float(response.position)

  async def request_y_drive_position(self) -> float:
    """Request this channel's Y drive position.

    Returns:
      The position in the Y drive's own frame, in mm.

    Raises:
      RuntimeError: If the channel has no Y drive.
    """
    return round(await self._request_y_drive_position(), 2)

  async def _request_z_drive_position(self) -> float:
    """Read the raw drive position for internal axis-offset calculations."""
    if self.zdrive is None:
      raise RuntimeError(f"channel {self.index} has no Z drive in the firmware tree")
    response = await self._driver.send_command(PrepCmd.PrepZDriveGetPosition(dest=self.zdrive))
    return float(response.position)

  async def request_z_drive_position(self) -> float:
    """Request this channel's Z drive position.

    Returns:
      The position in the Z drive's own frame, in mm.

    Raises:
      RuntimeError: If the channel has no Z drive.
    """
    return round(await self._request_z_drive_position(), 2)

  async def request_z_drive_pwm(self) -> int:
    """Request this channel's Z drive PWM, the limit on how hard it pushes.

    Returns:
      The PWM, 0 to 125.

    Raises:
      RuntimeError: If the channel has no Z drive.
    """
    if self.zdrive is None:
      raise RuntimeError(f"channel {self.index} has no Z drive in the firmware tree")
    response = await self._driver.send_command(PrepCmd.PrepZDriveGetPwm(dest=self.zdrive))
    return int(response.value)

  @asynccontextmanager
  async def _temporary_z_drive_pwm(self, value: Optional[int]) -> AsyncIterator[None]:
    """Run the enclosed block with this channel's Z drive PWM at `value`, then put it back.

    Args:
      value: the PWM to hold, or None to leave the drive as it is.

    Raises:
      RuntimeError: If the channel has no Z drive.
    """
    if value is None:
      yield
      return
    if self.zdrive is None:
      raise RuntimeError(f"channel {self.index} has no Z drive in the firmware tree")
    held = await self.request_z_drive_pwm()
    await self._driver.send_command(PrepCmd.PrepZDriveSetPwm(dest=self.zdrive, value=value))
    try:
      yield
    finally:
      try:
        await self._driver.send_command(PrepCmd.PrepZDriveSetPwm(dest=self.zdrive, value=held))
      except Exception:
        logger.warning(
          "could not put channel %d's Z drive PWM back to %d", self.index, held, exc_info=True
        )

  @asynccontextmanager
  async def clld_detection(self, detect_mode: int, sensitivity: int) -> AsyncIterator[None]:
    """Run the enclosed block with this channel's continuous cLLD detection on.

    Args:
      detect_mode: cLLD detect mode.
      sensitivity: cLLD sensitivity.

    Raises:
      RuntimeError: If the channel has no Calibration object.
    """
    if self.calibration is None:
      raise RuntimeError(f"channel {self.index} has no Calibration object in the firmware tree")
    await self._driver.send_command(
      PrepCmd.PrepChannelStartCLldDetection(
        dest=self.calibration, detect_mode=detect_mode, sensitivity=sensitivity
      )
    )
    try:
      yield
    finally:
      await self._driver.send_command(PrepCmd.PrepChannelStopCLldDetection(dest=self.calibration))

  async def request_clld_detected(self) -> bool:
    """Request whether this channel's cLLD detected since its detection was last started.

    Returns:
      True when it detected.

    Raises:
      RuntimeError: If the channel has no CLld object.
    """
    if self.clld is None:
      raise RuntimeError(f"channel {self.index} has no CLld object in the firmware tree")
    status = await self._driver.send_command(PrepCmd.PrepCLldGetStatus(dest=self.clld))
    return any(status.detected)

  def _require_tadm(self) -> Address:
    """This channel's Tadm object.

    Raises:
      RuntimeError: If the channel has no Tadm object.
    """
    if self.tadm is None:
      raise RuntimeError(f"channel {self.index} has no Tadm object in the firmware tree")
    return self.tadm

  def _require_ddrive(self) -> Address:
    """This channel's dispensing drive, `Dispenser.DDrive`.

    Raises:
      RuntimeError: If the channel has no dispensing drive.
    """
    if self.ddrive is None:
      raise RuntimeError(f"channel {self.index} has no dispensing drive in the firmware tree")
    return self.ddrive

  async def request_tadm_pressure(self) -> int:
    """Request this channel's live TADM pressure.

    Returns:
      The pressure in the sensor's counts, as the device gives it.

    Raises:
      RuntimeError: If the channel has no Tadm object.
    """
    response = await self._driver.send_command(
      PrepCmd.PrepTadmGetPressure(dest=self._require_tadm())
    )
    return int(response.pressure[0])

  async def request_tadm_status(self) -> PrepCmd.PrepTadmGetStatus.Response:
    """Request this channel's TADM buffer: entries held, its size, its sample rate.

    Raises:
      RuntimeError: If the channel has no Tadm object.
    """
    return await self._driver.send_command(PrepCmd.PrepTadmGetStatus(dest=self._require_tadm()))


# =============================================================================
# Pipettes — channel indices and deck routing
# =============================================================================


def _build_pipettor_gantry_move_parameters(
  x: float,
  channels: List[int],
  y: Union[float, List[float]],
  z: Union[float, List[float]],
  channel_order: Sequence[int] = PrepCmd.channel_order_legacy_prep,
) -> PrepCmd.GantryMoveXYZParameters:
  """Build :class:`~prep_commands.GantryMoveXYZParameters` for PipettorRoot move commands.

  Only ``FrontChannel`` and ``RearChannel`` may appear in ``axis_parameters``. MPH
  gantry moves must use :class:`~prep_commands.MphMoveToPosition` instead.
  """
  axis_parameters: List[PrepCmd.ChannelYZMoveParameters] = []
  for i, ch in enumerate(channels):
    y_i = y[i] if isinstance(y, list) else y
    z_i = z[i] if isinstance(z, list) else z
    if not 0 <= ch < len(channel_order) or channel_order[ch] == PrepCmd.ChannelIndex.MPHChannel:
      raise ValueError(
        f"Pipettor gantry move does not support channel index {ch}. "
        "MPH motion uses Head8 / MphMoveToPosition on MLPrepRoot.MphRoot.MPH."
      )
    enum_ch = channel_order[ch]
    axis_parameters.append(
      PrepCmd.ChannelYZMoveParameters(
        default_values=False, channel=enum_ch, y_position=y_i, z_position=z_i
      )
    )
  return PrepCmd.GantryMoveXYZParameters(
    default_values=False, gantry_x_position=x, axis_parameters=axis_parameters
  )


# Channel index -> deck waste resource name (PrepDeck: waste_rear, waste_front, waste_mph)
# How far a Hamilton standard channel tip sits on the stop disc, in mm.
TIP_FITTING_DEPTH = 8.0

# How far in front of the 8-channel head's probe 0 the device keeps the rear channel, in mm, as
# measured: the head shares the channels' X, so Y keeps them apart.
HEAD8_CLEARANCE_Y = 73.0

_CHANNEL_TO_WASTE_NAME = {
  0: "waste_rear",
  1: "waste_front",
  2: "waste_mph",
}

# Expected root name from discovery; validated at setup().
_EXPECTED_ROOT = "MLPrepRoot"


@dataclass(frozen=True)
class _AspirateChannelKit:
  """Pre-resolved per-channel values for one aspirate channel.

  Built by ``_aspirate_in_one_move``; the variant (LLD x monitoring
  x v1/v2) only decides which fields get assembled into which wire dataclass.
  """

  channel: int
  aspirate: PrepCmd.AspirateParameters
  common: PrepCmd.CommonParameters
  segments: list[PrepCmd.SegmentDescriptor]
  no_lld: PrepCmd.NoLldParameters
  lld: PrepCmd.LldParameters
  p_lld: PrepCmd.PLldParameters
  c_lld: PrepCmd.CLldParameters
  monitoring: PrepCmd.AspirateMonitoringParameters
  tadm: PrepCmd.TadmParameters
  mix: PrepCmd.MixParameters
  adc: PrepCmd.AdcParameters


@dataclass(frozen=True)
class _DispenseChannelKit:
  """Pre-resolved per-channel values for one dispense channel."""

  channel: int
  dispense: PrepCmd.DispenseParameters
  common: PrepCmd.CommonParameters
  segments: list[PrepCmd.SegmentDescriptor]
  no_lld: PrepCmd.NoLldParameters
  lld: PrepCmd.LldParameters
  c_lld: PrepCmd.CLldParameters
  tadm: PrepCmd.TadmParameters
  mix: PrepCmd.MixParameters
  adc: PrepCmd.AdcParameters


@dataclass(frozen=True)
class _ChannelContext(Generic[_OpT]):
  """Shared resolved state for aspirate/dispense channel resolution.

  Computed once by ``_resolve_channel_context``; operation-specific resolve
  methods add their own parameters on top.
  """

  volumes: List[float]
  well_geometry: List[_WellGeometry]
  z_minimum: List[float]
  z_fluid: List[float]
  z_air: List[float]


# What a channel answers when the spot under it held no tip: "A tip is not held." (the front) or
# "Wrong type of tip detected." (the rear), both measured over empty spots on the device.
_NO_TIP_RESULTS = (0x0F08, 0x0F0A)


def _channels_that_met_no_tip(error: Exception) -> Optional[List[int]]:
  """The channels a pick-up's error says met no tip; None when any channel failed otherwise."""
  if not isinstance(error, ChannelizedError):
    return None
  for cause in error.errors.values():
    if isinstance(cause, NoTipError):
      continue
    if not isinstance(cause, HoiEntryError) or cause.entry.result not in _NO_TIP_RESULTS:
      return None
  return sorted(error.errors)


class Pipettes:
  """Dual-channel pipettor for Hamilton Prep.

  Narrow constructor: ``client`` (transport + JIT firmware-path resolve) and
  ``driver`` (whose ``configuration`` holds the instrument-wide metadata). ``self.channels`` is built by
  :meth:`discover`.
  """

  class LLDMode(enum.Enum):
    """Liquid level detection mode.

    Same numbering as the STAR's LLDMode, so the two read the same.
    CAPACITIVE (value=1) is named GAMMA on the STAR — CAPACITIVE is the correct term.
    The Prep firmware uses separate command variants for LLD vs no-LLD, so all
    channels in a single aspirate/dispense call must use the same mode category
    (any LLD mode, or OFF). Z touch finds a floor, not a liquid: an aspiration with it expects
    liquid where there may be none, so `aspirate` warns when asked for it. The driver runs it; the
    firmware is never sent it.
    """

    OFF = 0
    CAPACITIVE = 1  # STARBackend.LLDMode.GAMMA — capacitive (cLLD)
    PRESSURE = 2  # pressure-based (pLLD)
    DUAL = 3  # both capacitive and pressure
    ZTOUCH = 4  # the Z axis's obstacle seek onto the floor, then the draw without LLD

  @dataclass(frozen=True)
  class _LldDefaults:
    """Resolved pLLD / cLLD parameter pair (shared between aspirate and dispense)."""

    p_lld: PrepCmd.PLldParameters
    c_lld: PrepCmd.CLldParameters

  def __init__(
    self,
    driver: "PrepDriver",
    *,
    use_v1_aspirate_dispense: bool = False,
    configuration: Optional[PipettesConfiguration] = None,
  ) -> None:
    """
    Args:
      driver: the driver to send commands through, whose configuration holds what the device reported.
      use_v1_aspirate_dispense: sets `configuration.use_v1_aspirate_dispense`, when set.
      configuration: the channels' configuration. Defaults to `PipettesConfiguration()`.
    """
    self._driver = driver
    self.configuration = configuration or PipettesConfiguration()
    # The tip each channel last picked up, and the spot it came from, by channel: `return_tips`
    # puts a tip back there, on whichever channel that same tip is now.
    self._tip_pick_up_spots: Dict[int, Tuple[Tip, TipSpot]] = {}
    # The height to travel at when a command names none, in mm. Setup replaces it with what the device
    # reports.
    self.default_minimum_traverse_height: float = 167.5
    # Default speed and acceleration along each axis, in mm/s and mm/s2: PyLabRobot's defaults are 80
    # percent of what the axis does on PRPAA1087 (V1.2.2).
    # X: 80 % of the X axis profile (`XAxis.GetVelocity` 400 mm/s, `GetAcceleration` 2250 mm/s2) at
    # MLPrep's X speed scale of 100 percent; the scale leaves the acceleration unchanged. Used by
    # `move_to_location` when a move names no X speed.
    self.default_x_speed: float = 320.0
    self.default_x_acceleration: float = 1800.0
    # Y: 80 % of 345 mm/s and 950 mm/s2, fitted from timed `MoveToPosition` moves of 5 to 200 mm
    # (rms 1.7 ms). `move_to_y_positions` sends the speed with `MoveYAbsolute`, in mm/s; `MoveToPosition`
    # carries none.
    self.default_y_speed: float = 276.0
    # The firmware's own. YAxis.MoveRelative takes a per-move level (1-7, about 233 mm/s2 each); the
    # driver does not use it yet.
    self.default_y_acceleration: float = 760.0
    # Z: about 90 % of 142 mm/s, fitted from timed `MoveToPosition` moves of 2 to 30 mm (rms 4.5 ms).
    # `move_tool_bottom_to_z_positions` sends the speed with `MoveZAbsolute`, in mm/s;
    # `MoveToPosition` carries none.
    self.default_z_speed: float = 125.0
    # The Z drives' own, read with `ZDrive.GetAcceleration` and matched by that fit. Setup
    # overwrites it with what the firmware holds.
    self.default_z_acceleration: float = 800.0
    # cLLD probes: the seek speed (mm/s), sensitivity and detect mode that detect. Swept on
    # PRPAA1087 (V1.2.2) over sensitivities 0 to 4 against modes 0 to 3, 286 seeks onto the same
    # surface: sensitivity 3 detected in 64 of 76, every other sensitivity in under a third of
    # theirs, and mode mattered far less than sensitivity. Every probe run since has used these.
    # A seek that does not detect does not stop at the surface, so an unreliable setting is not a
    # missing measurement - it is the channel driving into whatever is under it.
    self.default_clld_probe_speed: float = 10.0
    self.default_clld_sensitivity: int = 3
    # Read only by `probe_z_using_clld`: onto the calibration block with a needle, modes 0 and 1
    # detected at 21.86 mm and mode 2 went through to the end of the search.
    self.default_clld_detect_mode: int = 0
    # Containers within this X distance share a batch, in mm.
    self.default_x_grouping_tolerance: float = 0.1
    # How far above a container's top a liquid search starts, in mm: enough to clear a brim-full
    # well; more above a trough or tube, whose fill can dome.
    self.search_start_clearance: float = 5.0
    self.well_search_start_clearance: float = 2.0
    # A liquid search stops looking this far below the modelled cavity bottom, in mm: the seating
    # error of a plate, no more.
    self.search_limit_below_cavity_bottom: float = 1.0
    # A Z-touch floor search goes this far below the modelled cavity bottom, in mm: the model's
    # bottom can be well off the real one.
    self.ztouch_search_limit_below_cavity_bottom: float = 10.0
    # The channels of a batch set off on their Z-touch one after another, this long apart, in s,
    # so their pushes on what lies underneath do not add up.
    self.ztouch_cascade_interval: float = 0.25
    # A Z-touch aspirate lifts the tip this far off the cavity bottom it touched, in mm, so the
    # channels drawing together do not press on what lies underneath.
    self.ztouch_aspirate_height_above_bottom: float = 0.2
    # A Z-touch dispense lifts the tip this far off the cavity bottom it touched, in mm, so the
    # orifice is not sealed on it.
    self.ztouch_dispense_height_above_bottom: float = 0.2
    # A seek that reached its end untouched answers a detection about 1 mm below it: a stop this
    # close above the end, or below it, in mm, met nothing.
    self._ztouch_end_allowance: float = 0.1
    if use_v1_aspirate_dispense:
      self.configuration.use_v1_aspirate_dispense = True
    self.setup_finished: bool = False
    self.channels: List[PipetteChannel] = []
    # The firmware's ChannelIndex for each channel, back to front. Discovery sets it from the device.
    self.channel_order: Tuple[int, ...] = tuple(PrepCmd.channel_order_legacy_prep)
    # A channel carries its tip on its shaft. Only a deck that models no channels - one that is not
    # a PrepDeck - leaves nowhere to put it, and then it is held here instead.
    self._unmodelled_tips: Dict[int, Tip] = {}
    # One per channel, hung from the X-arm's resource when the driver was given a deck. Setup puts
    # them there; reads and moves keep them in step.
    self.resources: List[Resource] = []

  async def _on_setup(self):
    """Read config and probe pipettor capabilities.

    Called after ``self.channels`` is populated by :meth:`PrepDriver.setup`. Instrument-
    level initialization (``MLPrep.Initialize``) runs earlier in
    :meth:`PrepDriver.setup` — the pipettor sees an already-initialized instrument.
    """
    cfg = self._configuration
    logger.debug(
      "Hardware config: has_enclosure=%s, safe_speeds=%s, "
      "deck_bounds=%s, deck_sites=%d, waste_sites=%d, num_channels=%s, head8_installed=%s",
      cfg.has_enclosure,
      cfg.safe_speeds_enabled,
      cfg.deck_bounds,
      len(cfg.deck_sites),
      len(cfg.waste_sites),
      cfg.num_channels,
      cfg.head8_installed,
    )

    reported = await self._driver.request_default_traverse_height()
    if reported is not None:
      self.default_minimum_traverse_height = reported
    logger.debug("default minimum traverse height: %s", self.default_minimum_traverse_height)

    await self.discover()
    if not any(c.x_range is not None for c in self.configuration.channels):
      logger.warning("Channel bounds not available — move_to_location will skip validation")

    z_accelerations = []
    for drive in [c.zdrive for c in self.channels if c.zdrive is not None]:
      answer = await self._driver.send_command(PrepCmd.PrepZDriveGetAcceleration(dest=drive))
      z_accelerations.append(float(answer.value))
    if z_accelerations:
      if len(set(z_accelerations)) > 1:
        logger.warning("the Z drives differ in acceleration: %s mm/s2", z_accelerations)
      self.default_z_acceleration = z_accelerations[0]
    logger.debug("default Z acceleration: %s mm/s2", self.default_z_acceleration)

    # Probe pipettor for v2 aspirate/dispense support (cmd 38-43).
    if self.configuration.use_v1_aspirate_dispense:
      self.configuration.supports_v2_pipetting = False
      logger.debug("V2 aspirate/dispense probe skipped (use_v1_aspirate_dispense=True)")
    else:
      try:
        supported = await self._probe_v2_support()
      except Exception as e:
        logger.warning("PIP V2 support probe failed: %s", e)
        supported = False
      if not supported:
        raise RuntimeError(
          "V2 aspirate/dispense commands (cmd 38-43) are not supported by this firmware. "
          "Pass use_v1_aspirate_dispense=True to Pipettes to use v1 commands (cmd 1-6) instead."
        )
      self.configuration.supports_v2_pipetting = True
      logger.debug("V2 aspirate/dispense support: True")

    self.setup_finished = True

  async def _on_stop(self):
    """Nothing to undo: the tips a channel carries are resources on its shaft, and stopping moves none."""

  async def stop(self) -> None:
    self.setup_finished = False

  # -- addressing ----------------------------------------------------------------------------------

  @property
  def num_channels(self) -> int:
    """Number of independent dual-channel pipettor channels (1 or 2). Read from the driver's configuration."""
    n: Optional[int] = self._configuration.num_channels
    if n is None:
      raise RuntimeError("Instrument config has no num_channels (finish PrepDriver.setup first).")
    return n

  @property
  def head8_installed(self) -> bool:
    """True if the 8-channel Multi-Pipetting Head (8MPH) is present. Read from the driver's configuration."""
    try:
      return bool(self._configuration.head8_installed)
    except RuntimeError:
      return False

  @property
  def num_arms(self) -> int:
    """Number of resource-handling arms. 1 when deck has core_grippers and 2 channels, else 0."""
    if self.deck is None:
      return 0
    try:
      cfg = self._configuration
    except RuntimeError:
      return 0
    if cfg.num_channels != 2:
      return 0
    if self.deck is None:
      return 0
    holder = next(
      (r for r in self.deck.get_all_children() if isinstance(r, HamiltonCoreGrippers)), None
    )
    return 1 if holder is not None else 0

  # -- session / discovery -------------------------------------------------------------------------

  @property
  def deck(self) -> Optional["Deck"]:
    """The deck positions are measured from: the driver's."""
    return self._driver.deck

  @property
  def _configuration(self) -> "DeviceConfiguration":
    """The device's configuration, as the driver read it at setup.

    Raises:
      RuntimeError: If there is no driver, or it has not read one yet.
    """
    if self._driver is None or self._driver.configuration is None:
      raise RuntimeError("no configuration read; have you called `prep.setup()`?")
    return self._driver.configuration

  def _require_deck(self) -> "Deck":
    """The deck positions are measured from, which is what the firmware counts from.

    Raises:
      RuntimeError: If this was given no deck.
    """
    if self.deck is None:
      raise RuntimeError("no deck to measure positions from; pass one to the driver")
    return self.deck

  async def _record_where_they_stopped(self) -> None:
    """Read where the channels came to rest, and record it. For a move's `finally`.

    Only when something models them. Its own failure is logged and swallowed: it must not replace the
    move's exception, which is the one that says what went wrong.
    """
    if not self.resources:
      return
    try:
      await self.request_locations()
    except Exception:
      logger.warning("could not read where the channels stopped; their model is stale")

  async def request_firmware_version(self, channel: int) -> Optional[str]:
    """Firmware version string for pipettor channel (0=rearmost)."""
    if channel >= len(self.channels):
      return None
    return await self.channels[channel].request_firmware_version()

  async def discover(self):
    """Find each channel in the firmware tree, and read what it reports about itself.

    Read-only. Builds `channels` from the drive addresses and movement bounds, then fills in
    `configuration.channels`: each channel's firmware version, and the window it reaches.
    """
    drive_map = await self._driver.request_channel_drives(root_name="Channel Root")
    try:
      num_channels = self._configuration.num_channels
    except RuntimeError:
      num_channels = None
    if num_channels is None:
      num_channels = drive_map.num_channels_discovered
    try:
      raw_bounds = await self._unchecked_fw_request_channel_bounds()
    except Exception as e:
      logger.warning("Failed to query channel bounds: %s", e)
      raw_bounds = []
    present = await self._driver.request_present_channels()
    self.channel_order = self._order_channels(present, raw_bounds)
    bounds_by_channel = self._bounds_by_channel(raw_bounds)

    def _drive_addr(seq: List[Address], i: int) -> Optional[Address]:
      return seq[i] if i < len(seq) else None

    self.channels = [
      PipetteChannel(
        index=i,
        driver=self._driver,
        sleeve_sensor=_drive_addr(drive_map.sleeve_sensor_addrs, i),
        zdrive=_drive_addr(drive_map.zdrive_addrs, i),
        node_info=_drive_addr(drive_map.node_info_addrs, i),
        bounds=bounds_by_channel.get(i),
        yaxis=_drive_addr(drive_map.yaxis_addrs, i),
        ydrive=_drive_addr(drive_map.ydrive_addrs, i),
        calibration=_drive_addr(drive_map.calibration_addrs, i),
        clld=_drive_addr(drive_map.clld_addrs, i),
        zaxis=_drive_addr(drive_map.zaxis_addrs, i),
        tadm=_drive_addr(drive_map.tadm_addrs, i),
        ddrive=_drive_addr(drive_map.ddrive_addrs, i),
      )
      for i in range(num_channels)
    ]

    self.configuration.resolve_channels(len(self.channels))
    # The 8-channel head rides the same Y rail as the channels, so on a device with one the channels reach less
    # than the defaults say. Only what the device reports is used there; how much less is not recorded yet.
    head8 = self.head8_installed
    if head8 and any(channel.bounds is None for channel in self.channels):
      logger.warning(
        "the device has an 8-channel head, which narrows the channels' Y reach, and did not report every "
        "channel's bounds; those channels have no Y window, so their Y positions and spacing are not checked"
      )
    for index, channel in enumerate(self.channels):
      bounds = channel.bounds
      self.configuration.channels[index] = PipetteConfiguration(
        firmware_version=await channel.request_firmware_version(),
        x_range=None if bounds is None else (bounds["x_min"], bounds["x_max"]),
        y_range=(None if head8 else self.configuration.default_y_range(index))
        if bounds is None
        else (bounds["y_min"], bounds["y_max"]),
        z_range=None if bounds is None else (bounds["z_min"], bounds["z_max"]),
      )
    self.configuration.check_channels_agree()

  async def _probe_v2_support(self) -> bool:
    """Probe the pipettor for v2 aspirate/dispense command support.

    Enumerates interface 1 method IDs on the pipettor object and checks whether
    all v2 command IDs (38-43) are present. Returns False when the firmware only
    exposes v1 commands (1-6).
    """
    dest = await self._driver.resolve_path(PIPETTOR_OBJECT_PATH)
    methods = await self._driver.request_interface_methods(dest, interface_id=1)
    iface1_ids = {m.method_id for m in methods}
    return set(self.configuration.v2_pipetting_command_ids).issubset(iface1_ids)

  def channel_enum(self, channel: int) -> int:
    """The firmware's ChannelIndex for a channel.

    Args:
      channel: which channel, 0-indexed from the back.

    Raises:
      ValueError: If the device has no such channel.
    """
    if not 0 <= channel < len(self.channel_order):
      raise ValueError(
        f"channel {channel} does not exist; the channels are 0 to {len(self.channel_order) - 1}"
      )
    return self.channel_order[channel]

  def channel_of(self, channel_enum: int) -> Optional[int]:
    """The channel, 0-indexed from the back, that a firmware ChannelIndex names, or None for no pipetting channel."""
    return next((i for i, e in enumerate(self.channel_order) if int(e) == int(channel_enum)), None)

  @staticmethod
  def _order_channels(
    present: Optional[Sequence[int]], bounds: Sequence[PrepCmd.ChannelBoundsParameters]
  ) -> Tuple[int, ...]:
    """The device's pipetting channels, back to front.

    The channels the device reports present, less its 8-channel head, ordered by how far back each reaches: the
    rearmost reaches furthest. Without a window for every channel they keep the legacy order; without a report
    of which are present, they are the legacy channels.

    Args:
      present: what `GetPresentChannels` answered, or None when it did not.
      bounds: what `GetChannelBounds` answered.
    """
    not_pipetting = (int(PrepCmd.ChannelIndex.InvalidIndex), int(PrepCmd.ChannelIndex.MPHChannel))
    legacy = [int(c) for c in PrepCmd.channel_order_legacy_prep]
    channels = (
      legacy if present is None else [int(c) for c in present if int(c) not in not_pipetting]
    )
    reach = {int(b.channel): b.y_max for b in bounds}
    rank = {c: i for i, c in enumerate(legacy)}
    if channels and all(c in reach for c in channels):
      ordered = sorted(channels, key=lambda c: (-reach[c], rank.get(c, len(rank))))
    else:
      ordered = sorted(channels, key=lambda c: rank.get(c, len(rank) + c))
    return tuple(ordered)

  def _get_head8_limit_y(self) -> Optional[float]:
    """The furthest back the rear channel may stand beside the 8-channel head, in mm on the deck.

    None when there is no head, or nothing models where it is.
    """
    head8 = None if self._driver is None else self._driver.head8
    at = None if head8 is None else head8.get_reference_point_location()
    return None if at is None else at.y - HEAD8_CLEARANCE_Y

  def _check_head8_clearance(self, ys: Dict[int, float], make_space: bool) -> None:
    """Refuse a rear channel sent too close to the 8-channel head, unless the head may move back.

    Args:
      ys: each channel's y after a move, in mm, keyed by channel, 0-indexed from the back.
      make_space: whether the head may be moved back to make room.

    Raises:
      ValueError: If the rear channel would stand too close to the head and it may not move.
    """
    limit = self._get_head8_limit_y()
    if make_space or limit is None or 0 not in ys or round(ys[0] * 1000) <= round(limit * 1000):
      return
    raise ValueError(
      f"Channel 0 would be at y={ys[0]:.2f} mm, less than {HEAD8_CLEARANCE_Y} mm in front of the "
      f"8-channel head's probe 0 at y={limit + HEAD8_CLEARANCE_Y:.2f} mm. Send it to "
      f"y <= {limit:.2f}; make_space=True moves the head back."
    )

  async def _make_space_for_head8(self, rear_y: float) -> None:
    """Send the 8-channel head back just far enough for the rear channel to stand at `rear_y`.

    Along Y only, at its traverse height. Nothing moves when it is already clear.

    Args:
      rear_y: where the rear channel is going, in mm on the deck.
    """
    head8 = None if self._driver is None else self._driver.head8
    at = None if head8 is None else head8.get_reference_point_location()
    if head8 is None or at is None or at.y - HEAD8_CLEARANCE_Y >= rear_y:
      return
    await head8.move_to_position(
      at.x,
      rear_y + HEAD8_CLEARANCE_Y,
      head8.default_minimum_traverse_height - head8._mounted_length(),
    )

  def _check_y_spacing(
    self,
    ys: Dict[int, float],
    named: Optional[Collection[int]] = None,
    make_space_available: bool = False,
  ) -> None:
    """Reject Y positions that are out of order or closer than the minimum spacing.

    Args:
      ys: each channel's y after a move, in mm, keyed by channel, 0-indexed from the back.
      named: the channels the caller asked to move, used in the error message.
      make_space_available: whether the error may suggest `make_space=True`.

    Raises:
      ValueError: If neighbouring channels would be too close or out of order.
    """
    channels = self.configuration.channels
    for i in range(len(self.channel_order) - 1):
      if i not in ys or i + 1 not in ys or i + 1 >= len(channels):
        continue
      if channels[i].y_range is None or channels[i + 1].y_range is None:
        continue
      required = self._min_spacing_between(i, i + 1)
      actual = ys[i] - ys[i + 1]
      if round(actual * 1000) < round(required * 1000):  # compare in um to avoid float issues
        if actual < 0:
          message = (
            f"Channel {i} would be {-actual:.2f} mm in front of channel {i + 1} (y={ys[i]:.2f} and "
            f"y={ys[i + 1]:.2f} mm). Channels are numbered from the back, so channel {i} needs the larger y"
          )
        else:
          message = f"Channels {i} and {i + 1} would be {actual:.2f} mm apart (y={ys[i]:.2f} and y={ys[i + 1]:.2f} mm)"
        message += (
          f"; they must be at least {required} mm apart. Send channel {i} to y >= {ys[i + 1] + required:.2f} "
          f"or channel {i + 1} to y <= {ys[i] - required:.2f}."
        )
        for channel in (i, i + 1):
          if named is not None and channel not in named:
            message += f" Channel {channel} was not named, so it stays at y={ys[channel]:.2f} mm"
            message += "; make_space=True moves it out of the way." if make_space_available else "."
        raise ValueError(message)

  def _make_space(self, targets: Dict[int, float], named: Collection[int]) -> Dict[int, float]:
    """Move the channels not named just far enough for the named ones to stand where they are asked.

    The channels ride one gantry in a fixed order, so a channel sent past its neighbour can only get
    there if the neighbour moves. Each one not named is pushed to its minimum spacing, nearest
    first, and no further.

    Args:
      targets: where every channel would end up, in mm, keyed by channel, 0-indexed from the back.
      named: the channels the caller asked to move.

    Returns:
      The targets, with the channels not named moved out of the way.
    """
    spaced = dict(targets)
    back, front = min(named), max(named)
    # Behind the rearmost named channel, push each channel back far enough, nearest first.
    for i in range(back, 0, -1):
      spacing = self._min_spacing_between(i - 1, i)
      if spaced[i - 1] - spaced[i] < spacing:
        spaced[i - 1] = spaced[i] + spacing
    # Between named channels, place the ones not named at their minimum spacing.
    for i in range(back + 1, front):
      if i not in named:
        spaced[i] = spaced[i - 1] - self._min_spacing_between(i - 1, i)
    # In front of the frontmost named channel, push each channel forward far enough, nearest first.
    for i in range(front, len(spaced) - 1):
      spacing = self._min_spacing_between(i, i + 1)
      if spaced[i] - spaced[i + 1] < spacing:
        spaced[i + 1] = spaced[i] - spacing
    return spaced

  def _resolve_command_version(self, override: Optional[Literal["v1", "v2"]] = None) -> bool:
    return resolve_command_version(
      self.configuration.supports_v2_pipetting,
      self.configuration.use_v1_aspirate_dispense,
      override,
      v2_error_hint=(
        "v2 aspirate/dispense commands (cmd 38-43) are not supported by this firmware. "
        "Use command_version='v1' or pass use_v1_aspirate_dispense=True to Pipettes."
      ),
    )

  # -- where the channels are ----------------------------------------------------------------------

  def _reference_anchor(self, resource: Resource) -> Coordinate:
    """Where on a channel's resource the reported positions refer to, from its left front bottom corner.

    The centre-centre-bottom of the tip mounting shaft, on all three axes: that is the point the Prep
    reports and the one the arm's X marker stands on. A channel carrying a shaft states it as its
    `reference_point`; one that carries none falls back to its own centre-centre-bottom.

    Args:
      resource: the resource modelling the channel.

    Returns:
      The offset from the resource's corner to the point the positions refer to.
    """
    stated = getattr(resource, "reference_point", None)
    if isinstance(stated, Coordinate):
      return stated
    c = self.configuration
    anchor = resource.get_anchor(
      x=c.x_reference_anchor, y=c.y_reference_anchor, z=c.z_reference_anchor
    )
    shaft = next(
      (child for child in resource.children if isinstance(child, TipMountingShaft)), None
    )
    if shaft is None or shaft.location is None:
      return anchor
    return Coordinate(anchor.x, anchor.y, shaft.location.z)

  def _mounted_length(self, channel: int) -> float:
    """How far below the end of a channel's shaft what the model has on it reaches, in mm.

    The device reports and takes Z there: at a tip's bottom, at the gripper tools' jaws (the length
    they were picked up with), and at the shaft's end when nothing is on it.
    """
    shaft = self.shaft(channel)
    mounted = shaft.tip if shaft is not None and shaft.has_tip() else None
    if isinstance(mounted, Tip):
      return float(mounted.get_size_z() - mounted.fitting_depth)
    if mounted is not None:
      return float(PrepCmd.CO_RE_GRIPPER_TIP_PICKUP_PARAMETERS.length)
    return 0.0

  def get_reference_point_location(self, channel: int) -> Optional[Coordinate]:
    """Where the model has a channel's reference point, in mm on the deck.

    The inverse of `update_location_by_reference_point`: Z is where the device reports it, the bottom
    of what the channel carries.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Where the model has it, or None when there is nothing modelling it yet.
    """
    if channel >= len(self.resources) or self.deck is None:
      return None
    resource = self.resources[channel]
    if resource.location is None or resource.parent is None:
      return None
    location = (
      resource.location
      + resource.parent.get_location_wrt(self.deck)
      + self._reference_anchor(resource)
      - Coordinate(0, 0, self._mounted_length(channel))
    )
    return Coordinate(round(location.x, 2), round(location.y, 2), round(location.z, 2))

  def update_location_by_reference_point(
    self, channel: int, y: Optional[float] = None, z: Optional[float] = None
  ) -> None:
    """Record where a channel is on the resource that models it.

    Y and Z only: a channel rides the arm, so its resource is a child of the arm's and follows it in X.
    Positions are reported in the deck's frame and a resource is located in its parent's, so the arm's
    position is taken out before either is recorded. Does nothing when nothing models the channel.

    Args:
      channel: which channel, 0-indexed from the back.
      y: where it is now, in mm on the deck. Left as it was when None.
      z: where the device reports it now, in mm on the deck: the bottom of what the channel carries,
        the end of its shaft when it carries nothing. Left as it was when None.
    """
    if channel >= len(self.resources) or self.deck is None:
      return
    resource = self.resources[channel]
    if resource.location is None or resource.parent is None:
      return
    here, on_the_arm = resource.location, resource.parent.get_location_wrt(self.deck)
    anchor = self._reference_anchor(resource)
    shaft_z = None if z is None else z + self._mounted_length(channel)
    resource.location = Coordinate(
      here.x,
      here.y if y is None else y - on_the_arm.y - anchor.y,
      here.z if shaft_z is None else shaft_z - on_the_arm.z - anchor.z,
    )

  @staticmethod
  def add_tip_mounting_shaft(channel: Resource) -> None:
    """Hang a tip mounting shaft off the lower end of a channel, and measure the channel from it.

    As the STAR driver hangs one: its own length below the channel's bottom, centred on the channel. A
    shaft already there is left alone, and repeated setups do not duplicate it.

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
    channel.reference_point = Coordinate(  # type: ignore[attr-defined]
      channel.get_size_x() / 2,
      channel.get_size_y() / 2,
      -shaft.get_size_z(),
    )

  def _record_positions(
    self, positions: List[Coordinate], head: Optional[Coordinate] = None
  ) -> None:
    """Record reported positions on the arm, the channels and the 8-channel head.

    X on the arm, Y and Z on each channel. The head rides the arm, so it is recorded after it.

    Args:
      positions: one per channel, 0-indexed from the back.
      head: where the 8-channel head's probe 0 is, or None when the device reported no head.
    """
    arm = None if self._driver is None else self._driver.x_arm
    if positions and arm is not None:
      arm.update_location_by_reference_point(positions[0].x)
    for channel, position in enumerate(positions):
      self.update_location_by_reference_point(channel, y=position.y, z=position.z)
    head8 = None if self._driver is None else self._driver.head8
    if head is not None and head8 is not None:
      head8.update_location_by_reference_point(x=head.x, y=head.y, z=head.z)

  # -- channel initialization ----------------------------------------------------------------------

  async def sense_tip_presence(self) -> list[bool]:
    """Sense whether a tip is physically present on each pipettor channel via the sleeve sensor.

    Asks each channel's Squeeze.SDrive object, found at setup, for GetTipPresent by name in that
    object's method table. The query uses the interface and method IDs declared by the firmware.
    Method tables are cached by the connection's introspection instance.

    Returns:
      List of bools, one per channel (index 0=rearmost). True if tip detected.
    """
    sensors = [c.sleeve_sensor for c in self.channels if c.sleeve_sensor is not None]
    if not sensors:
      raise RuntimeError("No channel sleeve sensor addresses discovered.")

    results: list[bool] = []
    for addr in sensors:
      method = await self._driver.request_method_by_name(addr, "GetTipPresent")
      raw = await self._driver.send_command(
        PrepCmd.PrepProbeRequest(
          dest=addr, command_id=method.method_id, interface_id=method.interface_id
        )
      )
      if raw is None or len(raw) < 8:
        results.append(False)
      else:
        val = _struct.unpack_from("<I", raw, 4)[0]
        results.append(bool(val))

    return results

  def _min_spacing_between(self, i: int, j: int) -> float:
    """The smallest Y gap two channels may sit at, in mm, from the Y windows the device reports.

    A channel reaches no further back than the channel behind it allows, and no further forward than the one in
    front of it allows, so neighbouring channels' windows are offset by the spacing kept between them: rear 0 to
    385 mm and front -9 to 376 mm on both PRPAA1087 (V1.2.2) and PRPBD1394 (V3.0.20), 9 mm at either end.
    Channels further apart take the sum of the pairs between them.

    Args:
      i: one channel, 0-indexed from the back.
      j: the other.

    Returns:
      The gap in mm.

    Raises:
      RuntimeError: If a channel's Y window has not been read, or a pair's windows are not offset by the same
        amount at both ends.
    """
    lo, hi = min(i, j), max(i, j)
    if hi - lo > 1:
      return sum(self._min_spacing_between(k, k + 1) for k in range(lo, hi))
    if lo == hi:
      return 0.0
    channels = self.configuration.channels
    if hi >= len(channels) or channels[lo].y_range is None or channels[hi].y_range is None:
      raise RuntimeError(f"channels {lo} and {hi} have no Y window read yet; run discovery first")
    back, front = (
      cast(Tuple[float, float], channels[lo].y_range),
      cast(Tuple[float, float], channels[hi].y_range),
    )
    at_front, at_back = back[0] - front[0], back[1] - front[1]
    if abs(at_front - at_back) > 0.01:
      raise RuntimeError(
        f"channels {lo} and {hi} are {at_front:.2f} mm apart at the front of their Y windows and {at_back:.2f} mm "
        "at the back, so their spacing is unknown"
      )
    return round(at_front, 2)

  @property
  def minimum_y_spacings(self) -> List[float]:
    """The smallest Y gap each channel keeps from the one in front of it, in mm, one per channel.

    What `plan_batches` asks for; the last channel has nothing in front of it.
    """
    count = self.num_channels
    return [self._min_spacing_between(i, i + 1) if i + 1 < count else 0.0 for i in range(count)]

  # ----------------------------------------
  # Movement
  # ----------------------------------------

  def _resolve_traverse_height(self, minimum_traverse_height_end: Optional[float] = None) -> float:
    """The height to leave the channels at: what is given, else `default_minimum_traverse_height`."""
    if minimum_traverse_height_end is None:
      return self.default_minimum_traverse_height
    return minimum_traverse_height_end

  async def _record_channel_bounds(self) -> None:
    """Read each channel's window from the device and record it on the configuration.

    The device reports the window for whatever is attached, so it is read again whenever that
    changes.
    """
    for index, bounds in enumerate(await self.request_channel_bounds()):
      if index < len(self.configuration.channels):
        channel = self.configuration.channels[index]
        channel.x_range = (bounds["x_min"], bounds["x_max"])
        channel.y_range = (bounds["y_min"], bounds["y_max"])
        channel.z_range = (bounds["z_min"], bounds["z_max"])

  async def request_channel_bounds(self) -> List[ChannelBounds]:
    """Request per-channel movement bounds from the firmware (cmd=10).

    Returns one dict per channel (keys ``x_min``, ``x_max``, ``y_min``, ``y_max``,
    ``z_min``, ``z_max`` in mm), ordered by channel index. Returns ``[]`` when
    the service cannot be resolved or the response is empty.

    These are the firmware-enforced limits — positions outside these ranges will
    be rejected with 0x0F04 (X), 0x0F05 (Y), or 0x0F06 (Z). Z bounds are for
    empty channels; with a tip attached the effective Z minimum is higher.
    """
    try:
      raw = await self._unchecked_fw_request_channel_bounds()
    except KeyError:
      return []
    return self._bounds_in_channel_order(raw)

  async def _unchecked_fw_request_channel_bounds(self) -> List[PrepCmd.ChannelBoundsParameters]:
    """Send `PipettorService.GetChannelBounds` (cmd=10). Nothing is ordered and nothing is recorded.

    Returns:
      Each channel's bounds, as the firmware answers them.
    """
    response = await self._driver.send_command(PrepCmd.PrepGetChannelBounds())
    return list(response.bounds)

  def _bounds_in_channel_order(
    self, raw: List[PrepCmd.ChannelBoundsParameters]
  ) -> List[ChannelBounds]:
    """Firmware channel bounds as dicts, in channel order (0=rearmost); channels not in `channel_order` dropped."""
    by_channel = self._bounds_by_channel(raw)
    return [by_channel[index] for index in sorted(by_channel)]

  def _bounds_by_channel(
    self, raw: List[PrepCmd.ChannelBoundsParameters]
  ) -> Dict[int, ChannelBounds]:
    """Firmware channel bounds as dicts, keyed by channel (0=rearmost); channels not in `channel_order` dropped.

    Keyed rather than listed, so a channel the device reports no bounds for does not take its neighbour's.
    """
    channel_indices = {int(value): index for index, value in enumerate(self.channel_order)}
    by_channel: Dict[int, ChannelBounds] = {}
    for bounds in raw:
      index = channel_indices.get(int(bounds.channel))
      if index is not None:
        by_channel[index] = {
          # To 0.01 mm: the device answers in float32, whose step here is a ten-thousandth of that.
          "x_min": round(bounds.x_min, 2),
          "x_max": round(bounds.x_max, 2),
          "y_min": round(bounds.y_min, 2),
          "y_max": round(bounds.y_max, 2),
          "z_min": round(bounds.z_min, 2),
          "z_max": round(bounds.z_max, 2),
        }
    return by_channel

  async def _unchecked_fw_request_positions_and_head(
    self,
  ) -> Tuple[List[Coordinate], Optional[Coordinate]]:
    """Read where every channel and the 8-channel head are, without recording it.

    One GetPositions answers for both: the head is its `MPHChannel` entry. Z is the bottom of the tip
    on a channel carrying one, and the end of its shaft otherwise.

    Returns:
      One Coordinate per channel, ordered by channel index (0=rearmost), and where the head's probe 0
      is, or None when the device reported no head. Empty and None when it did not answer.
    """
    try:
      resp_obj = await self._driver.send_command(PrepCmd.PrepGetPositions())
    except (HoiError, ChannelizedError):
      return [], None
    if not isinstance(resp_obj, PrepCmd.PrepGetPositions.Response):
      return [], None
    resp = resp_obj
    if not resp.positions:
      return [], None

    _CHANNEL_ENUM_TO_IDX = {int(v): k for k, v in enumerate(self.channel_order)}
    indexed: list[tuple[int, Coordinate]] = []
    head: Optional[Coordinate] = None
    for p in resp.positions:
      # To 0.01 mm, as the bounds are: what the device answers is float32.
      at = Coordinate(x=round(p.position_x, 2), y=round(p.position_y, 2), z=round(p.position_z, 2))
      if int(p.channel) == PrepCmd.ChannelIndex.MPHChannel:
        head = at
        continue
      ch_idx = _CHANNEL_ENUM_TO_IDX.get(p.channel)
      if ch_idx is not None:
        indexed.append((ch_idx, at))

    indexed.sort(key=lambda pair: pair[0])
    return [coord for _, coord in indexed], head

  async def request_locations(self) -> list[Coordinate]:
    """Request the current XYZ positions of all pipettor channels.

    Queries Pipettor.GetPositions (cmd=25). Returns one Coordinate per channel,
    ordered by channel index (0=rearmost).

    Uses the typed PrepGetPositions command with ChannelXYZPositionParameters
    response struct for reliable parsing across firmware versions.

    Returns:
      List of Coordinate, one per channel.
    """
    positions, head = await self._unchecked_fw_request_positions_and_head()
    # The device is the authority on where the channels are, so what it answers is recorded.
    self._record_positions(positions, head=head)
    return positions

  async def _unchecked_fw_request_positions(self) -> list[Coordinate]:
    """Read where every channel is, without recording it.

    The reading alone. `request_locations`, `request_y_positions` and
    `request_tool_bottom_z_positions` are the ones that also record it on the resources. Z is the
    bottom of the tip on a channel carrying one, and the end of its shaft otherwise.

    Returns:
      One Coordinate per channel, ordered by channel index (0=rearmost). Empty when the device did not
      answer with positions.
    """
    positions, _ = await self._unchecked_fw_request_positions_and_head()
    return positions

  def _check_reachable(self, channel: int, axis: Literal["x", "y", "z"], value: float) -> None:
    """Raise unless a channel reaches a position along one axis.

    The windows are the firmware's own, read at setup; a channel whose window was not read is left
    unchecked.

    Args:
      channel: which channel, 0-indexed from the back.
      axis: which axis - `x` along the gantry, `y` across it, `z` up and down.
      value: where it would be sent, in mm.

    Raises:
      ValueError: If the channel cannot reach it.
    """
    if channel >= len(self.configuration.channels):
      return
    configuration = self.configuration.channels[channel]
    window = {
      "x": configuration.x_range,
      "y": configuration.y_range,
      "z": configuration.z_range,
    }[axis]
    if window is None:
      return
    low, high = window
    # Below its Z minimum a channel is only sent by a probe, which judges its own depth.
    if value > high or (axis != "z" and value < low):
      raise ValueError(f"{axis}={value} outside channel {channel} range [{low:.1f}, {high:.1f}]")

  async def _unchecked_fw_move_to_position(
    self,
    x: float,
    channels: List[int],
    y: Union[float, List[float]],
    z: Union[float, List[float]],
    via_lane: bool = False,
  ) -> None:
    """Send the gantry move (cmd=26, or 27 via the lane). Nothing is guarded and nothing is recorded.

    Args:
      x: where to send the gantry, in mm.
      channels: which channels, sorted, 0-indexed from the back.
      y: where to send each channel along Y, in mm; one value for all, or one per channel.
      z: where to send each channel along Z, in mm; one value for all, or one per channel.
      via_lane: travel by the firmware's lane rather than directly.
    """
    move_parameters = _build_pipettor_gantry_move_parameters(
      x, channels, y, z, channel_order=self.channel_order
    )
    if via_lane:
      await self._driver.send_command(
        PrepCmd.PrepMoveToPositionViaLane(move_parameters=move_parameters)
      )
    else:
      await self._driver.send_command(PrepCmd.PrepMoveToPosition(move_parameters=move_parameters))

  async def request_attached_tip_information(self, channel: int) -> Optional[PrepCmd.TipDefinition]:
    """Read the tip definition the device holds for a pipette, as sent when it was picked up.

    The pipettor holds one definition for the machine, so every carrying pipette answers with it.

    Args:
      channel: which pipette, 0-indexed from the back.

    Returns:
      The definition of what it carries - id, volume, length below the stop disc, tip type, filter,
      needle, tool, label - or None when it carries nothing.

    Raises:
      ValueError: If the channel does not exist.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    if not (await self.sense_tip_presence())[channel]:
      return None
    tip = (await self._driver.send_command(PrepCmd.PrepGetTipDefinitionHeld())).value
    return replace(tip, volume=round(tip.volume, 2), length=round(tip.length, 2))

  async def request_tip_overhangs(self) -> Dict[int, Optional[float]]:
    """Read how far the tip on each channel stands below its stop disc, in mm.

    Returns:
      Each channel's overhang in mm, None where it holds nothing, keyed by channel, 0-indexed from
      the back.
    """
    # One definition for the pipettor: it answers a zero length, labelled "No Tip", when the machine
    # holds nothing at all, and the sensors say which channels are carrying when it holds something.
    attached_tip_info = (await self._driver.send_command(PrepCmd.PrepGetTipDefinitionHeld())).value
    if not attached_tip_info.length:
      return {channel: None for channel in range(self.num_channels)}
    presence = await self.sense_tip_presence()
    return {
      channel: round(attached_tip_info.length, 2) if presence[channel] else None
      for channel in range(self.num_channels)
    }

  async def request_tip_overhang(self, channel: int) -> float:
    """Read how far the tip on one channel stands below its stop disc, in mm.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Its overhang in mm.

    Raises:
      ValueError: If the channel does not exist.
      RuntimeError: If the channel carries nothing, so there is no overhang.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    overhang = (await self.request_tip_overhangs())[channel]
    if overhang is None:
      raise RuntimeError(f"channel {channel} reports no tip, so there is no overhang to measure")
    return overhang

  # -- dispensing drives ---------------------------------------------------------------------------

  async def dispensing_drives_request_uL_positions(self) -> Dict[int, float]:
    """Read where every channel's dispensing drive stands, in uL.

    Returns:
      Each channel's dispensing drive position in uL, keyed by channel, 0-indexed from the back.
    """
    response = await self._driver.send_command(PrepCmd.PrepGetCurrentDispenserVolume())
    return {
      channel: round(entry.volume, 2)
      for entry in response.volumes
      if (channel := self.channel_of(entry.channel)) is not None
    }

  async def dispensing_drive_request_uL_position(self, channel: int) -> float:
    """Read where one channel's dispensing drive stands, in uL.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Its dispensing drive position in uL.

    Raises:
      ValueError: If the channel does not exist.
      RuntimeError: If the device answered nothing for it.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    volumes = await self.dispensing_drives_request_uL_positions()
    if channel not in volumes:
      raise RuntimeError(f"the device reported no dispensing drive volume for channel {channel}")
    return volumes[channel]

  async def _empty_tip(
    self,
    channel: int,
    position: float,
    flow_rate: float,
    reset_dispensing_drive_after: bool,
    on_second_session: bool,
  ) -> None:
    """`empty_tip` on either session, its arguments already checked."""
    ddrive = self.channels[channel]._require_ddrive()
    targets = [position, 0.0] if reset_dispensing_drive_after and position != 0.0 else [position]
    for target in targets:
      command = PrepCmd.PrepDDriveMoveAbsolute(dest=ddrive, volume=target, speed=flow_rate)
      if on_second_session:
        await self._driver.send_command_on_second_session(command)
      else:
        await self._driver.send_command(command)
    tip = self.get_mounted_tip(channel)
    if tip is not None:
      tip.tracker.set_volume(0.0)

  def _check_empty_tip_arguments(self, channel: int, position: float, flow_rate: float) -> None:
    """Refuse what `empty_tip` cannot do, before anything is sent."""
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    if position > 0:
      raise ValueError(f"position must be at most 0.0 uL to empty a tip, is {position}")
    if position < 0:
      raise ValueError(f"position below 0.0 uL is not verified on the Prep, is {position}")
    if flow_rate <= 0:
      raise ValueError(f"flow_rate must be above 0 uL/s, is {flow_rate}")

  async def empty_tip(
    self,
    channel: int,
    position: Optional[float] = None,
    *,
    flow_rate: float = 200.0,
    reset_dispensing_drive_after: bool = True,
  ) -> None:
    """Push everything out of one channel's tip where it stands. `DDrive.MoveAbsolute`.

    The tip's tracker goes to 0; the liquid goes nowhere tracked. The drive keeps its own
    acceleration and current.

    Args:
      channel: which channel, 0-indexed from the back.
      position: where to take the piston, in uL. 0.0, where an emptying dispense ends, when None;
        below 0 is not verified on the Prep.
      flow_rate: in uL/s.
      reset_dispensing_drive_after: whether the piston returns to 0 afterwards.

    Raises:
      ValueError: If the channel does not exist, the position is not 0.0, or the flow rate is not
        above 0, before anything is sent.
      RuntimeError: If the channel has no dispensing drive in the firmware tree.
    """
    position = 0.0 if position is None else position
    self._check_empty_tip_arguments(channel, position, flow_rate)
    await self._empty_tip(channel, position, flow_rate, reset_dispensing_drive_after, False)

  async def empty_tips(
    self,
    use_channels: Optional[List[int]] = None,
    position: Optional[float] = None,
    *,
    flow_rate: float = 200.0,
    reset_dispensing_drive_after: bool = True,
  ) -> None:
    """Empty several channels' tips where they stand. See `empty_tip`.

    In parallel with a second session, one after the other without it.

    Args:
      use_channels: 0-indexed from the back. Every channel that senses a tip when None.
      position: where to take the pistons, in uL. 0.0 when None.
      flow_rate: in uL/s.
      reset_dispensing_drive_after: whether the pistons return to 0 afterwards.

    Raises:
      ValueError: If a channel does not exist or is named twice, or a field is out of range.
      RuntimeError: If a channel has no dispensing drive in the firmware tree.
    """
    if use_channels is None:
      presence = await self.sense_tip_presence()
      use_channels = [channel for channel, mounted in enumerate(presence) if mounted]
    position = 0.0 if position is None else position
    for channel in use_channels:
      self._check_empty_tip_arguments(channel, position, flow_rate)
    if len(set(use_channels)) != len(use_channels):
      raise ValueError(f"use_channels must each be named once, are {use_channels}")
    for channel in use_channels:
      self.channels[channel]._require_ddrive()
    if self._driver._second_io is not None:
      await asyncio.gather(
        *(
          self._empty_tip(channel, position, flow_rate, reset_dispensing_drive_after, i > 0)
          for i, channel in enumerate(use_channels)
        )
      )
    else:
      for channel in use_channels:
        await self._empty_tip(channel, position, flow_rate, reset_dispensing_drive_after, False)

  # -- total aspiration and dispense monitoring (TADM) ---------------------------------------------

  async def read_tadm_curve(self, channel: int) -> Optional[PrepCmd.TadmReturnParameters]:
    """Read the TADM data a channel recorded. `Pipettor.RetrieveTadmData`.

    Args:
      channel: which channel, 0-indexed from the back.

    Returns:
      Its entries, error flag and pressures in sensor counts, or None when it holds none.

    Raises:
      ValueError: If the channel does not exist.
    """
    if not 0 <= channel < self.num_channels:
      raise ValueError(f"channel must be between 0 and {self.num_channels - 1}, is {channel}")
    response = await self._driver.send_command(
      PrepCmd.PrepRetrieveTadmData(channel=self.channel_enum(channel))
    )
    return response.tadm_data if response.tadm_data.entries else None

  # -- x position ----------------------------------------------------------------------------------

  async def request_x_position(self) -> float:
    """Request X position of the gantry, which all channels share (in mm).

    Analogous to STARBackend.request_x_position().

    Returns:
      X position in mm.

    Raises:
      RuntimeError: If the channels report no positions.
    """
    positions = await self.request_locations()
    if not positions:
      raise RuntimeError("the channels reported no positions")
    return float(positions[0].x)

  async def move_to_x_position(
    self,
    x: float,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    z_speed: Optional[float] = None,
    z_acceleration: Optional[float] = None,
  ) -> None:
    """Move the gantry along X. The channels share it, so they all move.

    The arm's own axis move, which leaves Y and Z where they are.

    Args:
      x: target x in mm.
      speed: speed in mm/s. Defaults to the arm's `default_speed`.
      acceleration: acceleration in mm/s2. Defaults to the arm's `default_acceleration`.
      minimum_traverse_height_start: raise every channel standing below this height, in mm, before
        the arm travels. `default_minimum_traverse_height` when None; 0 raises nothing.
      z_speed: how fast to raise them, in mm/s. `default_z_speed` when None.
      z_acceleration: the Z drive acceleration for the raise, in mm/s2, then restored.

    Raises:
      ValueError: If a channel cannot reach `x`, or a speed or acceleration is out of range.
      RuntimeError: If there is no arm to move.
    """
    arm = None if self._driver is None else self._driver.x_arm
    if arm is None:
      raise RuntimeError("no arm to move; have you called `prep.setup()`?")
    await arm.move_to_x_position(
      x,
      speed=speed,
      acceleration=acceleration,
      minimum_traverse_height_start=minimum_traverse_height_start,
      z_speed=z_speed,
      z_acceleration=z_acceleration,
    )

  # -- y position ----------------------------------------------------------------------------------

  async def request_y_positions(self) -> List[float]:
    """Request where every channel is along Y, in one command.

    `GetPositions` answers for all of them at once. Each answer is recorded on the resource modelling
    that channel, as the STAR driver's `request_y_positions` records it.

    Returns:
      The position of each channel in mm, back to front.
    """
    positions = [coord.y for coord in await self._unchecked_fw_request_positions()]
    for channel, y in enumerate(positions):
      self.update_location_by_reference_point(channel, y=y)
    return positions

  async def request_y_position(self, channel: int) -> float:
    """Request Y position of pipettor channel n (in mm).

    Analogous to STARBackend.request_y_position().

    Args:
      channel: Channel index (0=rearmost).

    Returns:
      Y position in mm.
    """
    positions = await self.request_locations()
    if channel >= len(positions):
      raise ValueError(f"Channel {channel} out of range ({len(positions)} channels).")
    return float(positions[channel].y)

  async def _unchecked_fw_move_y_absolute(self, ys: Dict[int, float], speed: float) -> None:
    """Send `ChannelXYZCoordinator.MoveYAbsolute` without checks.

    Args:
      ys: target y in mm, keyed by channel, 0-indexed from the back.
      speed: speed in mm/s.
    """
    await self._driver.send_command(
      PrepCmd.PrepMoveYAbsolute(
        channels=[
          PrepCmd.ChannelYPositionParameters(
            default_values=False, channel=self.channel_enum(channel), y_position=y
          )
          for channel, y in sorted(ys.items())
        ],
        velocity=speed,
      )
    )

  def _check_ys_by_channel(self, ys: Dict[int, float]) -> None:
    """Raise unless `ys` maps channels that exist to a y each."""
    if not isinstance(ys, dict):
      raise TypeError(
        f"ys maps each channel to its y in mm, e.g. {{0: 50, 1: 20}} for channel 0 at 50 and "
        f"channel 1 at 20; got {ys!r}"
      )
    missing = sorted(c for c in ys if not 0 <= c < self.num_channels)
    if missing:
      names = " or ".join(str(c) for c in missing)
      have = " and ".join(str(c) for c in range(self.num_channels))
      raise ValueError(f"no channel {names} on this Prep: its channels are {have}, 0 at the back")

  async def move_to_y_positions(
    self, ys: Dict[int, float], make_space: bool = False, speed: Optional[float] = None
  ) -> None:
    """Move channels along Y together.

    A channel the caller names goes where it is sent, at the height it stands at. A channel shoved
    aside to make that possible is not one the caller is watching, so it goes up to Z safety first
    rather than travelling through whatever it was standing in.

    Args:
      ys: target y in mm, keyed by channel, 0-indexed from the back.
      make_space: whether channels not named may move to keep the minimum spacing.
      speed: speed in mm/s. Defaults to `default_y_speed`.

    Raises:
      ValueError: If a channel does not exist or cannot reach its y, the channels would be out of
        order or too close, or `speed` is not above 0.
    """
    speed = self.default_y_speed if speed is None else speed
    if speed <= 0:
      raise ValueError(f"speed must be above 0 mm/s, is {speed}")
    self._check_ys_by_channel(ys)
    if not ys:
      return
    positions = await self.request_locations()
    targets = {i: position.y for i, position in enumerate(positions)}
    targets.update(ys)

    if make_space:
      targets = self._make_space(targets, named=ys)

    for channel, y in targets.items():
      # Destinations only: a channel cannot be out of reach of where it already stands.
      if y != positions[channel].y:
        self._check_reachable(channel, "y", y)
    self._check_y_spacing(targets, named=ys, make_space_available=not make_space)
    self._check_head8_clearance(targets, make_space)

    shoved = [
      channel for channel, y in targets.items() if channel not in ys and y != positions[channel].y
    ]
    if shoved:
      await self.move_to_safe_z(shoved)
    if make_space and 0 in targets:
      await self._make_space_for_head8(targets[0])

    try:
      await self._unchecked_fw_move_y_absolute(targets, speed)
    finally:
      await self._record_where_they_stopped()

  async def move_to_y_position(self, channel: int, y: float, speed: Optional[float] = None) -> None:
    """Move one channel along Y.

    Args:
      channel: which channel, 0-indexed from the back.
      y: target y in mm.
      speed: speed in mm/s. Defaults to `default_y_speed`.

    Raises:
      ValueError: As `move_to_y_positions`.
    """
    await self.move_to_y_positions({channel: y}, speed=speed)

  # -- z position ----------------------------------------------------------------------------------

  async def request_z_positions(self) -> List[float]:
    """Request where every channel is along Z, in one command.

    `GetPositions` answers for all of them at once, in the deck's frame, as it does for X and Y: the
    Z drives answer in their own. Each answer is recorded on the resource modelling that channel.

    Returns:
      The position of each channel in mm, back to front.
    """
    positions = [coord.z for coord in await self._unchecked_fw_request_positions()]
    for channel, z in enumerate(positions):
      self.update_location_by_reference_point(channel, z=z)
    return positions

  async def request_z_position(self, channel: int) -> float:
    """Request Z position of pipettor channel n (in mm).

    Analogous to STARBackend.request_z_position().

    Args:
      channel: Channel index (0=rearmost).

    Returns:
      Z position in mm.
    """
    positions = await self.request_locations()
    if channel >= len(positions):
      raise ValueError(f"Channel {channel} out of range ({len(positions)} channels).")
    return float(positions[channel].z)

  async def request_tool_bottom_z_positions(self) -> Dict[int, float]:
    """Read where the bottom of the tip on every channel is.

    Every channel has to carry one, as the STAR driver requires: a channel with no tip has no tool
    bottom. Records each channel's shaft end on the resource modelling it.

    Returns:
      The bottom of each channel's tip in mm, keyed by channel, 0-indexed from the back.

    Raises:
      ValueError: If any channel carries no tip.
    """
    tips = await self.sense_tip_presence()
    missing = [
      channel for channel in range(self.num_channels) if channel >= len(tips) or not tips[channel]
    ]
    if missing:
      raise ValueError(f"channels {missing} carry no tip, so they have no tool bottom to read")
    bottoms = {
      channel: coord.z for channel, coord in enumerate(await self._unchecked_fw_request_positions())
    }
    # What comes back is each tip's bottom, but the model references the ends of the shafts, so those
    # are read for the model.
    for channel in bottoms:
      self.update_location_by_reference_point(
        channel, z=await self.request_stop_disc_z_position(channel)
      )
    return bottoms

  async def request_tool_bottom_z_position(self, channel: int) -> float:
    """Request the Z position of the tip bottom on the specified channel.

    GetPositions returns tip-adjusted Z when a tip is mounted — the reported Z
    is the tip bottom position, not the channel head. Verified empirically:
    channel at traverse (167.5mm) with 50uL NTR tip (extension 42.4mm) reports
    Z=125.1mm = 167.5 - 42.4.

    Requires a tip to be mounted (verified via sleeve sensor).

    Analogous to STARBackend.request_tool_bottom_z_position().

    Args:
      channel: Channel index (0=rearmost).

    Returns:
      Tip bottom Z position in mm.

    Raises:
      RuntimeError: If no tip is present on the channel.
    """
    tip_presence = await self.sense_tip_presence()
    if channel >= len(tip_presence) or not tip_presence[channel]:
      raise RuntimeError(f"No tip mounted on channel {channel}")

    return await self.request_z_position(channel)

  async def request_stop_disc_z_position(self, channel: int) -> float:
    """Request the Z position of the channel probe/head (excluding tip).

    Since GetPositions returns tip-adjusted Z when a tip is mounted, this
    method queries the firmware's held tip definition (GetTipDefinitionHeld on the
    Pipettor, looked up by name) to get the tip length and adds it back.

    When no tip is mounted, returns the same value as request_z_position().

    Analogous to STARBackend.request_stop_disc_z_position().

    Args:
      channel: Channel index (0=rearmost).

    Returns:
      Channel head Z position in mm (excluding tip).
    """
    z = await self.request_z_position(channel)
    tip_presence = await self.sense_tip_presence()
    if channel < len(tip_presence) and tip_presence[channel]:
      z += await self.request_held_tip_length()
    return round(z, 2)

  async def request_held_tip_length(self) -> float:
    """Request the length of the tip the channels hold, below the stop disc.

    From the tip definition the firmware was given at pickup (`Pipettor.GetTipDefinitionHeld`, by
    name: its ids are not the same on every firmware version).

    Returns:
      The tip's length beyond the fitting depth in mm, 0 when no tip is held.
    """
    raw = await self._driver.request_by_name(PIPETTOR_OBJECT_PATH, "GetTipDefinitionHeld")
    return round(
      float(parse_into_struct(HoiParamsParser(raw), PrepCmd.HeldTipDefinition).value.length), 2
    )

  async def move_tool_bottom_to_z_positions(
    self,
    zs: Dict[int, float],
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
  ) -> None:
    """Move the tool bottom of channels along Z together.

    Args:
      zs: target tool-bottom z in mm, keyed by channel, 0-indexed from the back.
      speed: speed in mm/s. Defaults to `default_z_speed`.
      acceleration: Z drive acceleration in mm/s2 for this move, then restored. None leaves it.

    Raises:
      ValueError: If a channel does not exist or cannot reach its z, `speed` is outside
        `configuration.z_speed_range`, or `acceleration` is not above 0.
    """
    speed = self.default_z_speed if speed is None else speed
    low, high = self.configuration.z_speed_range
    if not low <= speed <= high:
      raise ValueError(f"speed must be between {low} and {high} mm/s, is {speed}")
    if acceleration is not None and acceleration <= 0:
      raise ValueError(f"acceleration must be above 0 mm/s2, is {acceleration}")
    if not zs:
      return
    positions = await self.request_locations()
    for channel in zs:
      if not 0 <= channel < len(positions):
        raise ValueError(f"Channel {channel} out of range ({len(positions)} channels).")
    for channel, z in zs.items():
      self._check_reachable(channel, "z", z)
    targets = {i: position.z for i, position in enumerate(positions)}
    targets.update(zs)

    try:
      async with self._temporary_z_drive_acceleration(acceleration):
        await self._unchecked_fw_move_z_absolute(targets, speed)
    finally:
      await self._record_where_they_stopped()

  @asynccontextmanager
  async def _temporary_z_drive_acceleration(
    self, acceleration: Optional[float]
  ) -> AsyncIterator[None]:
    """Set every channel's Z drive acceleration for the enclosed block, then `default_z_acceleration`.

    Args:
      acceleration: acceleration in mm/s2, or None to leave the drives unchanged.
    """
    if acceleration is None:
      yield
      return
    drives = [c.zdrive for c in self.channels if c.zdrive is not None]
    set_: List[Address] = []
    try:
      for drive in drives:
        await self._driver.send_command(
          PrepCmd.PrepZDriveSetAcceleration(dest=drive, value=acceleration)
        )
        set_.append(drive)
      yield
    finally:
      for drive in set_:
        try:
          await self._driver.send_command(
            PrepCmd.PrepZDriveSetAcceleration(dest=drive, value=self.default_z_acceleration)
          )
        except Exception:
          logger.warning(
            "could not put the Z drive acceleration at %s back to %s mm/s2",
            drive,
            self.default_z_acceleration,
            exc_info=True,
          )

  async def _unchecked_fw_move_z_absolute(self, zs: Dict[int, float], speed: float) -> None:
    """Send `ChannelXYZCoordinator.MoveZAbsolute` without checks.

    Args:
      zs: target tool-bottom z in mm, keyed by channel, 0-indexed from the back.
      speed: speed in mm/s.
    """
    await self._driver.send_command(
      PrepCmd.PrepMoveZAbsolute(
        channels=[
          PrepCmd.ChannelZPositionParameters(
            default_values=False, channel=self.channel_enum(channel), z_position=z
          )
          for channel, z in sorted(zs.items())
        ],
        velocity=speed,
      )
    )

  async def move_tool_bottom_to_z_position(
    self,
    channel: int,
    z: float,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
  ) -> None:
    """Move the tool bottom of one channel along Z.

    Args:
      channel: which channel, 0-indexed from the back.
      z: target tool-bottom z in mm.
      speed: speed in mm/s. Defaults to `default_z_speed`.
      acceleration: Z drive acceleration in mm/s2 for this move, then restored. None leaves it.

    Raises:
      ValueError: As `move_tool_bottom_to_z_positions`.
    """
    await self.move_tool_bottom_to_z_positions({channel: z}, speed=speed, acceleration=acceleration)

  async def move_stop_disc_to_z_positions(
    self,
    zs: Dict[int, float],
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
  ) -> None:
    """Move the stop disc of channels along Z together.

    Args:
      zs: target stop-disc z in mm, keyed by channel, 0-indexed from the back.
      speed: speed in mm/s. Defaults to `default_z_speed`.
      acceleration: Z drive acceleration in mm/s2 for this move, then restored. None leaves it.

    Raises:
      ValueError: If a channel does not exist or cannot reach its z, or `speed` or `acceleration` is
        not above 0.
    """
    # The firmware positions the tool bottom, so what a channel carries comes off each height.
    overhangs = await self.request_tip_overhangs()
    out_of_range = sorted(channel for channel in zs if channel not in overhangs)
    if out_of_range:
      raise ValueError(
        f"channels must be between 0 and {self.num_channels - 1}, are {out_of_range}"
      )
    targets = {}
    for channel, z in zs.items():
      overhang = overhangs[channel]
      targets[channel] = z if overhang is None else z - overhang
    await self.move_tool_bottom_to_z_positions(targets, speed=speed, acceleration=acceleration)

  async def move_stop_disc_to_z_position(
    self,
    channel: int,
    z: float,
    speed: Optional[float] = None,
    acceleration: Optional[float] = None,
  ) -> None:
    """Move the stop disc of one channel along Z.

    Args:
      channel: which channel, 0-indexed from the back.
      z: target stop-disc z in mm.
      speed: speed in mm/s. Defaults to `default_z_speed`.
      acceleration: Z drive acceleration in mm/s2 for this move, then restored. None leaves it.

    Raises:
      ValueError: As `move_stop_disc_to_z_positions`.
    """
    await self.move_stop_disc_to_z_positions({channel: z}, speed=speed, acceleration=acceleration)

  async def move_to_safe_z(self, channels: Optional[List[int]] = None) -> None:
    """Move the given channels' Z axes up to safe (traverse) height (cmd=28).

    Use after picking up a tool or before returning a tool to avoid collisions
    during XY moves. The instrument uses its configured safe/traverse height;
    no height parameter is sent.

    Args:
      channels: Channel indices to move (0=rearmost). None = all channels.
    """
    if channels is None:
      channels = list(range(self.num_channels))
    else:
      channels = sorted(set(channels))
    if not channels:
      return
    if max(channels) >= self.num_channels or min(channels) < 0:
      raise ValueError(f"channels must be between 0 and {self.num_channels - 1}, are {channels}")
    try:
      await self._unchecked_fw_move_z_up_to_safe(channels)
      # Nothing to record as asked: the firmware chooses the height. The read below records it.
    finally:
      await self._record_where_they_stopped()

  async def _unchecked_fw_move_z_up_to_safe(self, channels: List[int]) -> None:
    """Send MoveZUpToSafe for these channels. Nothing is guarded and nothing is recorded.

    Args:
      channels: channel indices, 0-indexed from the back.
    """
    await self._driver.send_command(
      PrepCmd.PrepMoveZUpToSafe(channels=[self.channel_enum(ch) for ch in channels])
    )

  # -- xyz position --------------------------------------------------------------------------------

  async def move_to_xy_positions(
    self,
    x: float,
    ys: Dict[int, float],
    *,
    make_space: bool = False,
    minimum_traverse_height_start: Optional[float] = None,
    via_lane: bool = False,
    x_speed: Optional[float] = None,
    x_speed_scale: Optional[int] = None,
    z_speed: Optional[float] = None,
    z_acceleration: Optional[float] = None,
  ) -> None:
    """Move the channels across the deck, travelling at one height.

    Every channel below `minimum_traverse_height_start` is raised to it first, and the lateral move is
    sent with Z already there. Left to itself the gantry drives X, Y and Z at once from some
    positions.

    Args:
      x: where to send the gantry, in mm. The channels share it.
      ys: where to send each channel, in mm, keyed by channel, 0-indexed from the back. A channel
        left out keeps its Y, and is raised with the others.
      make_space: whether channels not named may move in Y to keep the minimum spacing. Without it,
        a named channel sent past a channel that stays put is refused.
      minimum_traverse_height_start: the height to raise every low channel to before travelling,
        in mm. `default_minimum_traverse_height`
        when None; 0 raises nothing, so the channels travel at the height they stand at.
      via_lane: travel by the firmware's lane - Y, then X - rather than both together.
      x_speed: how fast to drive X, in mm/s, set as the nearest X speed scale and put back after.
        `default_x_speed` when the move takes the gantry to another x.
      x_speed_scale: the X speed scale itself, in percent, 1 to 100, instead of `x_speed`.
      z_speed: how fast to raise the channels, in mm/s. `default_z_speed` when None.
      z_acceleration: the Z drive acceleration for the raise, in mm/s2, then restored. None leaves
        it.

    Raises:
      ValueError: If a channel does not exist, a position is out of its reach, the channels would
        stand closer than they may in Y, or a speed or scale is out of range.
      RuntimeError: If a speed scale is given but there is no driver to set it through.
    """
    # Arguments
    self._check_ys_by_channel(ys)
    if not ys:
      return
    if x_speed is not None and x_speed_scale is not None:
      raise ValueError("give x_speed or x_speed_scale, not both")
    channels = sorted(ys)
    traverse = (
      self.default_minimum_traverse_height
      if minimum_traverse_height_start is None
      else minimum_traverse_height_start
    )

    # Where every channel ends up, the ones not named included: they ride the same gantry, so they
    # are what the spacing is judged on, and what may have to move for the named ones to arrive.
    standing = await self.request_locations()
    final_y = {channel: at.y for channel, at in enumerate(standing)}
    final_y.update(ys)
    if make_space:
      final_y = self._make_space(final_y, named=channels)

    ceilings = {}
    for channel in range(len(standing)):
      window = (
        self.configuration.channels[channel].z_range
        if channel < len(self.configuration.channels)
        else None
      )
      # The device reports each channel's Z window for whatever is attached to it, so a channel
      # carrying something travels as high as it goes rather than to the traverse height.
      ceilings[channel] = traverse if window is None else min(traverse, window[1])

    moving = sorted(final_y) if make_space else channels
    for channel in moving:
      self._check_reachable(channel, "x", x)
      # Destinations only: a channel cannot be out of reach of where it already stands.
      if final_y[channel] != standing[channel].y:
        self._check_reachable(channel, "y", final_y[channel])
    self._check_y_spacing(final_y, named=channels, make_space_available=not make_space)
    self._check_head8_clearance(final_y, make_space)

    arm = None if self._driver is None else self._driver.x_arm
    x_arm_configuration = arm.configuration if arm is not None else XArmConfiguration()
    if x_speed is not None:
      x_speed_scale = x_arm_configuration.speed_to_scale_percent(x_speed)
    if x_speed_scale is not None and not 1 <= x_speed_scale <= 100:
      raise ValueError(f"x speed scale must be between 1 and 100 percent, is {x_speed_scale}")
    if x_speed_scale is not None and self._driver is None:
      raise RuntimeError("speed scales are set through the driver, and this has none")
    named_speed = x_speed is not None or x_speed_scale is not None
    if make_space and 0 in final_y:
      # Back, away from the channels, so nothing is raised for it first.
      await self._make_space_for_head8(final_y[0])

    restore_x: Optional[int] = None
    try:
      # Every channel rides the gantry, so a channel that is low travels low: all are raised, each
      # as high as it goes.
      below = {
        channel: ceilings[channel]
        for channel, at in enumerate(standing)
        if at.z < ceilings[channel]
      }
      if below:
        await self.move_tool_bottom_to_z_positions(
          below, speed=z_speed, acceleration=z_acceleration
        )

      # With no speed named, the default is set only for a move that takes the gantry somewhere.
      if not named_speed and not (standing and standing[0].x == x):
        x_speed_scale = x_arm_configuration.speed_to_scale_percent(self.default_x_speed)
      if self._driver is not None and x_speed_scale is not None:
        restore_x = await self._driver.request_x_speed_scale()
        await self._driver.set_x_speed_scale(x_speed_scale)

      # A floor, not a height: a channel standing above it travels where it stands, and only what
      # is below it is brought up. Sending the floor to every channel would drive the high ones down.
      heights = {channel: max(ceilings[channel], standing[channel].z) for channel in moving}
      # Where the move is going, recorded as it is sent: on the answer the model would already be a
      # whole move behind the device. The read below still has the last word.
      if arm is not None:
        arm.update_location_by_reference_point(x)
      for channel in moving:
        self.update_location_by_reference_point(channel, y=final_y[channel], z=heights[channel])
      await self._unchecked_fw_move_to_position(
        x,
        moving,
        [final_y[channel] for channel in moving],
        [heights[channel] for channel in moving],
        via_lane=via_lane,
      )
    finally:
      try:
        if self._driver is not None and restore_x is not None:
          await self._driver.set_x_speed_scale(restore_x)
      finally:
        await self._record_where_they_stopped()

  async def move_to_location(
    self,
    location: Union[Coordinate, List[Coordinate]],
    use_channels: Optional[Union[int, List[int]]] = 0,
    *,
    make_space: bool = False,
    minimum_traverse_height_start: Optional[float] = None,
    via_lane: bool = False,
    x_speed: Optional[float] = None,
    x_speed_scale: Optional[int] = None,
    z_speed: Optional[float] = None,
    z_acceleration: Optional[float] = None,
  ) -> None:
    """Move channels to locations on the deck: raise, travel, descend.

    Three moves the gantry cannot blend into one another. Each records where it left the channels,
    so this has no `finally` of its own; what it raises, it raises before anything has moved.

    Args:
      location: where to send each channel's reference point, in mm on the deck. One location, or
        one per channel in the order of `use_channels`.
      use_channels: which channels, 0-indexed from the back. One index, or a list. Defaults to 0.
      minimum_traverse_height_start: the height to raise every low channel to before travelling,
        in mm. `default_minimum_traverse_height`
        when None; 0 raises nothing, so the channels travel at the height they stand at.
      via_lane: travel by the firmware's lane - Y, then X - rather than both together.
      x_speed: how fast to drive X for the lateral move, in mm/s.
      x_speed_scale: the X speed scale itself, in percent, instead of `x_speed`.
      z_speed: how fast to raise and to descend, in mm/s. `default_z_speed` when None.
      z_acceleration: the Z drive acceleration for both, in mm/s2, then restored. None leaves it.

    Raises:
      ValueError: As `move_to_xy_positions`, and if the locations do not match the channels named
        or do not share one x.
    """
    if isinstance(use_channels, list):
      channels = list(use_channels)
    else:
      channels = [0 if use_channels is None else int(use_channels)]
    locations = location if isinstance(location, list) else [location] * len(channels)
    if len(locations) != len(channels):
      raise ValueError(f"{len(locations)} locations given for {len(channels)} channels")
    if len({point.x for point in locations}) > 1:
      raise ValueError(
        f"the channels share one gantry, so every location needs the same x; got "
        f"{sorted({point.x for point in locations})}"
      )
    for channel, point in zip(channels, locations):
      self._check_reachable(channel, "z", point.z)

    await self.move_to_xy_positions(
      locations[0].x,
      {channel: point.y for channel, point in zip(channels, locations)},
      make_space=make_space,
      minimum_traverse_height_start=minimum_traverse_height_start,
      via_lane=via_lane,
      x_speed=x_speed,
      x_speed_scale=x_speed_scale,
      z_speed=z_speed,
      z_acceleration=z_acceleration,
    )
    await self.move_tool_bottom_to_z_positions(
      {channel: point.z for channel, point in zip(channels, locations)},
      speed=z_speed,
      acceleration=z_acceleration,
    )

  # ----------------------------------------
  # Probing
  # ----------------------------------------

  # -- x probing (capacitive only) -----------------------------------------------------------------

  # How close to a search start counts as being at it. A device answers where it stopped, which is
  # never exactly where it was sent, so an exact comparison sends every probe travelling again.
  AT_SEARCH_START = 0.1

  async def _diameter_that_probes(
    self,
    channel_idx: int,
    allow_without_tip: bool,
    tip_bottom_diameter: float,
    stop_disc_diameter: float,
  ) -> float:
    """What the channel would meet a surface with, in mm, refusing a bare channel unless allowed.

    A probe answers where the surface is, not where the channel stopped, so it has to know what did
    the touching: the tip on the channel, or the stop disc it would touch with bare.

    Args:
      channel_idx: the probing channel.
      allow_without_tip: whether a channel with no tip on it may probe.
      tip_bottom_diameter: diameter of the tip bottom in mm, when a tip is mounted.
      stop_disc_diameter: diameter of the stop disc (tip mounting shaft) in mm, when none is.

    Returns:
      The diameter of whichever of the two is on the channel, in mm.

    Raises:
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False.
    """
    tips = await self.sense_tip_presence()
    has_tip = 0 <= channel_idx < len(tips) and tips[channel_idx]
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel_idx}; pass allow_without_tip=True to probe without one"
      )
    return tip_bottom_diameter if has_tip else stop_disc_diameter

  async def probe_x_using_clld(
    self,
    channel_idx: int,
    direction: Literal["left", "right"],
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    sensitivity: Optional[int] = None,
    detect_mode: int = 2,
    post_detection_distance: float = 2.0,
    tip_bottom_diameter: float = 1.2,
    stop_disc_diameter: float = 7.0,
    allow_without_tip: bool = False,
  ) -> Optional[float]:
    """Probe a conductive surface along X with the channel's cLLD, in 0.1 mm arm steps.

    Args:
      channel_idx: detecting channel, 0-indexed from the back.
      direction: "left" (decreasing x) or "right" (increasing x).
      search_start_position: where to search from in mm. The arm travels there first unless it is
        already there, raising every channel below `minimum_traverse_height_start` on the way and
        putting this one back down to where it stood. Searches from where the arm is when None.
      search_end_position: search end in mm. Defaults to the end of the channels' X range.
      minimum_traverse_height_start: height to raise every low channel to before travelling to
        `search_start_position`, in mm. `default_minimum_traverse_height` when None. A lower value
        asserts the lateral path is clear, which the driver cannot check.
      sensitivity: cLLD sensitivity. Defaults to `default_clld_sensitivity`.
      detect_mode: cLLD detect mode. What the modes mean is not known; only 2 has worked along X.
      post_detection_dist: back-off after a detection in mm.
      tip_bottom_diameter: diameter of the tip bottom in mm, when a tip is mounted.
      stop_disc_diameter: diameter of the stop disc (tip mounting shaft) in mm, when none is.
      allow_without_tip: whether to probe without a mounted tip. False requires one.

    Returns:
      Surface x position in mm, rounded to 0.01 mm, or None when nothing was detected.

    Raises:
      ValueError: If an argument is out of range or `search_end_position` is not ahead of the arm.
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False, there is no X arm,
        the X range is unknown, or the channel has no cLLD objects.
    """
    # Tip: required unless allow_without_tip; what touches is the tip, or the stop disc
    diameter = await self._diameter_that_probes(
      channel_idx, allow_without_tip, tip_bottom_diameter, stop_disc_diameter
    )

    # Arguments
    if not 0 <= channel_idx < self.num_channels:
      raise ValueError(
        f"channel_idx must be between 0 and {self.num_channels - 1}, is {channel_idx}"
      )
    if direction not in ("left", "right"):
      raise ValueError(f"direction must be 'left' or 'right', is {direction!r}")
    arm = self._driver.x_arm
    if arm is None:
      raise RuntimeError("no X arm to move; have you called `prep.setup()`?")
    # Search range: the channels' X range
    left = direction == "left"
    ranges = [c.x_range for c in self.configuration.channels if c.x_range is not None]
    if not ranges:
      raise RuntimeError("the channels' X range has not been read")
    low, high = max(r[0] for r in ranges), min(r[1] for r in ranges)
    end = (low if left else high) if search_end_position is None else search_end_position
    if not low <= end <= high:
      raise ValueError(
        f"search_end_position={end} is outside the channels' X range [{low:.2f}, {high:.2f}]"
      )
    standing = (await self.request_locations())[channel_idx]
    if search_start_position is not None:
      self._check_reachable(channel_idx, "x", search_start_position)
      if abs(search_start_position - standing.x) > self.AT_SEARCH_START:
        # There first, the way any travel goes: up, across, and back down to the height the caller
        # had the channel at, so the search itself is X alone. An arm already at the start is left
        # alone. The outbound path is unknown, so it raises unless the caller says otherwise; the
        # back-off below needs no such height because it retraces the line just searched.
        await arm.move_to_x_position(
          search_start_position, minimum_traverse_height_start=minimum_traverse_height_start
        )
        await self.move_tool_bottom_to_z_positions({channel_idx: standing.z})
        standing = (await self.request_locations())[channel_idx]
    here = standing.x
    if (end >= here) if left else (end <= here):
      raise ValueError(f"a {direction} search from x={here:.2f} cannot end at x={end:.2f} mm")

    # Search until the channel detects or the search ends
    sensitivity = self.default_clld_sensitivity if sensitivity is None else sensitivity
    detected_x = await self._search_x_using_clld(channel_idx, here, end, detect_mode, sensitivity)
    if detected_x is None:
      return None

    post_detection_x_position = (
      min(detected_x + post_detection_distance, high)
      if left
      else max(detected_x - post_detection_distance, low)
    )
    await arm.move_to_x_position(
      post_detection_x_position, minimum_traverse_height_start=standing.z
    )
    surface = detected_x - diameter / 2 if left else detected_x + diameter / 2

    return round(surface, 2)

  async def _search_x_using_clld(
    self,
    channel_idx: int,
    here: float,
    end: float,
    detect_mode: int,
    sensitivity: int,
  ) -> Optional[float]:
    """Step the arm in 0.1 mm steps with the channel's cLLD on, until it detects or reaches `end`.

    Args:
      channel_idx: detecting channel, 0-indexed from the back.
      here: the arm's x where the search starts, in mm.
      end: search end in mm.
      detect_mode: cLLD detect mode.
      sensitivity: cLLD sensitivity.

    Returns:
      The channel's x where it detected, in mm, or None.
    """
    arm = self._driver.x_arm
    if arm is None:
      raise RuntimeError("no X arm to move; have you called `prep.setup()`?")
    channel = self.channels[channel_idx]
    offset = await arm._request_axis_offset()
    step = 0.1  # mm between status reads
    # The steps are what the search is: a speed above them only overshoots between reads, and one
    # below them makes the search take longer than the surface is worth.
    speed = 5.0
    try:
      async with (
        arm._temporary_x_axis_profile(speed=speed),
        channel.clld_detection(detect_mode, sensitivity),
      ):
        x = here
        while x != end:
          x = max(x - step, end) if end < here else min(x + step, end)
          await arm._unchecked_fw_move_absolute(x - offset)
          if await channel.request_clld_detected():
            return (await self.request_locations())[channel_idx].x
    finally:
      await arm._record_where_it_stopped()
    return None

  # -- y probing (capacitive only) -----------------------------------------------------------------

  async def _unchecked_fw_y_axis_seek_capacitive_lld(
    self,
    yaxis: Address,
    position: float,
    speed: float,
    detect_mode: int,
    sensitivity: int,
    read_timeout: Optional[float] = None,
  ) -> PrepCmd.PrepYAxisSeekCapacitiveLld.Response:
    """Send `YAxis.SeekCapacitiveLld` without checks.

    Args:
      yaxis: the channel's Y axis.
      position: search end in the channel's Y drive frame, in mm.
      speed: search speed in mm/s.
      detect_mode: cLLD detect mode.
      sensitivity: cLLD sensitivity.
      read_timeout: answer timeout in seconds. Defaults to the link's.

    Returns:
      The firmware's answer, with positions in the Y drive frame.
    """
    return await self._driver.send_command(
      PrepCmd.PrepYAxisSeekCapacitiveLld(
        dest=yaxis,
        position=position,
        velocity=speed,
        detect_mode=detect_mode,
        sensitivity=sensitivity,
      ),
      read_timeout=read_timeout,
    )

  async def probe_y_using_clld(
    self,
    channel_idx: int,
    direction: Literal["forward", "backward"],
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    minimum_traverse_height_start: Optional[float] = None,
    search_speed: float = 10.0,
    sensitivity: Optional[int] = None,
    detect_mode: int = 2,
    post_detection_distance: float = 2.0,
    tip_bottom_diameter: float = 1.2,
    stop_disc_diameter: float = 7.0,
    allow_without_tip: bool = False,
  ) -> Optional[float]:
    """Probe a conductive surface along Y with the channel's YAxis cLLD seek.

    Args:
      channel_idx: which channel, 0-indexed from the back.
      direction: "forward" (decreasing y) or "backward" (increasing y).
      search_start_position: where to search from in mm. The channel travels there first unless it
        is already there, raising every channel below `minimum_traverse_height_start` on the way,
        making room for it, and coming back down to where it stood. Searches from where the channel
        stands when None.
      search_end_position: search end in mm. Defaults to as far as the channel may go.
      minimum_traverse_height_start: height to raise every low channel to before travelling to
        `search_start_position`, in mm. `default_minimum_traverse_height` when None. A lower value
        asserts the lateral path is clear, which the driver cannot check.
      search_speed: search speed in mm/s.
      sensitivity: cLLD sensitivity. Defaults to `default_clld_sensitivity`.
      detect_mode: cLLD detect mode.
      post_detection_dist: back-off after a detection in mm.
      tip_bottom_diameter: diameter of the tip bottom in mm, when a tip is mounted.
      stop_disc_diameter: diameter of the stop disc (tip mounting shaft) in mm, when none is.
      allow_without_tip: whether to probe without a mounted tip. False requires one.

    Returns:
      Surface y position in mm, rounded to 0.01 mm, or None when nothing was detected.

    Raises:
      ValueError: If an argument is out of range, or `search_end_position` is not ahead of the
        channel.
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False, the channel's Y
        window is unknown, or it has no Y axis.
    """
    # Tip: required unless allow_without_tip; what touches is the tip, or the stop disc
    diameter = await self._diameter_that_probes(
      channel_idx, allow_without_tip, tip_bottom_diameter, stop_disc_diameter
    )

    # Arguments
    if not 0 <= channel_idx < self.num_channels:
      raise ValueError(
        f"channel_idx must be between 0 and {self.num_channels - 1}, is {channel_idx}"
      )
    if direction not in ("forward", "backward"):
      raise ValueError(f"direction must be 'forward' or 'backward', is {direction!r}")
    if search_speed <= 0:
      raise ValueError(f"search_speed must be above 0 mm/s, is {search_speed}")
    forward = direction == "forward"
    positions = await self.request_locations()
    if (
      search_start_position is not None
      and abs(search_start_position - positions[channel_idx].y) > self.AT_SEARCH_START
    ):
      # There first, the way the X probe travels to its start: up, across - with the neighbours
      # moved aside as far as the spacing needs - and back down to the height the caller had the
      # channel at. A channel already at the start is left alone. The outbound path is unknown, so
      # it raises unless the caller says otherwise.
      standing = positions[channel_idx]
      if minimum_traverse_height_start is not None and minimum_traverse_height_start <= standing.z:
        await self.move_to_y_positions({channel_idx: search_start_position}, make_space=True)
      else:
        await self.move_to_xy_positions(
          standing.x,
          {channel_idx: search_start_position},
          minimum_traverse_height_start=minimum_traverse_height_start,
          make_space=True,
        )
        await self.move_tool_bottom_to_z_positions({channel_idx: standing.z})
      positions = await self.request_locations()

    here = positions[channel_idx]

    # Search range: the Y window, and the neighbours at their minimum spacing
    window = (
      self.configuration.channels[channel_idx].y_range
      if channel_idx < len(self.configuration.channels)
      else None
    )
    if window is None:
      raise RuntimeError(f"channel {channel_idx}'s Y window has not been read")
    low, high = window

    # An end the caller named is one they mean: the neighbour standing in the way of it steps aside,
    # rather than the search being refused for room the caller cannot see. Checked against the
    # channel's own window first, so nothing moves for a search it could never make.
    if search_end_position is not None:
      if not low <= search_end_position <= high:
        raise ValueError(
          f"search_end_position={search_end_position} is outside the range channel {channel_idx} "
          f"may reach, [{low:.2f}, {high:.2f}]"
        )
      if (search_end_position >= here.y) if forward else (search_end_position <= here.y):
        raise ValueError(
          f"a {direction} search from y={here.y:.2f} cannot end at y={search_end_position:.2f} mm"
        )
      # A tenth of a millimetre past the spacing: a device never stops exactly where it is sent,
      # and a neighbour a thousandth short of clear floors the search just above its end.
      targets = {other: at.y for other, at in enumerate(positions)}
      targets[channel_idx] = search_end_position
      aside = {
        other: y - self.AT_SEARCH_START if other > channel_idx else y + self.AT_SEARCH_START
        for other, y in self._make_space(targets, named=[channel_idx]).items()
        if other != channel_idx and y != positions[other].y
      }
      if aside:
        for other, y in aside.items():
          self._check_reachable(other, "y", y)  # refused before anything is raised or moved
        await self.move_to_safe_z(list(aside))
        await self.move_to_y_positions(aside)
        positions = await self.request_locations()

    if channel_idx > 0:
      high = min(
        high, positions[channel_idx - 1].y - self._min_spacing_between(channel_idx - 1, channel_idx)
      )
    if channel_idx + 1 < len(positions):
      low = max(
        low, positions[channel_idx + 1].y + self._min_spacing_between(channel_idx, channel_idx + 1)
      )
    end = (low if forward else high) if search_end_position is None else search_end_position
    if not low <= end <= high:
      raise ValueError(
        f"search_end_position={end} is outside the range channel {channel_idx} may search, "
        f"[{low:.2f}, {high:.2f}]"
      )
    if (end >= here.y) if forward else (end <= here.y):
      raise ValueError(f"a {direction} search from y={here.y:.2f} cannot end at y={end:.2f} mm")
    channel = self.channels[channel_idx] if channel_idx < len(self.channels) else None
    if channel is None or channel.yaxis is None or channel.ydrive is None:
      raise RuntimeError(f"channel {channel_idx} has no Y axis in the firmware tree")

    # Y drive frame offset
    offset = await channel._request_y_drive_position() - here.y

    # Seek until the channel detects or the search ends
    try:
      result = await self._unchecked_fw_y_axis_seek_capacitive_lld(
        channel.yaxis,
        position=end + offset,
        speed=search_speed,
        detect_mode=detect_mode,
        sensitivity=self.default_clld_sensitivity if sensitivity is None else sensitivity,
        read_timeout=abs(end - here.y) / search_speed + 30,
      )
    finally:
      await self._record_where_they_stopped()
    if not result.lld_detected:
      return None

    # Back off inside the search range, and return the surface
    detected_y = float(result.detect_position) - offset
    back_off = (
      min(detected_y + post_detection_distance, high)
      if forward
      else max(detected_y - post_detection_distance, low)
    )
    await self.move_to_y_positions({channel_idx: back_off}, speed=search_speed)
    surface = detected_y - diameter / 2 if forward else detected_y + diameter / 2
    return round(surface, 2)

  # -- z probing (capacitive, force) ---------------------------------------------------------------

  async def _unchecked_fw_z_seek_lld_position(
    self, seek_parameters: List[PrepCmd.LLDChannelSeekParameters]
  ) -> List[PrepCmd.SeekResultParameters]:
    """Send `Pipettor.ZSeekLldPosition` (cmd=29). Nothing is guarded and nothing is recorded.

    Args:
      seek_parameters: one entry per channel to seek.

    Returns:
      The firmware's result for each entry.
    """
    response = await self._driver.send_command(
      PrepCmd.PrepZSeekLldPosition(seek_parameters=seek_parameters)
    )
    return list(response.results)

  async def probe_z_using_clld(
    self,
    channel_idx: int,
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    search_speed: Optional[float] = None,
    sensitivity: Optional[int] = None,
    detect_mode: Optional[int] = None,
    allow_without_tip: bool = False,
    post_detection_distance: float = 2.0,
    move_to_safe_z_position_after: bool = False,
    move_channels_to_safe_pos_after: Optional[bool] = None,
  ) -> Optional[float]:
    """Lower a channel where it stands until its cLLD triggers.

    Args:
      channel_idx: which channel, 0-indexed from the back.
      search_start_position: tip bottom height to search from, in mm. Defaults to where the
        channel stands.
      search_end_position: lowest tip bottom height, in mm. The bottom of the channel's Z range
        when None: a seek that detects nothing goes that far down.
      search_speed: seek speed in mm/s. Defaults to `default_clld_probe_speed`.
      sensitivity: cLLD sensitivity. Defaults to `default_clld_sensitivity`.
      detect_mode: cLLD detect mode. Defaults to `default_clld_detect_mode`.
      allow_without_tip: whether to probe without a mounted tip. False requires one.
      post_detection_distance: how far above the liquid the tip rests afterwards, in mm. The seek
        leaves the tip where it stopped, about 0.1 mm past the surface, when this is 0. A seek
        that detects nothing raises the tip back to the start.
      move_to_safe_z_position_after: whether to raise every channel to Z safety instead.
      move_channels_to_safe_pos_after: deprecated, use `move_to_safe_z_position_after`.

    Returns:
      Detected height in mm, rounded to 0.01 mm, or None.

    Raises:
      ValueError: If an argument is out of range.
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False, the channel
        reports no position, or its Z range is unknown.
    """
    move_to_safe_z_position_after = _get_move_to_safe_z_position_after(
      move_to_safe_z_position_after, move_channels_to_safe_pos_after
    )
    # Tip: required unless allow_without_tip
    if not allow_without_tip:
      tips = await self.sense_tip_presence()
      if 0 <= channel_idx < len(tips) and not tips[channel_idx]:
        raise RuntimeError(
          f"no tip on channel {channel_idx}; pass allow_without_tip=True to probe without one"
        )

    if not 0 <= channel_idx < self.num_channels:
      raise ValueError(
        f"channel_idx must be between 0 and {self.num_channels - 1}, is {channel_idx}"
      )
    positions = await self.request_locations()
    if channel_idx >= len(positions):
      raise RuntimeError(f"channel {channel_idx} reported no position")
    # Sent as the channel stands: given another X or Y, the firmware moves there before seeking,
    # and given another Z it goes up or down to it first. Seeking from where the channel is leaves
    # an approach the caller made in place.
    x, y = positions[channel_idx].x, positions[channel_idx].y
    search_start_position = (
      round(positions[channel_idx].z, 2) if search_start_position is None else search_start_position
    )
    search_speed = self.default_clld_probe_speed if search_speed is None else search_speed
    sensitivity = self.default_clld_sensitivity if sensitivity is None else sensitivity
    detect_mode = self.default_clld_detect_mode if detect_mode is None else detect_mode
    # The Z window is the stop disc's and these heights are the tip bottom's, so what the channel
    # carries moves the range down with it.
    window = (
      self.configuration.channels[channel_idx].z_range
      if channel_idx < len(self.configuration.channels)
      else None
    )
    reach_z = window
    if search_end_position is None:
      if reach_z is None:
        raise RuntimeError(
          f"channel {channel_idx}'s Z range has not been read; pass search_end_position"
        )
      search_end_position = reach_z[0]
    if search_speed <= 0:
      raise ValueError(f"search_speed must be positive, is {search_speed}")
    if search_end_position > search_start_position:
      raise ValueError(
        f"search_end_position={search_end_position} is above search_start_position={search_start_position}"
      )
    if channel_idx < len(self.configuration.channels):
      for name, value in (
        ("search_start_position", search_start_position),
        ("search_end_position", search_end_position),
      ):
        if reach_z is not None and not reach_z[0] <= value <= reach_z[1]:
          raise ValueError(
            f"{name}={value} outside channel {channel_idx} range "
            f"[{reach_z[0]:.1f}, {reach_z[1]:.1f}]"
          )

    seek = PrepCmd.LLDChannelSeekParameters(
      default_values=False,
      channel=self.channel_enum(channel_idx),
      seek_position_x=x,
      seek_position_y=y,
      seek_velocity_z=search_speed,
      seek_height=search_start_position,
      min_seek_height=search_end_position,
      # The seek ends at the higher of this and where it stopped: the search end leaves the tip
      # where it stopped, and saves a return to the start and back down.
      final_position_z=search_end_position,
      lld_sensitivity=sensitivity,
      detect_mode=detect_mode,
    )
    try:
      # The lowest the seek can leave the channel, recorded as it is sent: on the answer the model
      # would already be a whole move behind the device. The read below still has the last word.
      self.update_location_by_reference_point(channel_idx, z=search_end_position)
      results = await self._unchecked_fw_z_seek_lld_position([seek])
    finally:
      await self._record_where_they_stopped()
    result = next(
      (r for r in results if int(r.channel) == int(self.channel_enum(channel_idx))), None
    )
    surface = None if result is None or not result.detected else round(float(result.position), 2)
    if move_to_safe_z_position_after:
      await self.move_to_safe_z()
    elif surface is None:
      await self.move_tool_bottom_to_z_position(channel_idx, search_start_position)
    elif post_detection_distance:
      await self.move_tool_bottom_to_z_position(channel_idx, surface + post_detection_distance)
    return surface

  async def _unchecked_fw_z_axis_seek_obstacle(
    self,
    zaxis: Address,
    start_position: float,
    end_position: float,
    final_position: float,
    speed: float,
    read_timeout: Optional[float] = None,
    on_second_session: bool = False,
  ) -> PrepCmd.PrepZAxisSeekObstacle.Response:
    """Send `ZAxis.SeekObstacle` without checks.

    Args:
      zaxis: the channel's Z axis.
      start_position: search start in the channel's Z drive frame, in mm.
      end_position: search end in the channel's Z drive frame, in mm.
      final_position: height to finish at in the channel's Z drive frame, in mm.
      speed: search speed in mm/s.
      read_timeout: answer timeout in seconds. Defaults to the link's.
      on_second_session: whether to send it on the driver's second session.

    Returns:
      The firmware's answer, with the position in the Z drive frame.
    """
    command = PrepCmd.PrepZAxisSeekObstacle(
      dest=zaxis,
      start_position=start_position,
      end_position=end_position,
      final_position=final_position,
      velocity=speed,
    )
    if on_second_session:
      return await self._driver.send_command_on_second_session(command, read_timeout=read_timeout)
    return await self._driver.send_command(command, read_timeout=read_timeout)

  async def _unchecked_fw_z_axis_seek_capacitive_lld(
    self,
    zaxis: Address,
    position: float,
    speed: float,
    detect_mode: int,
    sensitivity: int,
    read_timeout: Optional[float] = None,
    on_second_session: bool = False,
  ) -> PrepCmd.PrepZAxisSeekCapacitiveLld.Response:
    """Send `ZAxis.SeekCapacitiveLld` without checks: down from where the channel stands.

    Args:
      zaxis: the channel's Z axis.
      position: search end in the channel's Z drive frame, in mm.
      speed: search speed in mm/s.
      detect_mode: cLLD detect mode.
      sensitivity: cLLD sensitivity.
      read_timeout: answer timeout in seconds. Defaults to the link's.
      on_second_session: whether to send it on the driver's second session.

    Returns:
      The firmware's answer, with the position in the Z drive frame.
    """
    command = PrepCmd.PrepZAxisSeekCapacitiveLld(
      dest=zaxis,
      position=position,
      velocity=speed,
      detect_mode=detect_mode,
      sensitivity=sensitivity,
    )
    if on_second_session:
      return await self._driver.send_command_on_second_session(command, read_timeout=read_timeout)
    return await self._driver.send_command(command, read_timeout=read_timeout)

  async def _probe_batch_liquid_heights(
    self,
    batch: ChannelBatch,
    containers: Sequence[Container],
    *,
    z_cavity_bottom: Sequence[float],
    z_start: Sequence[float],
    lld_modes: Sequence[Pipettes.LLDMode],
    search_speed: float,
    n_replicates: int,
    approach_speed: Optional[float] = None,
    sensitivity: Optional[int] = None,
  ) -> Dict[int, List[Optional[float]]]:
    """Search for the liquid in every container of one batch, n times, by each channel's own seek.

    The channels stand at the batch's X/Y. Each round they go to their starts together, then seek
    down to the cavity bottom and stay where they detect: together with a second session, one after
    the other without it.

    Args:
      batch: the channels and which container each has, by job index.
      containers: per job, what each channel searches in. Nothing here reads them.
      z_cavity_bottom: per job, tip bottom height the search ends at, on the deck in mm.
      z_start: per job, tip bottom height the search starts from, on the deck in mm.
      lld_modes: per job; capacitive only.
      search_speed: in mm/s.
      n_replicates: how many rounds.
      approach_speed: the speed the channels go to their starts at, in mm/s. `default_z_speed` when
        None.
      sensitivity: cLLD sensitivity. `default_clld_sensitivity` when None.

    Returns:
      The heights found, in mm on the deck, one list per job index; None where nothing was found.

    Raises:
      ValueError: If a job asks for pressure LLD: it has no seek of its own, only the LLD aspirate.
      RuntimeError: If a channel has no Z axis in the firmware tree.
    """
    jobs = list(zip(batch.channels, batch.indices))
    for channel, job in jobs:
      if lld_modes[job] != self.LLDMode.CAPACITIVE:
        raise ValueError(
          f"job {job}: only capacitive LLD has a seek; {lld_modes[job].name} has none"
        )
      if channel >= len(self.channels) or self.channels[channel].zaxis is None:
        raise RuntimeError(f"channel {channel} has no Z axis in the firmware tree")
    parallel = self._driver._second_io is not None
    found: Dict[int, List[Optional[float]]] = {job: [] for _, job in jobs}
    for _ in range(n_replicates):
      await self.move_tool_bottom_to_z_positions(
        {channel: z_start[job] for channel, job in jobs}, speed=approach_speed
      )
      here = await self.request_locations()
      searches = []
      for i, (channel, job) in enumerate(jobs):
        # The drive frame is the tip bottom plus an offset, read where the channel now stands
        offset = await self.channels[channel]._request_z_drive_position() - here[channel].z
        timeout = (z_start[job] - z_cavity_bottom[job]) / search_speed + 30
        searches.append((channel, z_cavity_bottom[job], offset, timeout, parallel and i > 0))

      async def seek(
        channel: int, end: float, offset: float, timeout: float, second: bool
      ) -> Optional[float]:
        answer = await self._unchecked_fw_z_axis_seek_capacitive_lld(
          cast(Address, self.channels[channel].zaxis),
          position=end + offset,
          speed=search_speed,
          detect_mode=self.default_clld_detect_mode,
          sensitivity=self.default_clld_sensitivity if sensitivity is None else sensitivity,
          read_timeout=timeout,
          on_second_session=second,
        )
        return round(float(answer.detect_position) - offset, 2) if answer.lld_detected else None

      try:
        if parallel:
          heights = await asyncio.gather(*(seek(*search) for search in searches))
        else:
          heights = [await seek(*search) for search in searches]
      finally:
        await self._record_where_they_stopped()
      for (_, job), height in zip(jobs, heights):
        found[job].append(height)
    return found

  def _get_floor_search_end(self, channel: int, z_cavity_bottom: float) -> float:
    """Where a channel's Z-touch stops: `ztouch_search_limit_below_cavity_bottom` under the bottom.

    Args:
      channel: which channel, 0-indexed from the back.
      z_cavity_bottom: the modelled cavity bottom, on the deck in mm.

    Returns:
      The tip bottom height, in mm, no lower than the channel reaches.
    """
    end = round(z_cavity_bottom - self.ztouch_search_limit_below_cavity_bottom, 2)
    window = (
      self.configuration.channels[channel].z_range
      if channel < len(self.configuration.channels)
      else None
    )
    return end if window is None else max(end, window[0])

  @staticmethod
  async def _after(delay: float, search: Awaitable[_T]) -> _T:
    """Run `search` once `delay` seconds have passed, so gathered searches set off in a cascade."""
    if delay > 0:
      await asyncio.sleep(delay)
    return await search

  async def _probe_batch_floors(
    self,
    batch: ChannelBatch,
    *,
    z_cavity_bottom: Sequence[float],
    z_top: Sequence[float],
    search_speed: float,
    approach_speed: Optional[float] = None,
    n_replicates: int = 1,
  ) -> Dict[int, List[Optional[float]]]:
    """Z-touch the floor of every container of one batch, by each channel's own seek, n times.

    From the top to `ztouch_search_limit_below_cavity_bottom` under the cavity bottom, on the tip
    bottom. The channels go to their starts together at `approach_speed`, then seek: with a second
    session in a cascade `ztouch_cascade_interval` apart, lowest channel first; one after the other
    without it. Each seek ends back at its start. None where a channel reached the limit.

    Args:
      batch: the channels and which container each has, by job index.
      z_cavity_bottom: per job, on the deck in mm.
      z_top: per job, on the deck in mm.
      search_speed: in mm/s.
      approach_speed: down to the starts, in mm/s. `default_z_speed` when None.
      n_replicates: how many rounds.

    Returns:
      The tip bottom heights touched, in mm on the deck, one list per job index; None where
      nothing was touched.

    Raises:
      ValueError: If `search_speed` is not above 0, or a channel cannot reach its search end.
      RuntimeError: If a channel has no Z axis in the firmware tree.
    """
    if search_speed <= 0:
      raise ValueError(f"search_speed must be above 0 mm/s, is {search_speed}")
    jobs = list(zip(batch.channels, batch.indices))
    ends = {job: self._get_floor_search_end(channel, z_cavity_bottom[job]) for channel, job in jobs}
    for channel, _ in jobs:
      if channel >= len(self.channels) or self.channels[channel].zaxis is None:
        raise RuntimeError(f"channel {channel} has no Z axis in the firmware tree")
    parallel = self._driver._second_io is not None

    async def seek(
      channel: int, start: float, end: float, offset: float, second: bool
    ) -> Optional[float]:
      answer = await self._unchecked_fw_z_axis_seek_obstacle(
        cast(Address, self.channels[channel].zaxis),
        start_position=start + offset,
        end_position=end + offset,
        final_position=start + offset,
        speed=search_speed,
        read_timeout=(start - end) / search_speed + 30,
        on_second_session=second,
      )
      met = float(answer.position) - offset
      if not answer.obstacle_detected or met - end <= self._ztouch_end_allowance:
        return None
      return round(met, 2)

    found: Dict[int, List[Optional[float]]] = {job: [] for _, job in jobs}
    for _ in range(n_replicates):
      await self.move_tool_bottom_to_z_positions(
        {channel: z_top[job] for channel, job in jobs}, speed=approach_speed
      )
      here = await self.request_locations()
      searches = []
      for i, (channel, job) in enumerate(jobs):
        # The drive frame is the tip bottom plus an offset, read where the channel now stands
        offset = await self.channels[channel]._request_z_drive_position() - here[channel].z
        start = round(here[channel].z, 2)
        searches.append((channel, start, ends[job], offset, parallel and i > 0))
      try:
        if parallel:
          rank = {channel: i for i, channel in enumerate(sorted(batch.channels))}
          results = await asyncio.gather(
            *(
              self._after(rank[search[0]] * self.ztouch_cascade_interval, seek(*search))
              for search in searches
            ),
            return_exceptions=True,
          )
        else:
          results = [await seek(*search) for search in searches]
      finally:
        await self._record_where_they_stopped()
      failed = [result for result in results if isinstance(result, BaseException)]
      if failed:
        raise failed[0]
      for (_, job), height in zip(jobs, results):
        found[job].append(cast(Optional[float], height))
    return found

  def _plan_batched(
    self,
    deck: Resource,
    containers: Sequence[Container],
    use_channels: Optional[List[int]],
    resource_offsets: Optional[List[Coordinate]],
    x_grouping_tolerance: Optional[float],
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Tuple[List[int], List[ChannelBatch]]:
    """Check the channels against the containers and plan the batches; nothing is sent.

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
      minimum_traverse_height_end: where the tips are to be left at the end, in mm, checked here
        against each channel's reach.

    Returns:
      The channel each container gets, per container; and the batches in the order to run them.

    Raises:
      ValueError: If the channels or offsets do not match the containers, a channel cannot reach
        the end, or no batch holds a container's channel.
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
    if minimum_traverse_height_end is not None:
      for channel in use_channels:
        self._check_reachable(channel, "z", minimum_traverse_height_end)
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
        channel_spacings=self.minimum_y_spacings,
        wrt_resource=deck,
        x_tolerance=tolerance,
        resource_offsets=offsets,
      ):
        # The planner counts jobs within the cycle; the rest counts them over every container.
        batches.append(replace(batch, indices=[first + job for job in batch.indices]))
    return channels, batches

  async def _check_tips_and_raise(
    self, use_channels: Sequence[int], minimum_traverse_height_start: Optional[float]
  ) -> None:
    """Sense a tip on every channel used, then raise every low channel; X and Y stay put.

    Args:
      use_channels: which channels, 0-indexed from the back.
      minimum_traverse_height_start: the height every low channel's tip bottom is raised to, in mm.
        Z safety when None.

    Raises:
      RuntimeError: If a channel used carries no tip.
    """
    presence = await self.sense_tip_presence()
    bare = [channel for channel in use_channels if not presence[channel]]
    if bare:
      raise RuntimeError(f"channels {bare} carry no tip")
    if minimum_traverse_height_start is None:
      await self.move_to_safe_z()
    else:
      here = await self.request_locations()
      raises = {
        ch: minimum_traverse_height_start
        for ch, location in enumerate(here)
        if location.z < minimum_traverse_height_start
      }
      if raises:
        await self.move_tool_bottom_to_z_positions(raises)

  async def _prepare_batched(
    self,
    deck: Resource,
    containers: Sequence[Container],
    use_channels: Optional[List[int]],
    resource_offsets: Optional[List[Coordinate]],
    x_grouping_tolerance: Optional[float],
    minimum_traverse_height_start: Optional[float],
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Tuple[List[int], List[ChannelBatch]]:
    """Plan the batches, sense the tips and raise the channels; X and Y stay put.

    Every other argument is `_plan_batched`'s.

    Args:
      minimum_traverse_height_start: the height every low channel's tip bottom is raised to, in mm.
        Z safety when None.

    Returns:
      The channel each container gets, per container; and the batches in the order to run them.

    Raises:
      ValueError: As `_plan_batched`.
      RuntimeError: If a channel used carries no tip.
    """
    channels, batches = self._plan_batched(
      deck,
      containers,
      use_channels,
      resource_offsets,
      x_grouping_tolerance,
      minimum_traverse_height_end,
    )
    await self._check_tips_and_raise(list(dict.fromkeys(channels)), minimum_traverse_height_start)
    return channels, batches

  async def _execute_batched(
    self,
    func: Callable[[ChannelBatch], Awaitable[_T]],
    batches: Sequence[ChannelBatch],
    minimum_traverse_height_during: Optional[float],
  ) -> List[_T]:
    """Take the channels to each batch in turn and run `func` there; Z safety on any failure.

    Args:
      func: what to do at a batch. It moves nothing in X or Y.
      batches: as planned, in ascending X.
      minimum_traverse_height_during: the height every low channel's tip bottom is raised to
        between batches, in mm. Z safety when None.

    Returns:
      What `func` answered at each batch, in order.
    """
    results: List[_T] = []
    try:
      for index, batch in enumerate(batches):
        raise_to = 0.0
        if index > 0:
          if minimum_traverse_height_during is None:
            await self.move_to_safe_z()
          else:
            raise_to = minimum_traverse_height_during
        await self.move_to_xy_positions(
          batch.x_position,
          batch.y_positions,
          make_space=True,
          minimum_traverse_height_start=raise_to,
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

  async def probe_liquid_heights(
    self,
    containers: Sequence[Container],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    lld_mode: Union[Pipettes.LLDMode, Sequence[Pipettes.LLDMode], None] = None,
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
    batch search by cLLD, from just above the top to the cavity bottom. Every channel used carries
    a tip; Z safety at the end unless told where to stay.

    Args:
      containers: any number; a whole plate is fine.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None,
        up to every channel.
      offsets: added to where each channel goes in its container, in mm. Planned when
        None, spreading channels that share a container.
      lld_mode: capacitive, one for all or one per container. Capacitive when None.
      search_speed: in mm/s.
      n_replicates: how many times each container is searched; the heights are averaged.
      minimum_traverse_height_start: the height every low channel's tip bottom is raised to before
        the first batch, in mm. Z safety when None.
      minimum_traverse_height_during: the same, between batches. Z safety when None.
      minimum_traverse_height_end: where the tips used are left, in mm. Z safety when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.

    Returns:
      How high the liquid stands above each container's cavity bottom, in mm, in the order given.
      The bottom is known, so a container in which no liquid was met stands at 0.0.

    Raises:
      ValueError: If an argument is out of range, the lists do not match, or a mode is not
        capacitive.
      RuntimeError: If a channel used carries no tip, or liquid was found in some rounds and not in
        others.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    deck = self._require_deck()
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
    unsupported = [mode for mode in modes if mode != self.LLDMode.CAPACITIVE]
    if unsupported:
      raise ValueError(f"a liquid search is capacitive, not {unsupported[0]}: pressure has no seek")

    channels, batches = await self._prepare_batched(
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
    lld_mode: Union[Pipettes.LLDMode, Sequence[Pipettes.LLDMode], None] = None,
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
      The volume in each container, in uL, in the order given; what its function makes of a
      height of 0.0 where no liquid was met.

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
    return [
      round(container.compute_volume_from_height(height), 2)
      for container, height in zip(containers, heights)
    ]

  async def probe_z_using_ztouch(
    self,
    channel_idx: int,
    *,
    search_start_position: Optional[float] = None,
    search_end_position: Optional[float] = None,
    search_speed: float = 10.0,
    push_force_pwm: Optional[int] = None,
    end_tolerance: float = 1.2,
    tip_len: Optional[float] = None,
    allow_without_tip: bool = False,
    post_detection_distance: float = 2.0,
    move_to_safe_z_position_after: bool = False,
    move_channels_to_safe_pos_after: Optional[bool] = None,
  ) -> Optional[float]:
    """Lower a channel where it stands until it meets resistance, with its Z axis's obstacle seek.

    Sent as `ZAxis.SeekObstacle`. What it does, as measured: it goes to the start at full speed,
    searches down at `search_speed`, and on contact keeps pressing until the Z drive's following
    error reaches its limit of 150 increments (1.6 mm), then stops and answers. Its answer sits
    about 0.15 mm above where the drive actually stopped. Only a firm surface is detected: a finger
    is pushed through, because it yields and no following error builds. Reaching the end of the
    search untouched is also answered as a detection, about 1 mm below the end, which
    `end_tolerance` turns back into None. Heights are of the tip bottom, or of the stop disc
    without a tip.

    Args:
      channel_idx: which channel, 0-indexed from the back.
      search_start_position: start height in mm. Defaults to where the channel stands.
      search_end_position: where the search ends, in mm. The bottom of the channel's Z range when
        None: a seek that detects nothing goes that far down.
      search_speed: seek speed in mm/s.
      push_force_pwm: the Z drive's PWM to hold for the seek, 40 to 125, put back afterwards. None
        leaves the drive as it is. Below 40 the drive cannot lift the channel again: 30 stalled it.
      end_tolerance: how close to `search_end_position` an answer counts as the end of an
        untouched search rather than a surface, in mm.
      tip_len: total length of the mounted tip in mm. Defaults to the length the firmware holds
        for it plus the fitting depth.
      allow_without_tip: whether to probe without a mounted tip. False requires one.
      post_detection_distance: how far above what it met the channel rests afterwards, in mm. The
        seek itself lands back at the start first, as the firmware returns it there.
      move_to_safe_z_position_after: whether to raise every channel to Z safety instead.
      move_channels_to_safe_pos_after: deprecated, use `move_to_safe_z_position_after`.

    Returns:
      Height where the channel met the obstacle in mm, rounded to 0.01 mm, or None.

    Raises:
      ValueError: If an argument is out of range.
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False, the channel
        reports no position, its Z range is unknown, or it has no Z axis.
    """
    move_to_safe_z_position_after = _get_move_to_safe_z_position_after(
      move_to_safe_z_position_after, move_channels_to_safe_pos_after
    )
    # Tip: required unless allow_without_tip; how far it reaches below the stop disc
    tips = await self.sense_tip_presence()
    has_tip = 0 <= channel_idx < len(tips) and tips[channel_idx]
    if not has_tip and not allow_without_tip:
      raise RuntimeError(
        f"no tip on channel {channel_idx}; pass allow_without_tip=True to probe without one"
      )
    held = await self.request_held_tip_length() if has_tip else 0.0
    if tip_len is None:
      extension = held
    elif not has_tip:
      raise ValueError(f"tip_len={tip_len} given, but channel {channel_idx} holds no tip")
    elif not 20 <= tip_len <= 120:
      raise ValueError(f"tip_len must be between 20 and 120 mm, is {tip_len}")
    else:
      extension = tip_len - TIP_FITTING_DEPTH

    # Arguments
    if not 0 <= channel_idx < self.num_channels:
      raise ValueError(
        f"channel_idx must be between 0 and {self.num_channels - 1}, is {channel_idx}"
      )
    if search_speed <= 0:
      raise ValueError(f"search_speed must be above 0 mm/s, is {search_speed}")
    if push_force_pwm is not None and not 40 <= push_force_pwm <= 125:
      raise ValueError(f"push_force_pwm must be between 40 and 125, is {push_force_pwm}")
    positions = await self.request_locations()
    if channel_idx >= len(positions):
      raise RuntimeError(f"channel {channel_idx} reported no position")
    here = positions[channel_idx]
    window = (
      self.configuration.channels[channel_idx].z_range
      if channel_idx < len(self.configuration.channels)
      else None
    )
    if window is None:
      raise RuntimeError(f"channel {channel_idx}'s Z range has not been read")
    # From where the channel stands, not from the traverse height: a caller that brought it down to
    # a surface meant it to seek from there, and lifting it first undoes that approach.
    # The device reports this window for whatever is attached, so it is already the tip bottom's.
    reach = window
    start = round(here.z, 2) if search_start_position is None else search_start_position
    floor = reach[0] if search_end_position is None else search_end_position
    for name, value in (
      ("search_start_position", start),
      ("search_end_position", floor),
    ):
      if not reach[0] <= value <= reach[1]:
        raise ValueError(
          f"{name}={value} outside channel {channel_idx} range [{reach[0]:.1f}, {reach[1]:.1f}]"
        )
    if floor >= start:
      raise ValueError(f"search_end_position={floor} must be below search_start_position={start}")
    channel = self.channels[channel_idx] if channel_idx < len(self.channels) else None
    if channel is None or channel.zaxis is None or channel.zdrive is None:
      raise RuntimeError(f"channel {channel_idx} has no Z axis in the firmware tree")

    # Z drive frame offset of the stop disc: the reported Z is the held tip's bottom
    offset = await channel._request_z_drive_position() - (here.z + held)

    # Seek until the tip bottom meets an obstacle or reaches the floor
    try:
      async with channel._temporary_z_drive_pwm(push_force_pwm):
        result = await self._unchecked_fw_z_axis_seek_obstacle(
          channel.zaxis,
          start_position=start + extension + offset,
          end_position=floor + extension + offset,
          final_position=start + extension + offset,
          speed=search_speed,
          read_timeout=(abs(here.z - start) + start - floor) / search_speed + 30,
        )
    finally:
      await self._record_where_they_stopped()
    surface: Optional[float] = None
    if result.obstacle_detected:
      met = float(result.position) - offset - extension
      if abs(met - floor) <= end_tolerance:
        logger.info(
          "channel %d reached the end of its search at %.3f mm without meeting anything; the "
          "firmware answers that as a detection at %.3f mm",
          channel_idx,
          floor,
          met,
        )
      else:
        surface = round(met, 2)
    if move_to_safe_z_position_after:
      await self.move_to_safe_z()
    elif surface is not None and post_detection_distance:
      await self.move_tool_bottom_to_z_position(channel_idx, surface + post_detection_distance)
    return surface

  # -- shutdown / serialization --------------------------------------------------------------------

  def serialize(self) -> dict:
    return {
      "type": self.__class__.__name__,
      "default_minimum_traverse_height": self.default_minimum_traverse_height,
      "use_v1_aspirate_dispense": self.configuration.use_v1_aspirate_dispense,
    }

  # ----------------------------------------
  # Tip handling
  # ----------------------------------------

  def shaft(self, channel: int) -> Optional[TipMountingShaft]:
    """The mounting shaft modelling a channel, or None while nothing models it."""
    if channel >= len(self.resources):
      return None
    return next(
      (child for child in self.resources[channel].children if isinstance(child, TipMountingShaft)),
      None,
    )

  def get_mounted_tip(self, channel: int) -> Optional[Tip]:
    """The tip the model has on a channel's shaft, or None if it carries none."""
    shaft = self.shaft(channel)
    if shaft is None:
      return self._unmodelled_tips.get(channel)
    tip = shaft.tip
    return tip if isinstance(tip, Tip) else None

  def _mount_tip(self, channel: int, tip: Tip) -> None:
    """Put a collected tip on a channel in the model."""
    shaft = self.shaft(channel)
    if shaft is not None:
      shaft.mount_tip(tip)
      return
    if tip.parent is not None:
      tip.parent.unassign_child_resource(tip)
    self._unmodelled_tips[channel] = tip

  def _release_tip(self, channel: int) -> Optional[Tip]:
    """Take a channel's tip off it in the model, leaving it assigned to nothing."""
    shaft = self.shaft(channel)
    if shaft is None:
      return self._unmodelled_tips.pop(channel, None)
    return cast(Tip, shaft.release_tip()) if shaft.has_tip() else None

  def get_mounted_tips(self) -> List[Optional[Tip]]:
    """The tip on each channel's shaft, back to front, ``None`` where there is none."""
    return [self.get_mounted_tip(i) for i in range(self.num_channels)]

  def _require_mounted_tips(self, use_channels: List[int]) -> List[Tip]:
    """The tip on each channel named.

    Raises:
      NoTipError: If any of them carries none, naming all of those.
    """
    mounted = {ch: self.get_mounted_tip(ch) for ch in use_channels}
    empty = [ch for ch, tip in mounted.items() if tip is None]
    if empty:
      raise NoTipError(f"no tip is mounted on {channels_named(empty)}; call pick_up_tips first.")
    return [tip for tip in mounted.values() if tip is not None]

  def _warn_ztouch_on_soft_tips(self, channels: Iterable[int]) -> None:
    """Warn where a channel carries a 50 uL tip: it bends under the force a Z-touch presses with."""
    soft = sorted(
      channel
      for channel in channels
      if isinstance(tip := self.get_mounted_tip(channel), HamiltonTip) and tip.nominal_volume == 50
    )
    if soft:
      logger.warning(
        "channels %s carry 50 uL tips, which bend under a Z-touch: the height touched may be off "
        "and the tip may stay bent",
        soft,
      )

  def _get_pick_up_errors_by_channel(self, error: ChannelizedError) -> Dict[int, Exception]:
    """Key a pick-up's errors by the channel whose node answered, not by place in the answer.

    Args:
      error: the ChannelizedError the pick-up raised.
    """
    nodes = {c.zdrive.node: i for i, c in enumerate(self.channels) if c.zdrive is not None}
    entries = error.kwargs.get("hoi_entries") or []
    raised = list((error.kwargs.get("hoi_exceptions") or {}).values())
    by_channel: Dict[int, Exception] = {}
    rekeyed: set[int] = set()
    for entry, exc in zip(entries, raised):
      channel = nodes.get(entry.node_id)
      if channel is None:
        continue
      rekeyed.add(id(exc))
      if entry.result == 0x0F08:  # "A tip is not held": the channel met no tip
        by_channel.setdefault(channel, NoTipError(f"channel {channel}: {exc}"))
      else:
        by_channel.setdefault(channel, exc)
    # An error from no channel's node stays where the answer put it.
    for channel, exc in error.errors.items():
      if id(exc) not in rekeyed:
        by_channel.setdefault(channel, exc)
    return by_channel

  async def _pick_up_tips_in_one_move(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    minimum_traverse_height_start: Optional[float] = None,
    z_seek_offset: Optional[float] = None,
    seek_speed: float = 15.0,
    dispenser_volume: float = 0.0,
    dispenser_speed: float = 250.0,
    enable_tadm: bool = False,
    minimum_traverse_height_end: Optional[float] = None,
  ):
    """Pick up tips from spots the channels can all reach at once.

    One firmware command, so the spots must share one x and stand far enough apart in y, in channel
    order. `pick_up_tips` plans any set of spots into groups like this and calls it for each.

    In order: channels standing below the starting height are raised to it, the channels travel over
    the spots at that height, descend to the seek height, press down onto the tips until they are
    seated, and rise to the ending height. Channels not picking up move aside as far as the spacing
    needs, since a channel can only reach a spot past its neighbour if the neighbour gives way.

    Args:
      tip_spots: the spot each channel takes a tip from.
      use_channels: which channels take them, 0-indexed from the back. Defaults to the first ones.
      offsets: how far each spot's centre is missed by, in mm.
      minimum_traverse_height_start: the height to travel over the spots at, in mm. The ending
        height when None.
      z_seek_offset: how far above the tip to stop descending before pressing on, in mm. A height
        the tip type decides when None.
      seek_speed: how fast to press onto the tip, in mm/s.
      dispenser_volume: air to hold in the dispenser while picking up, in ul.
      dispenser_speed: how fast to move that air, in ul/s.
      enable_tadm: whether to record the pressure through the pick-up.
      minimum_traverse_height_start: the height to travel over the destinations at, in mm.
        `minimum_traverse_height_end` when None.
      minimum_traverse_height_end: the height to leave the channels at, in mm.
        `default_minimum_traverse_height` when None.

    Raises:
      ValueError: If the counts do not match, a channel does not exist, or the spots hold more than
        one type of tip.
      HasTipError: If a channel already carries a tip, in the model or on the sensors.
      NoTipError: If a spot holds none.
    """
    # Arguments
    tip_spots = list(tip_spots)
    use_channels = use_channels if use_channels is not None else list(range(len(tip_spots)))
    if len(tip_spots) != len(use_channels):
      raise ValueError(
        f"len(tip_spots) must equal len(use_channels): {len(tip_spots)} != {len(use_channels)}"
      )
    if use_channels and max(use_channels) >= self.num_channels:
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    offsets_list = list(offsets) if offsets is not None else [Coordinate.zero()] * len(tip_spots)
    if len(offsets_list) != len(tip_spots):
      raise ValueError("len(offsets) must equal len(tip_spots)")

    # What the model holds: every channel that carries one is named, not just the first
    carrying = {ch: tip for ch in use_channels if (tip := self.get_mounted_tip(ch)) is not None}
    if carrying:
      raise HasTipError(
        "already carrying a tip: "
        + ", ".join(f"channel {ch} carries {tip.name}" for ch, tip in carrying.items())
      )
    # And asked of the device itself: the model says what was recorded, the sleeve sensors say what
    # is on the channel, and a tip left on from another session is only in the second.
    held = await self.sense_tip_presence()
    sensed = [ch for ch in use_channels if ch < len(held) and held[ch]]
    if sensed:
      raise HasTipError(
        f"{channels_named(sensed)} senses a tip on it, though the model holds none"
        if len(sensed) == 1
        else f"{channels_named(sensed)} sense a tip on them, though the model holds none"
      )

    if not tip_spots:
      return
    tips = [spot.tip_for_pickup() for spot in tip_spots]
    resolved_end = self._resolve_traverse_height(minimum_traverse_height_end)

    # Where each channel descends: the spot's top as the deck holds it, plus the offset
    indexed = {
      ch: (spot, tip, off)
      for ch, spot, tip, off in zip(use_channels, tip_spots, tips, offsets_list)
    }
    tip_positions: List[PrepCmd.TipPositionParameters] = []
    for ch in range(self.num_channels):
      if ch not in indexed:
        continue
      spot, tip, off = indexed[ch]
      loc = spot.get_location_wrt(self._require_deck(), "c", "c", "t") + off
      tip_positions.append(
        PrepCmd.TipPositionParameters.for_op(
          self.channel_enum(ch), loc, tip, z_seek_offset=z_seek_offset
        )
      )

    # One tip type for the command: the firmware takes a single definition, not one each
    tip0 = tips[0]
    if any(
      t.maximal_volume != tip0.maximal_volume
      or t.has_filter != tip0.has_filter
      or (t.get_size_z() - t.fitting_depth) != (tip0.get_size_z() - tip0.fitting_depth)
      for t in tips
    ):
      raise ValueError("All tip spots must use the same tip type")
    tip_definition = PrepCmd.TipPickupParameters(
      default_values=False,
      volume=tip0.maximal_volume,
      length=tip0.get_size_z() - tip0.fitting_depth,
      tip_type=PrepCmd.TipTypes.StandardVolume,
      has_filter=tip0.has_filter,
      is_needle=tip0.maximal_volume == 0,  # a needle is closed: it holds no liquid
      is_tool=False,
    )

    # Over the spots first, so the pick-up itself is straight down
    traverse_h = (
      resolved_end if minimum_traverse_height_start is None else minimum_traverse_height_start
    )
    locs = [
      indexed[ch][0].get_location_wrt(self._require_deck(), "c", "c", "t") + indexed[ch][2]
      for ch in use_channels
    ]
    await self.move_to_xy_positions(
      locs[0].x,
      {ch: loc.y for ch, loc in zip(use_channels, locs)},
      make_space=True,
      minimum_traverse_height_start=traverse_h,
    )

    picked_up = {ch: False for ch in use_channels}
    try:
      await self._driver.send_command(
        PrepCmd.PrepPickUpTips(
          tip_positions=tip_positions,
          final_z=resolved_end,
          seek_speed=seek_speed,
          tip_definition=tip_definition,
          enable_tadm=enable_tadm,
          dispenser_volume=dispenser_volume,
          dispenser_speed=dispenser_speed,
        )
      )
      picked_up = all_channels_succeeded(use_channels)
    except ChannelizedError as e:
      # It can fail on some channels and not others; the node of each entry says which
      e.errors = self._get_pick_up_errors_by_channel(e)
      picked_up = successes_from_failed_channels(use_channels, e.errors)
      raise
    finally:
      # A tip is a resource: once the device has it, it leaves its spot for the channel's shaft
      for ch, spot, tip in zip(use_channels, tip_spots, tips):
        if picked_up[ch]:
          self._mount_tip(ch, tip)
          # One spot per tip: what another channel remembers of this tip is out of date.
          self._tip_pick_up_spots = {
            k: v for k, v in self._tip_pick_up_spots.items() if v[0] is not tip
          }
          self._tip_pick_up_spots[ch] = (tip, spot)
      # What a channel carries moves its Z window, and the device answers the new one.
      with suppress(Exception):  # in a finally: never mask what went wrong above
        await self._record_channel_bounds()
      # Read once the tips are on the model: Z is reported at their bottom.
      await self._record_where_they_stopped()

  async def pick_up_tips(
    self,
    tip_spots: Sequence[TipSpot],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    minimum_traverse_height_start: Optional[float] = None,
    z_seek_offset: Optional[float] = None,
    seek_speed: float = 15.0,
    dispenser_volume: float = 0.0,
    dispenser_speed: float = 250.0,
    enable_tadm: bool = False,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_tolerance: float = 0.1,
  ):
    """Pick up tips from tip spots, wherever on the deck they are.

    The channels ride one gantry, so only spots at one x, far enough apart in y and in channel
    order, can be taken in one move. Any other set is planned into the fewest such groups, and each
    group is taken by `_pick_up_tips_in_one_move`, in ascending x.

    Args:
      tip_spots: the spot each channel takes a tip from.
      use_channels: which channels take them, 0-indexed from the back. Defaults to the first ones.
      offsets: how far each spot's centre is missed by, in mm.
      minimum_traverse_height_start: the height to travel over the spots at, in mm. The ending
        height when None.
      z_seek_offset: how far above the tip to stop descending before pressing on, in mm. A height
        the tip type decides when None.
      seek_speed: how fast to press onto the tip, in mm/s.
      dispenser_volume: air to hold in the dispenser while picking up, in ul.
      dispenser_speed: how fast to move that air, in ul/s.
      enable_tadm: whether to record the pressure through the pick-up.
      minimum_traverse_height_during: the height to travel at between one group of spots and the
        next, in mm. The starting height when None. Only a set that takes more than one group
        reaches it.
      minimum_traverse_height_end: the height to leave the channels at, in mm.
        `default_minimum_traverse_height` when None.
      x_tolerance: how far apart in x two spots may be and still be taken together, in mm.

    Raises:
      ValueError: If the counts do not match, or a channel does not exist.
      HasTipError: If a channel already carries a tip, in the model or on the sensors.
      NoTipError: If a spot holds none.
    """
    # Arguments
    tip_spots = list(tip_spots)
    if not tip_spots:
      return
    use_channels = use_channels if use_channels is not None else list(range(len(tip_spots)))
    if len(tip_spots) != len(use_channels):
      raise ValueError(
        f"len(tip_spots) must equal len(use_channels): {len(tip_spots)} != {len(use_channels)}"
      )
    if max(use_channels) >= self.num_channels or min(use_channels) < 0:
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    offsets_list = list(offsets) if offsets is not None else [Coordinate.zero()] * len(tip_spots)
    if len(offsets_list) != len(tip_spots):
      raise ValueError("len(offsets) must equal len(tip_spots)")
    check_tip_racks_available(tip_spots, "pick up tips from")

    # The fewest groups of spots the channels can reach without moving the gantry between them
    batches = plan_batches(
      use_channels=list(use_channels),
      # Spots, not containers: the planner asks them where they are and whether anything is in the
      # way, which a spot answers as a well does.
      containers=cast(List[Container], list(tip_spots)),
      channel_spacings=self.minimum_y_spacings,
      wrt_resource=self._require_deck(),
      x_tolerance=x_tolerance,
      resource_offsets=offsets_list,
    )
    # The first group is approached from wherever the channels stand, at the starting height; every
    # group after it is reached from the group before, at the height in between.
    between = (
      minimum_traverse_height_start
      if minimum_traverse_height_during is None
      else (minimum_traverse_height_during)
    )
    for reached, batch in enumerate(batches):
      await self._pick_up_tips_in_one_move(
        [tip_spots[i] for i in batch.indices],
        list(batch.channels),
        [offsets_list[i] for i in batch.indices],
        minimum_traverse_height_start if reached == 0 else between,
        z_seek_offset,
        seek_speed,
        dispenser_volume,
        dispenser_speed,
        enable_tadm,
        minimum_traverse_height_end,
      )

  async def _drop_tips_in_one_move(
    self,
    destinations: Sequence[Union[TipSpot, Trash]],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    z_seek_offset: Optional[float] = None,
    seek_speed: float = 15.0,
    drop_type: PrepCmd.TipDropType = PrepCmd.TipDropType.FixedHeight,
    tip_roll_off_distance: float = 0.0,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ):
    """Drop tips into spots the channels can all reach at once, or into the waste.

    One firmware command, so the spots must share one x and stand far enough apart in y, in channel
    order. `drop_tips` plans any set of spots into groups like this and calls it for each. The waste
    needs no planning: each channel has its own, at one x.

    In order: the channels descend to the seek height with the tips on them, let go, and rise to the
    ending height. A tip goes back onto a spot, or is rolled off over the waste, and one command
    does one or the other rather than both.

    Args:
      destinations: the spot each channel drops its tip into, or the waste.
      use_channels: which channels drop them, 0-indexed from the back. Defaults to the first ones.
      offsets: how far each destination's centre is missed by, in mm.
      z_seek_offset: how far above the destination the tip bottom stops, in mm. A height the drop
        decides when None.
      seek_speed: how fast to descend onto the destination, in mm/s.
      drop_type: how the tip is let go. Stalled off over the waste, whatever this says elsewhere.
      tip_roll_off_distance: how far the tip is rolled off as it is released, in mm. 3 mm over the
        waste when it is 0.
      minimum_traverse_height_end: the height to leave the channels at, in mm.
        `default_minimum_traverse_height` when None.

    Raises:
      ValueError: If the counts do not match, a channel does not exist, waste and spots are mixed,
        two tips go into one spot, or a tip still holds liquid.
      NoTipError: If a channel carries no tip, in the model or on the sensors.
      HasTipError: If a destination spot already holds one.
    """
    # Arguments
    destinations = list(destinations)
    if not destinations:
      return
    use_channels = use_channels if use_channels is not None else list(range(len(destinations)))
    if len(destinations) != len(use_channels):
      raise ValueError(
        f"len(destinations) must equal len(use_channels): "
        f"{len(destinations)} != {len(use_channels)}"
      )
    if use_channels and max(use_channels) >= self.num_channels:
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    tips = self._require_mounted_tips(use_channels)
    # And asked of the device itself: the model says what was recorded, the sleeve sensors say what
    # is on the channel, and a tip lost on the way is only in the second.
    held = await self.sense_tip_presence()
    empty = [ch for ch in use_channels if ch < len(held) and not held[ch]]
    if empty:
      raise NoTipError(
        f"{channels_named(empty)} senses no tip on it, though the model holds one"
        if len(empty) == 1
        else f"{channels_named(empty)} sense no tip on them, though the model holds one"
      )
    offsets_list = list(offsets) if offsets is not None else [Coordinate.zero()] * len(destinations)
    if len(offsets_list) != len(destinations):
      raise ValueError("len(offsets) must equal len(destinations)")

    # Waste and spots are dropped differently, so one command does one or the other
    all_trash = all(isinstance(d, Trash) for d in destinations)
    all_tip_spots = all(isinstance(d, TipSpot) for d in destinations)
    if not (all_trash or all_tip_spots):
      raise ValueError("Cannot mix waste (Trash) and tip spots in a single drop_tips call.")

    resolved_end = self._resolve_traverse_height(minimum_traverse_height_end)
    roll_off = 3.0 if (all_trash and tip_roll_off_distance == 0.0) else tip_roll_off_distance
    resolved_drop_type = PrepCmd.TipDropType.Stall if all_trash else drop_type

    # Where each channel lets go: its own waste position, or the spot as the deck holds it
    indexed = {
      ch: (dest, tip, off)
      for ch, dest, tip, off in zip(use_channels, destinations, tips, offsets_list)
    }
    locations: Dict[int, Coordinate] = {}
    for ch in range(self.num_channels):
      if ch not in indexed:
        continue
      dest, tip, off = indexed[ch]
      if all_trash:
        deck = self.deck
        if deck is None:
          raise ValueError(
            "Cannot drop tips to waste: the driver has no deck (assign one before drop_tips)."
          )
        if not isinstance(deck, PrepDeck):
          raise ValueError("Cannot drop tips to waste: the driver requires a PrepDeck.")
        waste_name = _CHANNEL_TO_WASTE_NAME.get(ch, "waste_mph")
        waste = deck.waste_positions.get(waste_name)
        if waste is None:
          raise ValueError(
            f"Cannot drop tips to waste: deck has no waste position '{waste_name}'. "
            "Use a deck with waste_rear, waste_front (and waste_mph if using MPH)."
          )
        loc = waste.get_location_wrt(deck, "c", "c", "t")
        # The device's waste position is where the tip's end goes, down its chute, while a drop is
        # sent the height the collar rests at - the tip's length above that end.
        loc = Coordinate(loc.x, loc.y, loc.z + tip.get_size_z() - tip.collar_height)
      else:
        loc = dest.get_location_wrt(self._require_deck(), "c", "c", "t") + off
      locations[ch] = loc

    # Over the destinations first, so the drop itself is straight down. Left to itself the gantry
    # drives X, Y and Z at once, which arcs whatever is on the channels through the deck.
    traverse_h = (
      resolved_end if minimum_traverse_height_start is None else minimum_traverse_height_start
    )
    await self.move_to_xy_positions(
      locations[use_channels[0]].x,
      {ch: locations[ch].y for ch in use_channels},
      make_space=True,
      minimum_traverse_height_start=traverse_h,
    )

    tip_positions = [
      PrepCmd.TipDropParameters.for_op(
        self.channel_enum(ch),
        locations[ch],
        indexed[ch][1],
        z_seek_offset=z_seek_offset,
        drop_type=resolved_drop_type,
      )
      for ch in range(self.num_channels)
      if ch in indexed
    ]

    # A tip holding liquid is dropped with a warning; two into one spot, or a taken spot, never
    for ch, tip in zip(use_channels, tips):
      if not tip.tracker.is_disabled and tip.tracker.get_used_volume() > 1e-6:
        logger.warning(
          "dropping the tip on channel %d with %s uL in it", ch, tip.tracker.get_used_volume()
        )
    spots = [dest for dest in destinations if isinstance(dest, TipSpot)]
    if len({id(spot) for spot in spots}) != len(spots):
      raise ValueError("each tip must go into a spot of its own")
    for spot in spots:
      if spot.tracks_tips and spot.tip is not None:
        raise HasTipError(f"{spot.name} already holds a tip")

    dropped = {ch: False for ch in use_channels}
    try:
      await self._driver.send_command(
        PrepCmd.PrepDropTips(
          tip_positions=tip_positions,
          final_z=resolved_end,
          seek_speed=seek_speed,
          tip_roll_off_distance=roll_off,
        )
      )
      dropped = all_channels_succeeded(use_channels)
    except ChannelizedError as e:
      # It can fail on some channels and not others, and the device says which.
      dropped = successes_from_failed_channels(use_channels, e.errors)
      raise
    finally:
      # Once the device has let go, a tip goes into its spot, or to nothing in the waste
      for ch, dest in zip(use_channels, destinations):
        if not dropped[ch]:
          continue
        released = self._release_tip(ch)
        if released is not None and isinstance(dest, TipSpot) and dest.tracks_tips:
          dest.assign_tip(released)
      # What a channel carries moves its Z window, and the device answers the new one.
      with suppress(Exception):  # in a finally: never mask what went wrong above
        await self._record_channel_bounds()
      # Read once the tips are off the model: Z is reported at the shafts' ends again.
      await self._record_where_they_stopped()

  async def drop_tips(
    self,
    destinations: Sequence[Union[TipSpot, Trash]],
    use_channels: Optional[List[int]] = None,
    offsets: Optional[Sequence[Coordinate]] = None,
    z_seek_offset: Optional[float] = None,
    seek_speed: float = 15.0,
    drop_type: PrepCmd.TipDropType = PrepCmd.TipDropType.FixedHeight,
    tip_roll_off_distance: float = 0.0,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
    x_tolerance: float = 0.1,
  ):
    """Drop tips into tip spots, wherever on the deck they are, or into the waste.

    The channels ride one gantry, so only spots at one x, far enough apart in y and in channel
    order, can be dropped into in one move. Any other set is planned into the fewest such groups,
    and each group is dropped by `_drop_tips_in_one_move`, in ascending x. Waste goes in one move:
    each channel has a waste position of its own.

    Args:
      destinations: the spot each channel drops its tip into, or the waste.
      use_channels: which channels drop them, 0-indexed from the back. Defaults to the first ones.
      offsets: how far each destination's centre is missed by, in mm.
      z_seek_offset: how far above the destination the tip bottom stops, in mm. A height the drop
        decides when None.
      seek_speed: how fast to descend onto the destination, in mm/s.
      drop_type: how the tip is let go. Stalled off over the waste, whatever this says elsewhere.
      tip_roll_off_distance: how far the tip is rolled off as it is released, in mm. 3 mm over the
        waste when it is 0.
      minimum_traverse_height_start: the height to travel to the first group at, in mm.
        `minimum_traverse_height_end` when None.
      minimum_traverse_height_during: the height to travel between groups at, in mm.
        `minimum_traverse_height_start` when None.
      minimum_traverse_height_end: the height to leave the channels at, in mm.
        `default_minimum_traverse_height` when None.
      x_tolerance: how far apart in x two spots may be and still be dropped into together, in mm.

    Raises:
      ValueError: If the counts do not match, a channel does not exist, waste and spots are mixed,
        two tips go into one spot, or a tip still holds liquid.
      NoTipError: If a channel carries no tip, in the model or on the sensors.
      HasTipError: If a destination spot already holds one.
    """
    # Arguments
    destinations = list(destinations)
    if not destinations:
      return
    use_channels = use_channels if use_channels is not None else list(range(len(destinations)))
    if len(destinations) != len(use_channels):
      raise ValueError(
        f"len(destinations) must equal len(use_channels): "
        f"{len(destinations)} != {len(use_channels)}"
      )
    if max(use_channels) >= self.num_channels or min(use_channels) < 0:
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    offsets_list = list(offsets) if offsets is not None else [Coordinate.zero()] * len(destinations)
    if len(offsets_list) != len(destinations):
      raise ValueError("len(offsets) must equal len(destinations)")
    check_tip_racks_available(
      [destination for destination in destinations if isinstance(destination, TipSpot)],
      "drop tips into",
    )

    if all(isinstance(destination, Trash) for destination in destinations):
      await self._drop_tips_in_one_move(
        destinations,
        use_channels,
        offsets_list,
        z_seek_offset,
        seek_speed,
        drop_type,
        tip_roll_off_distance,
        minimum_traverse_height_start,
        minimum_traverse_height_end,
      )
      return

    # The fewest groups of spots the channels can reach without moving the gantry between them
    batches = plan_batches(
      use_channels=list(use_channels),
      containers=cast(List[Container], list(destinations)),
      channel_spacings=self.minimum_y_spacings,
      wrt_resource=self._require_deck(),
      x_tolerance=x_tolerance,
      resource_offsets=offsets_list,
    )
    between = (
      minimum_traverse_height_start
      if minimum_traverse_height_during is None
      else minimum_traverse_height_during
    )
    for reached, batch in enumerate(batches):
      await self._drop_tips_in_one_move(
        [destinations[i] for i in batch.indices],
        list(batch.channels),
        [offsets_list[i] for i in batch.indices],
        z_seek_offset,
        seek_speed,
        drop_type,
        tip_roll_off_distance,
        minimum_traverse_height_start if reached == 0 else between,
        minimum_traverse_height_end,
      )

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
    deck = self._require_deck()
    channels = range(self.num_channels) if use_channels is None else use_channels
    spots: List[TipSpot] = []
    carrying: List[int] = []
    for ch in sorted(channels):
      tip = self.get_mounted_tip(ch)
      if tip is None:
        continue
      spot = next((s for picked, s in self._tip_pick_up_spots.values() if picked is tip), None)
      if spot is None or not spot.is_in_subtree_of(deck):
        raise RuntimeError(
          f"channel {ch}'s tip {tip.name} was not picked up by these channels from a spot on the "
          "deck, so where to return it is not known"
        )
      spots.append(spot)
      carrying.append(ch)
    if not spots:
      raise RuntimeError("No tips have been picked up.")
    await self.drop_tips(spots, use_channels=carrying, **kwargs)

  async def discard_tips(self, use_channels: Optional[List[int]] = None, **kwargs) -> None:
    """Discard each channel's tip into the deck's waste, each at its own waste position.

    Args:
      use_channels: which channels. Every channel the model has a tip on, when None.
      kwargs: passed on to `drop_tips`.

    Raises:
      RuntimeError: If this deck was built without a waste block.
    """
    deck = self._require_deck()
    if use_channels is None:
      use_channels = [ch for ch in range(self.num_channels) if self.get_mounted_tip(ch) is not None]
    if not use_channels:
      return
    if not isinstance(deck, PrepDeck):
      raise RuntimeError("tips are discarded into a PrepDeck's waste block")
    waste_name = deck.get_component_name("waste_block")
    if not deck.has_resource(waste_name):
      raise RuntimeError("tips are discarded into the deck's waste block; this deck has none")
    waste = deck.get_resource(waste_name)
    if not isinstance(waste, Trash):
      raise RuntimeError("tips are discarded into the deck's waste block; this deck has none")
    await self.drop_tips([waste] * len(use_channels), use_channels=use_channels, **kwargs)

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

  async def _require_emptied(self, use_channels: Sequence[int]) -> None:
    """Refuse to end a probe with a channel still sensing a tip: one the device said met none."""
    sensed = await self.sense_tip_presence()
    holding = [ch for ch in use_channels if sensed[ch]]
    if holding:
      raise HasTipError(f"{channels_named(holding)} still senses a tip after probing")

  async def probe_tip_presence_via_pickup(
    self,
    tip_spots: List[TipSpot],
    use_channels: Optional[List[int]] = None,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Dict[str, bool]:
    """Find which spots hold a tip by picking each up and putting it back, as legacy's.

    After a pick-up that fails, a channel that answers `0x0F08` or `0x0F0A` found no tip; any
    other error is raised, and so is a channel still sensing a tip at the end. The tips taken go
    back into their own spots; the trackers are left as the pick-up and the drop leave them.

    Args:
      tip_spots: the spots to probe.
      use_channels: the channel for each spot, 0-indexed from the back. The first ones when None.
      minimum_traverse_height_start: the height each pick-up and each drop travels to its spots
        at, in mm. As `pick_up_tips` and `drop_tips` take it when None.
      minimum_traverse_height_during: the height between groups of spots within one pick-up or
        drop, in mm. As they take it when None.
      minimum_traverse_height_end: the height each pick-up and each drop leaves the channels at,
        in mm. `default_minimum_traverse_height` when None.

    Returns:
      Each spot's name, and whether it held a tip.

    Raises:
      ValueError: If the counts differ, or a channel is given twice.
      HasTipError: If a channel still senses a tip at the end.
    """
    tip_spots = list(tip_spots)
    use_channels = list(range(len(tip_spots))) if use_channels is None else list(use_channels)
    found = await _probe_tip_presence_via_pickup(
      tip_spots,
      use_channels,
      pick_up_tips=functools.partial(
        self.pick_up_tips,
        minimum_traverse_height_start=minimum_traverse_height_start,
        minimum_traverse_height_during=minimum_traverse_height_during,
        minimum_traverse_height_end=minimum_traverse_height_end,
      ),
      drop_tips=functools.partial(
        self.drop_tips,
        minimum_traverse_height_start=minimum_traverse_height_start,
        minimum_traverse_height_during=minimum_traverse_height_during,
        minimum_traverse_height_end=minimum_traverse_height_end,
      ),
      missed_channels=_channels_that_met_no_tip,
    )
    await self._require_emptied(use_channels)
    return found

  async def probe_tip_inventory(
    self,
    tip_spots: List[TipSpot],
    use_channels: Optional[List[int]] = None,
    *,
    minimum_traverse_height_start: Optional[float] = None,
    minimum_traverse_height_during: Optional[float] = None,
    minimum_traverse_height_end: Optional[float] = None,
  ) -> Dict[str, bool]:
    """Probe any number of spots in any order, dealt a column at a time as `plan_tip_inventory`.

    As `probe_tip_presence_via_pickup`.

    Args:
      tip_spots: the spots to probe, in any order; the result keeps it.
      use_channels: the channels to probe with, 0-indexed from the back. Every channel when None.
      minimum_traverse_height_start: as `probe_tip_presence_via_pickup`.
      minimum_traverse_height_during: as `probe_tip_presence_via_pickup`.
      minimum_traverse_height_end: as `probe_tip_presence_via_pickup`.

    Returns:
      Each spot's name, and whether it held a tip.

    Raises:
      ValueError: If a channel is given twice.
      HasTipError: If a channel still senses a tip at the end.
    """
    tip_spots = list(tip_spots)
    use_channels = list(range(self.num_channels)) if use_channels is None else list(use_channels)
    found = await _probe_tip_inventory(
      tip_spots,
      use_channels,
      pick_up_tips=functools.partial(
        self.pick_up_tips,
        minimum_traverse_height_start=minimum_traverse_height_start,
        minimum_traverse_height_during=minimum_traverse_height_during,
        minimum_traverse_height_end=minimum_traverse_height_end,
      ),
      drop_tips=functools.partial(
        self.drop_tips,
        minimum_traverse_height_start=minimum_traverse_height_start,
        minimum_traverse_height_during=minimum_traverse_height_during,
        minimum_traverse_height_end=minimum_traverse_height_end,
      ),
      missed_channels=_channels_that_met_no_tip,
    )
    await self._require_emptied(use_channels)
    return found

  async def _move_relative_and_check(
    self, command: PrepCmd.PrepCommand, expected: Dict[int, Coordinate], tolerance: float = 1.0
  ) -> List[Coordinate]:
    """Send one relative axis move, then read where the channels are and stop unless they arrived.

    The relative moves bypass the coordinator, so nothing but this check tells a wrong sign, a
    refused distance or a stalled drive from a move that happened.

    Args:
      command: the relative move to send.
      expected: where each channel named should report itself after it.
      tolerance: how far off still counts as arrived, in mm.

    Raises:
      RuntimeError: If a channel is not where the move should have left it.
    """
    await self._driver.send_command(command)
    at = await self.request_locations()
    for ch, want in expected.items():
      got = at[ch]
      off = max(abs(got.x - want.x), abs(got.y - want.y), abs(got.z - want.z))
      if off > tolerance:
        raise RuntimeError(
          f"after {type(command).__name__} channel {ch} reports {got}, expected {want} "
          f"({off:.1f} mm off): stopping before anything else moves"
        )
    return at

  async def release_tips(self, channels: Optional[List[int]] = None) -> None:
    """Let go of whatever each channel holds, where it stands, with the squeeze drive alone.

    `PipettorService.ReleaseTips` opens the squeeze and nothing else: no Z move, no drop position,
    and no definition consulted. It is what clears a channel the Pipettor has lost track of, since
    after a power cycle it forgets what it holds and refuses to drop it. Runs before initializing.
    The tip falls where the channel is, so bring it over the waste first.

    Args:
      channels: which channels, 0-indexed from the back. Every channel sensing something, when None.
    """
    if channels is None:
      channels = [ch for ch, on in enumerate(await self.sense_tip_presence()) if on]
    if not channels:
      return
    service = await self._driver.resolve_path(f"{PIPETTOR_OBJECT_PATH}.PipettorService")
    method = await self._driver.request_method_by_name(service, "ReleaseTips")
    try:
      for ch in sorted(set(channels)):
        await self._driver.send_command(
          PrepCmd.PrepReleaseTips(
            dest=service,
            command_id=method.method_id,
            interface_id=method.interface_id,
            channel=self.channel_enum(ch),
          )
        )
        self._release_tip(ch)
    finally:
      # What a channel carries moves its Z window, and the device answers the new one.
      with suppress(Exception):  # in a finally: never mask what went wrong above
        await self._record_channel_bounds()
      await self._record_where_they_stopped()

  async def _emergency_release_of_tips_over_waste(self) -> None:
    """Get the tips off over the waste with the axes and the squeeze drives alone.

    For a device whose Pipettor will not drop what the channels carry: after a power cycle it
    forgets what it holds and refuses `DropTips` and its own initialization. Nothing here goes
    through the coordinator: every move is relative, on the axis itself, and checked against
    where the channels then report themselves. In order:

    1. where the channels are, and which sense something;
    2. every stop disc to Z safety, relatively;
    3. X, then each channel's Y, relatively, to the centre of its waste site;
    4. the length of what is on, from the firmware: its definition, or the shift of the Z window
       it reports where the two disagree;
    5. each carrying channel down, relatively, to 10 mm above the waste's tip-end height;
    6. the squeeze drives let go;
    7. back up to Z safety, relatively.

    Raises:
      RuntimeError: If the deck has no waste sites, or a move did not leave a channel where it should.
    """
    deck = self._require_deck()
    if not isinstance(deck, PrepDeck):
      raise RuntimeError("the waste sites are placed on a PrepDeck; this driver has another deck")
    sites = deck.waste_positions
    if not sites:
      raise RuntimeError("the deck has no waste sites")
    at = await self.request_locations()
    present = await self.sense_tip_presence()
    carrying = [ch for ch, on in enumerate(present) if on]
    if not carrying:
      logger.info("nothing is sensed on the channels; nothing to release")
      return
    traverse = self.default_minimum_traverse_height

    def axis(address: Optional[Address], which: str, ch: int) -> Address:
      if address is None:
        raise RuntimeError(f"channel {ch}'s {which} was not found at setup")
      return address

    zaxes = {ch: axis(self.channels[ch].zaxis, "Z axis", ch) for ch in range(self.num_channels)}
    yaxes = {ch: axis(self.channels[ch].yaxis, "Y axis", ch) for ch in range(self.num_channels)}

    # 4 first, since the stop discs' heights follow from it: reported Z is the bottom of what is on.
    attached = await self.request_attached_tip_information(carrying[0])
    with suppress(Exception):
      await self._record_channel_bounds()
    lengths: Dict[int, float] = {}
    for ch in carrying:
      length = attached.length if attached is not None else 0.0
      window = (
        self.configuration.channels[ch].z_range if ch < len(self.configuration.channels) else None
      )
      if window is not None:
        physical = traverse - window[1]
        if physical > 0.5 and abs(physical - length) > 0.5:
          logger.warning(
            "channel %d's window says %.1f mm below the stop disc, its definition %.1f: the window",
            ch,
            physical,
            length,
          )
          length = physical
      lengths[ch] = length

    # 2. Every stop disc up to Z safety, one channel at a time.
    for ch in range(self.num_channels):
      disc = at[ch].z + lengths.get(ch, 0.0)
      if traverse - disc > 0.5:
        want = Coordinate(at[ch].x, at[ch].y, at[ch].z + (traverse - disc))
        at = await self._move_relative_and_check(
          PrepCmd.PrepZAxisMoveRelative(dest=zaxes[ch], distance=traverse - disc),
          {ch: want},
        )

    # 3. X once, then Y per channel, the smaller target first so nobody passes the one ahead.
    targets = {
      ch: sites[_CHANNEL_TO_WASTE_NAME[ch]].get_location_wrt(deck, "c", "c", "t") for ch in carrying
    }
    x = next(iter(targets.values())).x
    at = await self._move_relative_and_check(
      PrepCmd.PrepXAxisMoveRelative(distance=x - at[0].x),
      {ch: Coordinate(x, at[ch].y, at[ch].z) for ch in range(self.num_channels)},
    )
    for ch in sorted(carrying, key=lambda c: targets[c].y):
      want = Coordinate(at[ch].x, targets[ch].y, at[ch].z)
      at = await self._move_relative_and_check(
        PrepCmd.PrepYAxisMoveRelative(dest=yaxes[ch], distance=targets[ch].y - at[ch].y),
        {ch: want},
      )

    # 5. Down to 10 mm over the waste's tip-end height, 6. let go, 7. back up.
    for ch in carrying:
      down = at[ch].z - (targets[ch].z + 10.0)
      if down > 0:
        want = Coordinate(at[ch].x, at[ch].y, at[ch].z - down)
        at = await self._move_relative_and_check(
          PrepCmd.PrepZAxisMoveRelative(dest=zaxes[ch], distance=-down), {ch: want}
        )
    await self.release_tips(carrying)
    at = await self.request_locations()
    for ch in carrying:
      # Nothing on it now: reported Z is the stop disc, and Z safety is where it goes.
      up = traverse - at[ch].z
      if up > 0.5:
        at = await self._move_relative_and_check(
          PrepCmd.PrepZAxisMoveRelative(dest=zaxes[ch], distance=up),
          {ch: Coordinate(at[ch].x, at[ch].y, traverse)},
        )

  def can_pick_up_tip(self, channel: int, tip: Tip) -> bool:
    """Check if the tip can be picked up by the specified channel.

    Uses the same logic as Nimbus/STAR: only Hamilton tips, no XL tips,
    and channel index must be valid.
    """
    if not isinstance(tip, HamiltonTip):
      return False
    if tip.tip_size in {TipSize.XL}:
      return False
    try:
      n = self._configuration.num_channels
    except RuntimeError:
      n = None
    if n is not None and channel >= n:
      return False
    return True

  # ----------------------------------------
  # Liquid handling
  # ----------------------------------------

  # -- v1/v2 aspirate/dispense dispatch helpers ----------------------------------------------------

  @staticmethod
  def _patch_common_with_cone(
    common: PrepCmd.CommonParameters, segments: list[PrepCmd.SegmentDescriptor]
  ) -> PrepCmd.CommonParameters:
    return patch_common_with_cone(common, segments)

  # -- shared LLD / TADM resolution helpers --------------------------------------------------------

  def _resolve_effective_lld(
    self,
    lld_mode: Optional[List[Pipettes.LLDMode]],
    lld: Optional[PrepCmd.LldParameters],
    n: int,
    *,
    allowed_modes: Optional[frozenset[Pipettes.LLDMode]] = None,
  ) -> bool:
    """Determine whether LLD is active for this pipetting call.

    Validates ``lld_mode`` length, rejects disallowed modes (e.g. PRESSURE for
    dispense), enforces all-or-nothing across channels, and returns a single bool.
    Falls back to ``lld`` presence when ``lld_mode`` is None.
    """
    if lld_mode is not None:
      if len(lld_mode) != n:
        raise ValueError(f"lld_mode length must match len(ops): {len(lld_mode)} != {n}")
      if Pipettes.LLDMode.ZTOUCH in lld_mode:
        raise ValueError("ZTOUCH is the driver's own, never sent: `aspirate` and `dispense` run it")
      if allowed_modes is not None:
        for m in lld_mode:
          if m != Pipettes.LLDMode.OFF and m not in allowed_modes:
            raise ValueError(
              f"Dispense does not support {m.name} LLD — only CAPACITIVE or OFF. "
              "Pressure-based LLD requires aspiration (plunger movement)."
            )
      lld_on = [m != Pipettes.LLDMode.OFF for m in lld_mode]
      if any(lld_on) and not all(lld_on):
        raise ValueError(
          "Prep firmware requires all channels to use the same LLD mode category. "
          "Cannot mix LLDMode.OFF with CAPACITIVE/PRESSURE/DUAL in one call. "
          "Split into separate calls for channels with different LLD modes."
        )
      return all(lld_on)
    return lld is not None

  @staticmethod
  def _default_lld_params(
    effective_lld: bool,
    p_lld: Optional[PrepCmd.PLldParameters] = None,
    c_lld: Optional[PrepCmd.CLldParameters] = None,
    *,
    lld_mode: Optional[Pipettes.LLDMode] = None,
  ) -> Pipettes._LldDefaults:
    return default_lld_params(effective_lld, p_lld, c_lld, lld_mode=lld_mode)

  @staticmethod
  def _lld_for_well(
    effective_lld: bool, lld: Optional[PrepCmd.LldParameters], top_of_well_z: float
  ) -> PrepCmd.LldParameters:
    return lld_for_well(effective_lld, lld, top_of_well_z)

  # -- shared channel resolution -------------------------------------------------------------------

  def _resolve_channel_context(
    self,
    ops: Sequence[_OpT],
    use_channels: List[int],
    *,
    z_fluid: Optional[List[float]] = None,
    z_air: Optional[List[float]] = None,
    z_minimum: Optional[List[float]] = None,
  ) -> _ChannelContext[_OpT]:
    """Resolve shared per-channel state for aspirate or dispense.

    Validates inputs, well geometry and z-parameter defaults. The ops carry piston volumes;
    operation-specific defaults (settling_time, flow_rate, etc.) are the caller's.
    """
    if len(ops) != len(use_channels):
      raise ValueError(f"len(ops) must equal len(use_channels): {len(ops)} != {len(use_channels)}")
    if use_channels and max(use_channels) >= self.num_channels:
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")

    volumes = [float(op.volume) for op in ops]

    well_geometry = [
      _absolute_z_from_well(op.resource, self._require_deck(), op.liquid_height, op.offset.z)
      for op in ops
    ]
    z_minimum = fill_in_defaults(z_minimum, [g.well_bottom for g in well_geometry])
    z_fluid = fill_in_defaults(z_fluid, [g.liquid_surface for g in well_geometry])
    z_air = fill_in_defaults(z_air, [g.z_air for g in well_geometry])

    return _ChannelContext(
      volumes=volumes,
      well_geometry=well_geometry,
      z_minimum=z_minimum,
      z_fluid=z_fluid,
      z_air=z_air,
    )

  # -- aspirate: assemble, send --------------------------------------------------------------------

  @staticmethod
  def _assemble_aspirate_v2(
    kit: _AspirateChannelKit, effective_lld: bool, is_tadm: bool
  ) -> Union[
    PrepCmd.AspirateParametersLldAndTadm2,
    PrepCmd.AspirateParametersLldAndMonitoring2,
    PrepCmd.AspirateParametersNoLldAndTadm2,
    PrepCmd.AspirateParametersNoLldAndMonitoring2,
  ]:
    """Assemble a v2 aspirate parameter struct from pre-resolved kit values."""
    if effective_lld and is_tadm:
      return PrepCmd.AspirateParametersLldAndTadm2(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        container_description=kit.segments,
        common=kit.common,
        lld=kit.lld,
        p_lld=kit.p_lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        tadm=kit.tadm,
        adc=kit.adc,
      )
    elif effective_lld:
      return PrepCmd.AspirateParametersLldAndMonitoring2(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        container_description=kit.segments,
        common=kit.common,
        lld=kit.lld,
        p_lld=kit.p_lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        aspirate_monitoring=kit.monitoring,
        adc=kit.adc,
      )
    elif is_tadm:
      return PrepCmd.AspirateParametersNoLldAndTadm2(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        container_description=kit.segments,
        common=kit.common,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )
    else:
      return PrepCmd.AspirateParametersNoLldAndMonitoring2(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        container_description=kit.segments,
        common=kit.common,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        aspirate_monitoring=kit.monitoring,
      )

  def _assemble_aspirate_v1(
    self, kit: _AspirateChannelKit, effective_lld: bool, is_tadm: bool
  ) -> Union[
    PrepCmd.AspirateParametersLldAndTadm,
    PrepCmd.AspirateParametersLldAndMonitoring,
    PrepCmd.AspirateParametersNoLldAndTadm,
    PrepCmd.AspirateParametersNoLldAndMonitoring,
  ]:
    """Assemble a v1 aspirate parameter struct (cone-patched, no segments)."""
    patched = self._patch_common_with_cone(kit.common, kit.segments)
    if effective_lld and is_tadm:
      return PrepCmd.AspirateParametersLldAndTadm(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        common=patched,
        lld=kit.lld,
        p_lld=kit.p_lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        tadm=kit.tadm,
        adc=kit.adc,
      )
    elif effective_lld:
      return PrepCmd.AspirateParametersLldAndMonitoring(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        common=patched,
        lld=kit.lld,
        p_lld=kit.p_lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        aspirate_monitoring=kit.monitoring,
        adc=kit.adc,
      )
    elif is_tadm:
      return PrepCmd.AspirateParametersNoLldAndTadm(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        common=patched,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )
    else:
      return PrepCmd.AspirateParametersNoLldAndMonitoring(
        default_values=False,
        channel=kit.channel,
        aspirate=kit.aspirate,
        common=patched,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        aspirate_monitoring=kit.monitoring,
      )

  # Command dispatch tables: (effective_lld, is_tadm, use_v2) → command class
  _ASPIRATE_CMD = {
    (True, True, True): PrepCmd.PrepAspirateWithLldTadmV2,
    (True, True, False): PrepCmd.PrepAspirateWithLldTadm,
    (True, False, True): PrepCmd.PrepAspirateWithLldV2,
    (True, False, False): PrepCmd.PrepAspirateWithLld,
    (False, True, True): PrepCmd.PrepAspirateTadmV2,
    (False, True, False): PrepCmd.PrepAspirateTadm,
    (False, False, True): PrepCmd.PrepAspirateNoLldMonitoringV2,
    (False, False, False): PrepCmd.PrepAspirateNoLldMonitoring,
  }

  async def _unchecked_fw_aspirate(
    self,
    kits: list[_AspirateChannelKit],
    effective_lld: bool,
    is_tadm: bool,
    use_v2: bool,
    read_timeout: Optional[float] = None,
  ) -> None:
    """Send the aspiration as it is given: one entry per channel, its structs as they are.

    Args:
      kits: each channel's firmware structs.
      effective_lld: whether the LLD variant is sent.
      is_tadm: whether the TADM variant is sent.
      use_v2: whether the v2 command is sent, with its container description.
      read_timeout: answer timeout in s. The link's when None.
    """
    cmd_cls = self._ASPIRATE_CMD[(effective_lld, is_tadm, use_v2)]
    assembler = self._assemble_aspirate_v2 if use_v2 else self._assemble_aspirate_v1
    params = [assembler(k, effective_lld, is_tadm) for k in kits]
    command: TCPCommand[None] = cmd_cls(aspirate_parameters=params)  # type: ignore[arg-type]
    await self._driver.send_command(command, read_timeout=read_timeout)

  async def _aspirate_in_one_move(
    self,
    use_channels: List[int],
    locations: List[Coordinate],
    lld_search_heights: List[float],
    minimum_allowed_z_position_during: List[float],
    piston_volumes: List[float],
    *,
    lld_mode: Optional[Pipettes.LLDMode] = None,
    clld_sensitivity: Optional[int] = None,
    blow_out_air_volumes: Optional[List[float]] = None,
    immersion_depths: Optional[List[float]] = None,
    pre_wetting_volumes: Optional[List[float]] = None,
    pre_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[List[float]] = None,
    flow_rates: Optional[List[float]] = None,
    settling_times: Optional[List[float]] = None,
    swap_speeds: Optional[List[float]] = None,
    clot_detection_heights: Optional[List[float]] = None,
    pull_out_distances_transport_air: Optional[List[float]] = None,
    transport_air_volumes: Optional[List[float]] = None,
    minimum_traverse_height_end: Optional[float] = None,
    tube_radii: List[float],
    z_air: Optional[List[float]] = None,
    z_bottom_search_offset: Optional[List[float]] = None,
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]] = None,
    lld: Optional[PrepCmd.LldParameters] = None,
    p_lld: Optional[PrepCmd.PLldParameters] = None,
    tadm: Optional[PrepCmd.TadmParameters] = None,
    read_timeout: Optional[float] = None,
    command_version: Optional[Literal["v1", "v2"]] = None,
    check_only: bool = False,
  ) -> None:
    """Aspirate at each place given, the channels together, in one command.

    Positions and heights on the deck in mm, volumes in uL, speeds in mm/s or uL/s, times in s, one
    entry per channel in `use_channels`' order. No model update: `aspirate` does that.

    Args:
      use_channels: which channels, 0-indexed from the back.
      locations: where each tip bottom goes; the z is the liquid surface.
      lld_search_heights: where each LLD search starts.
      minimum_allowed_z_position_during: how low each tip bottom may go.
      piston_volumes: what each piston draws.
      lld_mode: how the liquid is found, one mode for every channel. None runs a search only when
        `lld` is given.
      clld_sensitivity: capacitive LLD sensitivity. 3 when None.
      blow_out_air_volumes: air drawn before the liquid. 0.0 when None.
      immersion_depths: how far under the surface each tip aspirates. With LLD the search's
        `z_submerge`, 2.0 when None; without, off the location's z, 0.0 when None.
      pre_wetting_volumes: drawn and returned first. 0.0 when None.
      pre_mixes: a `Mix` per channel, mixed before the draw, None for no mixing.
      mix_positions_from_liquid_surface: mixing depth under the aspirate height. 0.0 when None.
      flow_rates: 100.0 when None.
      settling_times: wait in the liquid. 1.0 when None.
      swap_speeds: speed of leaving the liquid. 10.0 when None.
      clot_detection_heights: how far a clot may hold each tip back, in mm. 0.0 when None; only 0.0
        until the check is verified on the device.
      pull_out_distances_transport_air: rise above the surface before drawing transport air. 10.0
        when None.
      transport_air_volumes: air drawn after the liquid. 0.0 when None.
      minimum_traverse_height_end: tip bottom height at the end. The traverse height less each
        tip's overhang when None.
      tube_radii: each container's radius, for the firmware's surface following.
      z_air: each tip bottom height to draw transport air at, in place of the pull-out distance.
      z_bottom_search_offset: 2.0 when None.
      container_segments: each container's cross-sections. None sends none.
      lld: the LLD search's block as it is, in place of the one built here.
      p_lld: the pressure LLD block as it is.
      tadm: the TADM block as it is; given, the aspiration is monitored.
      read_timeout: answer timeout in s. Long enough for the search when LLD runs and None.
      command_version: "v1" or "v2". What the firmware supports when None.
      check_only: refuse what would be refused, and send nothing.

    Raises:
      ValueError: If the lists do not match or a channel is out of range.
      RuntimeError: If `minimum_traverse_height_end` is None and a channel carries no tip.
    """
    n = len(use_channels)
    for name, length in (
      ("locations", len(locations)),
      ("lld_search_heights", len(lld_search_heights)),
      ("minimum_allowed_z_position_during", len(minimum_allowed_z_position_during)),
      ("piston_volumes", len(piston_volumes)),
      ("tube_radii", len(tube_radii)),
    ):
      if length != n:
        raise ValueError(f"{name} length must match use_channels ({n})")
    if any(not 0 <= ch < self.num_channels for ch in use_channels):
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    effective_lld = self._resolve_effective_lld(
      None if lld_mode is None else [lld_mode] * n, lld, n
    )
    clot_detection_heights = fill_in_defaults(clot_detection_heights, [0.0] * n)
    if any(h != 0 for h in clot_detection_heights):
      raise ValueError("clot detection is not verified on the Prep yet; give 0.0")
    c_lld = None
    if clld_sensitivity is not None:
      base = default_lld_params(True, lld_mode=Pipettes.LLDMode.CAPACITIVE).c_lld
      c_lld = replace(base, sensitivity=clld_sensitivity)
    lld_defaults = self._default_lld_params(effective_lld, p_lld, c_lld, lld_mode=lld_mode)
    blow_out_air_volumes = fill_in_defaults(blow_out_air_volumes, [0.0] * n)
    pre_wetting_volumes = fill_in_defaults(pre_wetting_volumes, [0.0] * n)
    flow_rates = fill_in_defaults(flow_rates, [100.0] * n)
    if any(f <= 0 for f in flow_rates):
      raise ValueError(f"flow_rates must be above 0, got {flow_rates}")
    settling_times = fill_in_defaults(settling_times, [1.0] * n)
    swap_speeds = fill_in_defaults(swap_speeds, [10.0] * n)
    transport_air_volumes = fill_in_defaults(transport_air_volumes, [0.0] * n)
    z_bottom_search_offset = fill_in_defaults(z_bottom_search_offset, [2.0] * n)
    pull_out_distances_transport_air = fill_in_defaults(
      pull_out_distances_transport_air, [10.0] * n
    )
    z_air = fill_in_defaults(
      z_air, [loc.z + d for loc, d in zip(locations, pull_out_distances_transport_air)]
    )
    if immersion_depths is not None and len(immersion_depths) != n:
      raise ValueError(f"immersion_depths length must match use_channels ({n})")
    if minimum_traverse_height_end is not None:
      z_finals = [minimum_traverse_height_end] * n
    else:
      traverse = self._resolve_traverse_height(None)
      tips = self._require_mounted_tips(use_channels)
      z_finals = [traverse - (tip.get_size_z() - tip.fitting_depth) for tip in tips]
    if any(m is not None and m.auto_surface_following for m in pre_mixes or []):
      raise ValueError(
        "the Prep's mix follows no surface; give pre_mixes no auto_surface_following"
      )
    mix_blocks = get_mix_parameters(pre_mixes, n, mix_positions_from_liquid_surface)

    kits: list[_AspirateChannelKit] = []
    for i in sorted(range(n), key=lambda j: use_channels[j]):
      loc = locations[i]
      lld_block = self._lld_for_well(effective_lld, lld, lld_search_heights[i])
      if immersion_depths is not None:
        lld_block = replace(lld_block, z_submerge=immersion_depths[i])
      z_fluid = loc.z - (immersion_depths[i] if immersion_depths is not None else 0.0)
      kits.append(
        _AspirateChannelKit(
          channel=self.channel_enum(use_channels[i]),
          aspirate=PrepCmd.AspirateParameters.from_location(
            loc, prewet_volume=pre_wetting_volumes[i], blowout_volume=blow_out_air_volumes[i]
          ),
          common=PrepCmd.CommonParameters.for_op(
            piston_volumes[i],
            tube_radii[i],
            flow_rate=flow_rates[i],
            z_minimum=minimum_allowed_z_position_during[i],
            z_final=z_finals[i],
            z_liquid_exit_speed=swap_speeds[i],
            transport_air_volume=transport_air_volumes[i],
            settling_time=settling_times[i],
          ),
          segments=container_segments[i] if container_segments is not None else [],
          no_lld=PrepCmd.NoLldParameters.for_fixed_z(
            z_fluid, z_air[i], z_bottom_search_offset=z_bottom_search_offset[i]
          ),
          lld=lld_block,
          p_lld=lld_defaults.p_lld,
          c_lld=lld_defaults.c_lld,
          monitoring=PrepCmd.AspirateMonitoringParameters.default(),
          tadm=tadm or PrepCmd.TadmParameters.default(),
          mix=mix_blocks[i],
          adc=PrepCmd.AdcParameters.default(),
        )
      )

    if read_timeout is None and effective_lld:
      read_timeout = lld_seek_timeout(
        kits[0].lld,
        min(minimum_allowed_z_position_during),
        approach_from_z=self.default_minimum_traverse_height,
      )
    if check_only:
      return
    await self._unchecked_fw_aspirate(
      kits,
      effective_lld,
      tadm is not None,
      self._resolve_command_version(command_version),
      read_timeout=read_timeout if effective_lld else None,
    )

  # -- dispense: assemble, send --------------------------------------------------------------------

  @staticmethod
  def _assemble_dispense_v2(
    kit: _DispenseChannelKit, effective_lld: bool
  ) -> Union[PrepCmd.DispenseParametersLld2, PrepCmd.DispenseParametersNoLld2]:
    """Assemble a v2 dispense parameter struct from pre-resolved kit values."""
    if effective_lld:
      return PrepCmd.DispenseParametersLld2(
        default_values=False,
        channel=kit.channel,
        dispense=kit.dispense,
        container_description=kit.segments,
        common=kit.common,
        lld=kit.lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )
    else:
      return PrepCmd.DispenseParametersNoLld2(
        default_values=False,
        channel=kit.channel,
        dispense=kit.dispense,
        container_description=kit.segments,
        common=kit.common,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )

  def _assemble_dispense_v1(
    self, kit: _DispenseChannelKit, effective_lld: bool
  ) -> Union[PrepCmd.DispenseParametersLld, PrepCmd.DispenseParametersNoLld]:
    """Assemble a v1 dispense parameter struct (cone-patched, no segments)."""
    patched = self._patch_common_with_cone(kit.common, kit.segments)
    if effective_lld:
      return PrepCmd.DispenseParametersLld(
        default_values=False,
        channel=kit.channel,
        dispense=kit.dispense,
        common=patched,
        lld=kit.lld,
        c_lld=kit.c_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )
    else:
      return PrepCmd.DispenseParametersNoLld(
        default_values=False,
        channel=kit.channel,
        dispense=kit.dispense,
        common=patched,
        no_lld=kit.no_lld,
        mix=kit.mix,
        adc=kit.adc,
        tadm=kit.tadm,
      )

  # Command dispatch table: (effective_lld, use_v2) → command class
  _DISPENSE_CMD = {
    (True, True): PrepCmd.PrepDispenseWithLldV2,
    (True, False): PrepCmd.PrepDispenseWithLld,
    (False, True): PrepCmd.PrepDispenseNoLldV2,
    (False, False): PrepCmd.PrepDispenseNoLld,
  }

  async def _unchecked_fw_dispense(
    self,
    kits: list[_DispenseChannelKit],
    effective_lld: bool,
    use_v2: bool,
    read_timeout: Optional[float] = None,
  ) -> None:
    """Send the dispense as it is given: one entry per channel, its structs as they are.

    Args:
      kits: each channel's firmware structs.
      effective_lld: whether the LLD variant is sent.
      use_v2: whether the v2 command is sent, with its container description.
      read_timeout: answer timeout in s. The link's when None.
    """
    cmd_cls = self._DISPENSE_CMD[(effective_lld, use_v2)]
    assembler = self._assemble_dispense_v2 if use_v2 else self._assemble_dispense_v1
    params = [assembler(k, effective_lld) for k in kits]
    command: TCPCommand[None] = cmd_cls(dispense_parameters=params)  # type: ignore[arg-type]
    await self._driver.send_command(command, read_timeout=read_timeout)

  async def _dispense_in_one_move(
    self,
    use_channels: List[int],
    locations: List[Coordinate],
    lld_search_heights: List[float],
    minimum_allowed_z_position_during: List[float],
    piston_volumes: List[float],
    *,
    lld_mode: Optional[Pipettes.LLDMode] = None,
    clld_sensitivity: Optional[int] = None,
    immersion_depths: Optional[List[float]] = None,
    transport_air_volumes: Optional[List[float]] = None,
    flow_rates: Optional[List[float]] = None,
    cut_off_speeds: Optional[List[float]] = None,
    stop_back_volumes: Optional[List[float]] = None,
    settling_times: Optional[List[float]] = None,
    swap_speeds: Optional[List[float]] = None,
    pull_out_distances_transport_air: Optional[List[float]] = None,
    minimum_traverse_height_end: Optional[float] = None,
    tube_radii: List[float],
    z_air: Optional[List[float]] = None,
    z_bottom_search_offset: Optional[List[float]] = None,
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]] = None,
    lld: Optional[PrepCmd.LldParameters] = None,
    read_timeout: Optional[float] = None,
    command_version: Optional[Literal["v1", "v2"]] = None,
    check_only: bool = False,
  ) -> None:
    """Dispense at each place given, the channels together, in one command.

    Positions and heights on the deck in mm, volumes in uL, speeds in mm/s or uL/s, times in s, one
    entry per channel in `use_channels`' order. No model update: `dispense` does that.

    Args:
      use_channels: which channels, 0-indexed from the back.
      locations: where each tip bottom goes; the z is the liquid surface.
      lld_search_heights: where each LLD search starts.
      minimum_allowed_z_position_during: how low each tip bottom may go.
      piston_volumes: what each piston pushes out.
      lld_mode: how the liquid is found, one mode for every channel: OFF or CAPACITIVE. None runs
        a search only when `lld` is given.
      clld_sensitivity: capacitive LLD sensitivity. 3 when None.
      immersion_depths: how far under the surface each tip dispenses. With LLD the search's
        `z_submerge`, 2.0 when None; without, off the location's z, 0.0 when None.
      transport_air_volumes: the firmware's transport air volume. 0.0 when None.
      flow_rates: 120.0 when None.
      cut_off_speeds: the firmware's cutoff speed. 5.0 when None.
      stop_back_volumes: the firmware's stop-back volume. 0.0 when None.
      settling_times: wait in the liquid. 0.0 when None.
      swap_speeds: speed of leaving the liquid. 10.0 when None.
      pull_out_distances_transport_air: rise above the surface where the slow exit ends. 10.0 when
        None.
      minimum_traverse_height_end: tip bottom height at the end. The traverse height less each
        tip's overhang when None.
      tube_radii: each container's radius, for the firmware's surface following.
      z_air: each tip bottom height where the slow exit ends, in place of the pull-out distance.
      z_bottom_search_offset: 2.0 when None.
      container_segments: each container's cross-sections. None sends none.
      lld: the LLD search's block as it is, in place of the one built here.
      read_timeout: answer timeout in s. Long enough for the search when LLD runs and None.
      command_version: "v1" or "v2". What the firmware supports when None.
      check_only: refuse what would be refused, and send nothing.

    Raises:
      ValueError: If the lists do not match, a channel is out of range, the LLD mode is not
        OFF or CAPACITIVE, or a flow rate is not above 0.
      RuntimeError: If `minimum_traverse_height_end` is None and a channel carries no tip.
    """
    n = len(use_channels)
    for name, length in (
      ("locations", len(locations)),
      ("lld_search_heights", len(lld_search_heights)),
      ("minimum_allowed_z_position_during", len(minimum_allowed_z_position_during)),
      ("piston_volumes", len(piston_volumes)),
      ("tube_radii", len(tube_radii)),
    ):
      if length != n:
        raise ValueError(f"{name} length must match use_channels ({n})")
    if any(not 0 <= ch < self.num_channels for ch in use_channels):
      raise ValueError(f"use_channels index out of range (valid: 0..{self.num_channels - 1})")
    effective_lld = self._resolve_effective_lld(
      None if lld_mode is None else [lld_mode] * n,
      lld,
      n,
      allowed_modes=frozenset({Pipettes.LLDMode.CAPACITIVE}),
    )
    c_lld = None
    if clld_sensitivity is not None:
      base = default_lld_params(True, lld_mode=Pipettes.LLDMode.CAPACITIVE).c_lld
      c_lld = replace(base, sensitivity=clld_sensitivity)
    lld_defaults = self._default_lld_params(effective_lld, c_lld=c_lld, lld_mode=lld_mode)
    flow_rates = fill_in_defaults(flow_rates, [120.0] * n)
    if any(f <= 0 for f in flow_rates):
      raise ValueError(f"flow_rates must be above 0, got {flow_rates}")
    cut_off_speeds = fill_in_defaults(cut_off_speeds, [5.0] * n)
    stop_back_volumes = fill_in_defaults(stop_back_volumes, [0.0] * n)
    settling_times = fill_in_defaults(settling_times, [0.0] * n)
    swap_speeds = fill_in_defaults(swap_speeds, [10.0] * n)
    transport_air_volumes = fill_in_defaults(transport_air_volumes, [0.0] * n)
    z_bottom_search_offset = fill_in_defaults(z_bottom_search_offset, [2.0] * n)
    pull_out_distances_transport_air = fill_in_defaults(
      pull_out_distances_transport_air, [10.0] * n
    )
    z_air = fill_in_defaults(
      z_air, [loc.z + d for loc, d in zip(locations, pull_out_distances_transport_air)]
    )
    if immersion_depths is not None and len(immersion_depths) != n:
      raise ValueError(f"immersion_depths length must match use_channels ({n})")
    if minimum_traverse_height_end is not None:
      z_finals = [minimum_traverse_height_end] * n
    else:
      traverse = self._resolve_traverse_height(None)
      tips = self._require_mounted_tips(use_channels)
      z_finals = [traverse - (tip.get_size_z() - tip.fitting_depth) for tip in tips]

    kits: list[_DispenseChannelKit] = []
    for i in sorted(range(n), key=lambda j: use_channels[j]):
      lld_block = self._lld_for_well(effective_lld, lld, lld_search_heights[i])
      if immersion_depths is not None:
        lld_block = replace(lld_block, z_submerge=immersion_depths[i])
      z_fluid = locations[i].z - (immersion_depths[i] if immersion_depths is not None else 0.0)
      kits.append(
        _DispenseChannelKit(
          channel=self.channel_enum(use_channels[i]),
          dispense=PrepCmd.DispenseParameters.for_op(
            locations[i], stop_back_volume=stop_back_volumes[i], cutoff_speed=cut_off_speeds[i]
          ),
          common=PrepCmd.CommonParameters.for_op(
            piston_volumes[i],
            tube_radii[i],
            flow_rate=flow_rates[i],
            z_minimum=minimum_allowed_z_position_during[i],
            z_final=z_finals[i],
            z_liquid_exit_speed=swap_speeds[i],
            transport_air_volume=transport_air_volumes[i],
            settling_time=settling_times[i],
          ),
          segments=container_segments[i] if container_segments is not None else [],
          no_lld=PrepCmd.NoLldParameters.for_fixed_z(
            z_fluid, z_air[i], z_bottom_search_offset=z_bottom_search_offset[i]
          ),
          lld=lld_block,
          c_lld=lld_defaults.c_lld,
          tadm=PrepCmd.TadmParameters.default(),
          mix=PrepCmd.MixParameters.default(),
          adc=PrepCmd.AdcParameters.default(),
        )
      )

    if read_timeout is None and effective_lld:
      read_timeout = lld_seek_timeout(
        kits[0].lld,
        min(minimum_allowed_z_position_during),
        approach_from_z=self.default_minimum_traverse_height,
      )
    if check_only:
      return
    await self._unchecked_fw_dispense(
      kits,
      effective_lld,
      self._resolve_command_version(command_version),
      read_timeout=read_timeout if effective_lld else None,
    )

  # -- aspirate / dispense orchestrators -----------------------------------------------------------

  def _build_transfers(
    self,
    resources: Sequence[Container],
    vols: Sequence[float],
    use_channels: List[int],
    *,
    offsets: Optional[Sequence[Coordinate]] = None,
    liquid_height: Optional[Sequence[Optional[float]]] = None,
    flow_rates: Optional[Sequence[Optional[float]]] = None,
    blow_out_air_volume: Optional[Sequence[Optional[float]]] = None,
  ) -> List[_PipetteTransfer]:
    resources = list(resources)
    vols = [float(v) for v in vols]
    if len(resources) != len(use_channels) or len(vols) != len(use_channels):
      raise ValueError("resources, vols, and use_channels must have the same length")
    tips = self._require_mounted_tips(use_channels)
    n = len(use_channels)
    offs = list(offsets) if offsets is not None else [Coordinate.zero()] * n
    lhs = list(liquid_height) if liquid_height is not None else [None] * n
    frs = list(flow_rates) if flow_rates is not None else [None] * n
    bavs = list(blow_out_air_volume) if blow_out_air_volume is not None else [None] * n
    for name, seq in (
      ("offsets", offs),
      ("liquid_height", lhs),
      ("flow_rates", frs),
      ("blow_out_air_volume", bavs),
    ):
      if len(seq) != n:
        raise ValueError(f"{name} length must match use_channels ({n})")
    return [
      _PipetteTransfer(
        resource=r,
        tip=t,
        volume=v,
        offset=o,
        liquid_height=lh,
        flow_rate=fr,
        blow_out_air_volume=bav,
      )
      for r, t, v, o, lh, fr, bav in zip(resources, tips, vols, offs, lhs, frs, bavs)
    ]

  def _get_liquid_heights(
    self,
    containers: Sequence[Container],
    liquid_heights: Optional[Sequence[Optional[float]]],
    effective_lld: bool,
  ) -> List[Optional[float]]:
    """Each container's liquid height above its cavity bottom: as given, else from its volume.

    Args:
      containers: the containers, in the call's order.
      liquid_heights: the heights given, in mm, None where not given.
      effective_lld: whether an LLD search runs; it finds the surface, so no height is needed.

    Returns:
      The height of each container, in mm, None where the search is left to find it.

    Raises:
      ValueError: If the heights and containers differ in number.
      RuntimeError: If a height is missing, volume tracking is off and no LLD runs.
    """
    heights = list(liquid_heights) if liquid_heights is not None else [None] * len(containers)
    if len(heights) != len(containers):
      raise ValueError(f"liquid_heights length must match containers ({len(containers)})")
    tracking = does_volume_tracking()
    resolved: List[Optional[float]] = []
    for container, height in zip(containers, heights):
      if height is None and not effective_lld:
        if not tracking:
          raise RuntimeError(
            f"no liquid height given for {container.name}, volume tracking is off and no LLD "
            "runs, so nothing knows where its liquid is"
          )
        height = get_liquid_height_from_volume(container, container.tracker.get_used_volume())
      resolved.append(height)
    return resolved

  def _get_resource_offsets(
    self, containers: Sequence[Container], use_channels: List[int]
  ) -> List[Coordinate]:
    """Each channel's offset in its container: channels sharing one spread across it in Y.

    Args:
      containers: one per channel used.
      use_channels: which channels, in the containers' order.

    Returns:
      One offset per container; zero for a container only one channel goes to.

    Raises:
      ValueError: If the channels sharing a container do not fit in it.
    """
    offsets = [Coordinate.zero()] * len(containers)
    for container in {id(c): c for c in containers}.values():
      jobs = [i for i, c in enumerate(containers) if c is container]
      if len(jobs) < 2:
        continue
      jobs.sort(key=lambda i: use_channels[i])
      spread = compute_nonconsecutive_channel_offsets(
        container, [use_channels[i] for i in jobs], self.minimum_y_spacings
      )
      if spread is None:
        raise ValueError(
          f"channels {[use_channels[i] for i in jobs]} do not fit in {container.name}"
        )
      for i, offset in zip(jobs, spread):
        offsets[i] = offset
    return offsets

  async def _aspirate_batch(
    self,
    x_position: float,
    containers: List[Container],
    drawn: List[float],
    use_channels: List[int],
    resource_offsets: List[Coordinate],
    liquid_heights: Optional[List[Optional[float]]],
    lld_mode: Optional[Pipettes.LLDMode],
    flow_rates: Optional[List[Optional[float]]],
    *,
    liquid: List[float],
    clld_sensitivity: Optional[int],
    immersion_depths: Optional[List[float]],
    blow_out_air_volumes: Optional[List[Optional[float]]],
    pre_wetting_volumes: Optional[List[float]],
    clot_detection_heights: Optional[List[float]],
    z_fluid: Optional[List[float]],
    minimum_allowed_z_positions_during: Optional[List[float]],
    pre_mixes: Optional[List[Optional[Mix]]],
    mix_positions_from_liquid_surface: Optional[List[float]],
    settling_times: Optional[List[float]],
    swap_speeds: Optional[List[float]],
    pull_out_distances_transport_air: Optional[List[float]],
    transport_air_volumes: Optional[List[float]],
    z_air: Optional[List[float]],
    minimum_traverse_height_end: Optional[float],
    tadm: Optional[PrepCmd.TadmParameters],
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]],
    surface_following_distances: Optional[List[Optional[float]]],
    command_version: Optional[Literal["v1", "v2"]],
    check_only: bool,
    floor_touched: bool = False,
    surface_found: bool = False,
  ) -> List[float]:
    """Aspirate one batch in one command, the channels already over it; book and settle volumes.

    A container holding less than asked gives what it holds, the rest is air, with a warning.

    Every other argument is `aspirate`'s, one entry per container of the batch where per container.

    Args:
      x_position: the batch's X, sent for every channel, in mm.
      drawn: the piston volumes, per container, in uL.
      liquid: the liquid each takes, per container, in uL: what is booked.
      resource_offsets: as `aspirate` resolved them.
      z_fluid: the tip bottom height to aspirate at, in mm, per container: the floor touched under
        ZTOUCH, the surface found under CAPACITIVE. From the liquid heights when None.
      minimum_traverse_height_end: the tip bottom height every tip is left at, in mm.
      check_only: refuse what would be refused; nothing is booked or sent.
      floor_touched: whether `z_fluid` is a Z-touch's floor: no liquid height is needed, and a
        container holding less than asked is an info line, not a warning.
      surface_found: whether `z_fluid` is the surface a search found: no liquid height is needed.

    Returns:
      The liquid volume each channel takes, in uL.
    """
    ops = self._build_transfers(
      containers,
      drawn,
      use_channels,
      offsets=resource_offsets,
      liquid_height=self._get_liquid_heights(
        containers, liquid_heights, floor_touched or surface_found
      ),
      flow_rates=flow_rates,
      blow_out_air_volume=blow_out_air_volumes,
    )
    ctx = self._resolve_channel_context(
      ops,
      use_channels,
      z_fluid=z_fluid,
      z_air=z_air,
      z_minimum=minimum_allowed_z_positions_during,
    )
    deck = self._require_deck()
    # The firmware reads the profile at the tip's height, counted from z_minimum
    bottoms = [op.resource.get_location_wrt(deck, "c", "c", "cavity_bottom").z for op in ops]
    distances = [
      None if surface_following_distances is None else surface_following_distances[i]
      for i in range(len(ops))
    ]
    segments = [
      container_segments[i]
      if container_segments is not None
      else _get_container_segments(
        op.resource,
        liquid_height=ctx.z_fluid[i] - bottoms[i],
        piston_volume=ctx.volumes[i],
        surface_following_distance=distances[i],
        profile_start=ctx.z_minimum[i] - bottoms[i],
      )
      for i, op in enumerate(ops)
    ]
    locations = [
      Coordinate(
        x_position,
        op.resource.get_location_wrt(deck, "c", "c", "cavity_bottom").y + op.offset.y,
        ctx.z_fluid[i],
      )
      for i, op in enumerate(ops)
    ]
    booked = list(liquid)
    if not check_only and does_volume_tracking():
      # A draw past what a container holds takes the rest as air, which is how a well is emptied
      # on purpose, so under ZTOUCH that is an info line.
      held = {id(op.resource): op.resource.tracker.get_used_volume() for op in ops}
      for i, (ch, op) in enumerate(zip(use_channels, ops)):
        if op.resource.tracker.is_disabled:
          continue
        booked[i] = min(liquid[i], max(held[id(op.resource)], 0.0))
        if booked[i] < liquid[i]:
          (logger.info if floor_touched else logger.warning)(
            "channel %d draws %.1f uL from %s, which holds %.1f uL; the rest is air",
            ch,
            liquid[i],
            op.resource.name,
            held[id(op.resource)],
          )
        held[id(op.resource)] -= booked[i]
    volume_intents = [
      VolumeTransferIntent(
        channel=ch,
        container=op.resource,
        tip=op.tip,
        volume_ul=booked[i],
        direction="aspirate",
      )
      for i, (ch, op) in enumerate(zip(use_channels, ops))
    ]
    if not check_only:
      queue_volume_transfers(volume_intents)

    aspirated = {ch: False for ch in use_channels}
    try:
      await self._aspirate_in_one_move(
        use_channels,
        locations,
        [g.top_of_well for g in ctx.well_geometry],
        ctx.z_minimum,
        ctx.volumes,
        # Without segments the firmware follows tube_radius, and 0 does not follow
        tube_radii=[
          0.0 if d == 0 else _effective_radius(op.resource) for d, op in zip(distances, ops)
        ],
        lld_mode=lld_mode,
        clld_sensitivity=clld_sensitivity,
        immersion_depths=None if immersion_depths is None else list(immersion_depths),
        blow_out_air_volumes=[
          op.blow_out_air_volume if op.blow_out_air_volume is not None else 0.0 for op in ops
        ],
        pre_wetting_volumes=pre_wetting_volumes,
        pre_mixes=pre_mixes,
        mix_positions_from_liquid_surface=mix_positions_from_liquid_surface,
        flow_rates=[op.flow_rate if op.flow_rate is not None else 100.0 for op in ops],
        settling_times=settling_times,
        swap_speeds=swap_speeds,
        transport_air_volumes=transport_air_volumes,
        pull_out_distances_transport_air=pull_out_distances_transport_air,
        minimum_traverse_height_end=minimum_traverse_height_end,
        z_air=z_air,
        container_segments=segments,
        clot_detection_heights=clot_detection_heights,
        tadm=tadm,
        command_version=command_version,
        check_only=check_only,
      )
      aspirated = all_channels_succeeded(use_channels)
    except ChannelizedError as e:
      # It can fail on some channels and not others, and the device says which.
      aspirated = successes_from_failed_channels(use_channels, e.errors)
      raise
    finally:
      # What each channel took is what its tip now holds, and the well no longer does
      if not check_only:
        finalize_volume_ops(volume_intents, aspirated)
    return liquid

  def _check_tips_have_room(self, tips: Sequence[Tip], volumes: Sequence[float]) -> None:
    """Refuse more than a tip has room for.

    Args:
      tips: the tip each job fills, per job.
      volumes: the liquid volume each job takes, in uL.

    Raises:
      TooLittleVolumeError: If a tip has less room than its job takes.
    """
    if not does_volume_tracking():
      return
    for tip, volume in zip(tips, volumes):
      room = tip.tracker.get_free_volume()
      if not tip.tracker.is_disabled and volume - room > 1e-6:
        raise TooLittleVolumeError(f"a tip with room for {room} uL asked to take {volume} uL")

  def _check_ztouch(
    self,
    containers: Sequence[Container],
    use_channels: Sequence[int],
    touched: Sequence[int],
    z_cavity_bottom: Sequence[float],
    *,
    search_speed: float,
    approach_speed: float,
  ) -> None:
    """Refuse a Z-touch the channels cannot make, before anything moves; warn of 50 uL tips.

    Args:
      containers: per job.
      use_channels: the channel of each container, per job.
      touched: the jobs on Z touch.
      z_cavity_bottom: per job, on the deck in mm.
      search_speed: in mm/s.
      approach_speed: in mm/s.

    Raises:
      ValueError: A speed out of range, or a search end out of reach.
    """
    if search_speed <= 0:
      raise ValueError(f"search_speed must be above 0 mm/s, is {search_speed}")
    low, high = self.configuration.z_speed_range
    if not low <= approach_speed <= high:
      raise ValueError(f"approach_speed must be between {low} and {high} mm/s, is {approach_speed}")
    for job in touched:
      self._get_floor_search_end(use_channels[job], z_cavity_bottom[job])
    self._warn_ztouch_on_soft_tips(use_channels[job] for job in touched)

  async def _touch_floors_of_batch(
    self,
    batch: ChannelBatch,
    containers: Sequence[Container],
    *,
    z_cavity_bottom: Sequence[float],
    z_top: Sequence[float],
    search_speed: float,
    approach_speed: float,
  ) -> List[float]:
    """Z-touch the floor under each of the batch's containers, as `_probe_batch_floors`.

    Args:
      batch: the channels and which container each has, by job index.
      containers: per job.
      z_cavity_bottom: per job, on the deck in mm.
      z_top: per job, on the deck in mm.
      search_speed: in mm/s.
      approach_speed: down to the tops, in mm/s.

    Returns:
      The tip bottom height touched, on the deck in mm, in the batch's job order.

    Raises:
      RuntimeError: A floor not met.
    """
    found = await self._probe_batch_floors(
      batch,
      z_cavity_bottom=z_cavity_bottom,
      z_top=z_top,
      search_speed=search_speed,
      approach_speed=approach_speed,
    )
    floors = []
    for channel, job in zip(batch.channels, batch.indices):
      height = found[job][0]
      if height is None:
        raise RuntimeError(
          f"channel {channel} met no floor in {containers[job].name} down to "
          f"{self.ztouch_search_limit_below_cavity_bottom} mm under its modelled cavity bottom"
        )
      logger.info(
        "channel %d touched the floor of %s at %.2f mm, the model has it at %.2f mm",
        channel,
        containers[job].name,
        height,
        z_cavity_bottom[job],
      )
      floors.append(height)
    return floors

  def _get_liquid_search_end(self, channel: int, z_cavity_bottom: float) -> float:
    """Where a channel's liquid search stops: `search_limit_below_cavity_bottom` under the bottom.

    Args:
      channel: which channel, 0-indexed from the back.
      z_cavity_bottom: the modelled cavity bottom, on the deck in mm.

    Returns:
      The tip bottom height, in mm, no lower than the channel reaches.
    """
    end = round(z_cavity_bottom - self.search_limit_below_cavity_bottom, 2)
    window = (
      self.configuration.channels[channel].z_range
      if channel < len(self.configuration.channels)
      else None
    )
    return end if window is None else max(end, window[0])

  async def _search_liquid_of_batch(
    self,
    batch: ChannelBatch,
    containers: Sequence[Container],
    *,
    z_cavity_bottom: Sequence[float],
    z_top: Sequence[float],
    search_speed: float,
    approach_speed: float,
    sensitivity: Optional[int],
  ) -> List[float]:
    """Search for the liquid in the batch's containers, as `_probe_batch_liquid_heights`.

    Down to `search_limit_below_cavity_bottom` under the modelled cavity bottom. With volume
    tracking on, each container's tracker takes the measured volume, warning when it is 20 % off;
    a surface under the model is warned of and books nothing. The tips stay at the surfaces found.

    Args:
      batch: the channels and which container each has, by job index.
      containers: per job.
      z_cavity_bottom: per job, the modelled cavity bottom, on the deck in mm.
      z_top: per job, on the deck in mm; the search starts `well_search_start_clearance` above a
        well's, `search_start_clearance` above any other's.
      search_speed: in mm/s.
      approach_speed: down to the starts, in mm/s.
      sensitivity: cLLD sensitivity. `default_clld_sensitivity` when None.

    Returns:
      The tip bottom height of each surface found, on the deck in mm, in the batch's job order.

    Raises:
      RuntimeError: No liquid found.
    """
    clearances = [
      self.well_search_start_clearance if isinstance(c, Well) else self.search_start_clearance
      for c in containers
    ]
    ends = list(z_cavity_bottom)
    for channel, job in zip(batch.channels, batch.indices):
      ends[job] = self._get_liquid_search_end(channel, z_cavity_bottom[job])
    found = await self._probe_batch_liquid_heights(
      batch,
      containers,
      z_cavity_bottom=ends,
      z_start=[round(top + clearance, 2) for top, clearance in zip(z_top, clearances)],
      lld_modes=[self.LLDMode.CAPACITIVE] * len(containers),
      search_speed=search_speed,
      n_replicates=1,
      approach_speed=approach_speed,
      sensitivity=sensitivity,
    )
    tracking = does_volume_tracking()
    surfaces = []
    for channel, job in zip(batch.channels, batch.indices):
      height = found[job][0]
      if height is None:
        raise RuntimeError(f"channel {channel} found no liquid in {containers[job].name}")
      surfaces.append(height)
      container = containers[job]
      above_bottom = round(height - z_cavity_bottom[job], 2)
      if above_bottom < 0:
        # The plate sits lower than the model: the floor sent follows the surface found.
        logger.warning(
          "channel %d found the liquid of %s %.2f mm below its modelled cavity bottom; the floor "
          "sent is the surface found",
          channel,
          container.name,
          -above_bottom,
        )
        continue
      try:
        measured = container.compute_volume_from_height(above_bottom)
      except ValueError:
        # A plate seated off the model, or a fill past the data: the surface found still counts.
        logger.warning(
          "channel %d found the liquid of %s %.2f mm above its modelled cavity bottom, outside "
          "its height-volume data; the model keeps %.1f uL",
          channel,
          container.name,
          above_bottom,
          container.tracker.get_used_volume(),
        )
        continue
      if tracking:
        expected = container.tracker.get_used_volume()
        if abs(measured - expected) > 0.2 * expected:
          logger.warning(
            "channel %d measured %.1f uL in %s where the model had %.1f uL",
            channel,
            measured,
            container.name,
            expected,
          )
        container.tracker.set_volume(measured)
    return surfaces

  def _get_lld_modes(
    self,
    containers: Sequence[Container],
    lld_mode: Union[Pipettes.LLDMode, Sequence[Pipettes.LLDMode], None],
    auto_surface_following: bool,
    surface_following_distances: Optional[Sequence[float]],
    liquid_heights: Optional[Sequence[Optional[float]]],
    mixes: Optional[Sequence[Optional[Mix]]],
  ) -> List[Pipettes.LLDMode]:
    """Each container's LLD mode: CAPACITIVE when None under auto surface following, else OFF.

    Args:
      containers: per job.
      lld_mode: one for all, one per job, or None.
      auto_surface_following: whether the tips follow the containers' profiles.
      surface_following_distances: per job, or None.
      liquid_heights: per job, or None.
      mixes: per job, or None.

    Raises:
      ValueError: If a mode is not an `LLDMode`, the list is not one per container, a pressure
        mode is mixed with another mode, auto surface following is given beside a distance or runs
        under OFF without a liquid height, or a mix asks for it: the Prep's mix follows no surface.
    """
    n = len(containers)
    if lld_mode is None:
      lld_mode = self.LLDMode.CAPACITIVE if auto_surface_following else self.LLDMode.OFF
    if isinstance(lld_mode, self.LLDMode):
      modes = [lld_mode] * n
    else:
      if isinstance(lld_mode, str) or not isinstance(lld_mode, Sequence):
        raise ValueError(f"lld_mode must be an LLDMode or one per container, is {lld_mode!r}")
      modes = list(lld_mode)
      if len(modes) != n:
        raise ValueError(f"{len(modes)} lld modes for {n} containers")
      for mode in modes:
        if not isinstance(mode, self.LLDMode):
          raise ValueError(f"lld_mode entries must be LLDMode, got {mode!r}")
      pressure = {self.LLDMode.PRESSURE, self.LLDMode.DUAL}
      if len(set(modes)) > 1 and pressure & set(modes):
        raise ValueError(f"a pressure LLD mode cannot be mixed with another in one call: {modes}")
    if auto_surface_following and any(d != 0.0 for d in surface_following_distances or []):
      raise ValueError(
        "auto_surface_following beside surface_following_distances: give one of them"
      )
    heights = list(liquid_heights) if liquid_heights is not None else [None] * n
    mixed = list(mixes) if mixes is not None else [None] * n
    mixing = [m is not None and m.auto_surface_following for m in mixed]
    if any(mixing):
      raise ValueError(
        "the Prep's mix follows no surface; give pre_mixes no auto_surface_following"
      )
    bare = [
      containers[job].name
      for job in range(n)
      if auto_surface_following and modes[job] == self.LLDMode.OFF and heights[job] is None
    ]
    if bare:
      raise ValueError(
        f"auto_surface_following under lld_mode OFF needs a liquid_height to follow from: {bare}"
      )
    return modes

  def _check_searches(
    self,
    containers: Sequence[Container],
    liquid_heights: Optional[Sequence[Optional[float]]],
    modes: Sequence[Pipettes.LLDMode],
  ) -> None:
    """Refuse a liquid height beside an LLD mode, and a search whose find cannot become a volume.

    Args:
      containers: per job.
      liquid_heights: as the caller gave them.
      modes: per job.

    Raises:
      ValueError: A height given beside a mode other than OFF.
      RuntimeError: A CAPACITIVE container without height-volume functions.
    """
    told = [
      containers[job].name
      for job, mode in enumerate(modes)
      if mode != self.LLDMode.OFF and liquid_heights is not None and liquid_heights[job] is not None
    ]
    if told:
      raise ValueError(
        f"liquid_heights given for {told}, whose LLD mode finds the surface or the floor itself; "
        "give None there"
      )
    lacking = [
      container.name
      for container, mode in zip(containers, modes)
      if mode == self.LLDMode.CAPACITIVE
      and not container.supports_compute_height_volume_functions()
    ]
    if lacking:
      raise RuntimeError(
        f"{lacking} have no height-volume functions, so what a search finds in them cannot become "
        "a volume. Generate a height_volume_data dictionary for each and consider contributing "
        "it back to PyLabRobot :)"
      )

  async def aspirate(
    self,
    containers: Sequence[Container],
    volumes: Optional[Sequence[float]] = None,
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Union[Pipettes.LLDMode, Sequence[Pipettes.LLDMode], None] = None,
    flow_rates: Optional[Sequence[Optional[float]]] = None,
    *,
    hamilton_liquid_classes: Optional[Sequence[HamiltonLiquidClass]] = None,
    jet: Optional[Sequence[bool]] = None,
    blow_out: Optional[Sequence[bool]] = None,
    piston_volumes: Optional[Sequence[float]] = None,
    search_speed: float = 10.0,
    approach_speed: float = 125.0,
    blow_out_air_volumes: Optional[Sequence[Optional[float]]] = None,
    immersion_depths: Optional[Sequence[float]] = None,
    minimum_allowed_z_positions_during: Optional[Sequence[float]] = None,
    pre_wetting_volumes: Optional[Sequence[float]] = None,
    pre_mixes: Optional[Sequence[Optional[Mix]]] = None,
    mix_positions_from_liquid_surface: Optional[Sequence[float]] = None,
    surface_following_distances: Optional[Sequence[float]] = None,
    auto_surface_following: bool = False,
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
    tadm_storage_level: Optional[Literal["errors_only", "all"]] = None,
    clld_sensitivity: Optional[int] = None,
    z_air: Optional[List[float]] = None,
    tadm: Optional[PrepCmd.TadmParameters] = None,
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]] = None,
    command_version: Optional[Literal["v1", "v2"]] = None,
  ) -> None:
    """Draw liquid from each container with a channel's tip, one command per batch.

    One channel per container. Containers within `x_grouping_tolerance` of one X share a batch;
    the channels go to each batch in ascending X, and its volumes are booked when it aspirates.
    The firmware never searches: CAPACITIVE searches first, as `probe_liquid_heights`, draws at
    the surface found without LLD, sets the tracker to the measured volume, warning when it is
    20 % off, and refuses a container without liquid; ZTOUCH touches the floor first, as
    `_probe_batch_floors`, draws `ztouch_aspirate_height_above_bottom` above it without LLD,
    and refuses a container whose floor is not met; PRESSURE and DUAL refuse. A draw past what a
    container holds goes ahead and takes air, with a warning, an info line under ZTOUCH, where
    emptying is the point.

    Args:
      containers: one per channel used, at most as many as there are channels.
      volumes: how much liquid to take from each container, in uL, corrected by the liquid class.
        One of this and `piston_volumes`.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None.
      offsets: added to where each channel goes in its container, in mm. The z shifts
        the heights. Channels sharing a container spread across it in Y when None.
      liquid_heights: where the liquid stands above each cavity bottom, in mm. None takes it from
        the tracked volume. Refused beside an LLD mode, whose search finds the surface.
      lld_mode: how the liquid, or under ZTOUCH the floor, is found, one for all or one per
        container. OFF goes to the height given. OFF when None; CAPACITIVE under
        `auto_surface_following`.
      flow_rates: in uL/s, per container. The liquid class's, else 100.0, when None.
      hamilton_liquid_classes: the class for each container's volume. Looked up for the
        channel's tip, water, `jet` and `blow_out` when None.
      jet: whether the later dispense is a jet, for the lookup only. False when None.
      blow_out: whether the later dispense blows out, for the lookup only. False when None.
      piston_volumes: how much each piston draws, in uL, per container, as given, with no liquid
        class. One of this and `volumes`.
      search_speed: of the driver's own search, liquid or floor, in mm/s.
      approach_speed: down to that search's start, in mm/s: `well_search_start_clearance` over a
        well's top or `search_start_clearance` over any other's for the liquid, the top for the
        floor.
      blow_out_air_volumes: air drawn before the liquid, in uL, per container. The liquid
        class's, else 0.0, when None.
      immersion_depths: how far into the liquid each tip goes, in mm; negative is out of it. 0.0
        when None.
      minimum_allowed_z_positions_during: how low each tip bottom may go, in mm, per container.
        The cavity bottom when None; under ZTOUCH the floor touched.
      pre_wetting_volumes: drawn and returned first, in uL, per container. The liquid class's
        over-aspirate volume, else 0.0, when None.
      pre_mixes: a `Mix` per container, mixed before the draw, None for no mixing. Its
        `surface_following_distance` is not sent; its auto surface following is refused.
      mix_positions_from_liquid_surface: mixing depth under the aspirate height, in mm, per
        container. 0.0 when None.
      surface_following_distances: how far each tip follows the sinking surface, in mm, per
        container: its profile scaled to that. 0.0 when None: no following.
      auto_surface_following: follow each container's profile as it is, from the surface found or
        the one at `liquid_heights` under OFF. Refused beside a distance.
      settling_times: how long the tip waits in the liquid, in s, per container. The liquid
        class's, else 1.0, when None.
      swap_speeds: how fast the tip leaves the liquid, in mm/s, per container. The liquid
        class's, else 10.0, when None.
      clot_detection_heights: how far a clot may hold each tip back, in mm, per container. The
        liquid class's, else 0.0, when None; only 0.0 until the check is verified on the device.
      pull_out_distances_transport_air: rise from the aspirate height before drawing transport
        air, in mm, per container. 10.0 when None; refused beside `z_air`.
      transport_air_volumes: air drawn after the liquid, in uL, per container. The liquid
        class's, else 0.0, when None.
      limit_curve_indices: TADM limit curve, 0 for none, per container. Only 0 until TADM is
        verified on the device.
      minimum_traverse_height_start: the height every low channel's tip bottom is raised to before
        the first batch, in mm. Z safety when None.
      minimum_traverse_height_during: each tip bottom's height at the end of every batch but the
        last, in mm. The traverse height less each tip's overhang when None, then Z safety.
      minimum_traverse_height_end: the tip bottom height every tip is left at, in mm. The
        traverse height less each tip's overhang when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.
      tadm_storage_level: which TADM curves the channel keeps. None records none; only None until
        TADM is verified on the device.
      clld_sensitivity: the capacitive search's sensitivity. `default_clld_sensitivity` when None.
      z_air: the tip bottom height to draw transport air at, in mm, in place of the pull-out
        distance. The aspirate height plus the pull-out distance when None.
      tadm: TADM settings; given, the aspiration is monitored.
      container_segments: each container's cross-sections, sent as they are, per container. None
        builds them from each container's profile.
      command_version: "v1" or "v2" aspirate commands. What the firmware supports when None.

    Raises:
      ValueError: If an argument is out of range, the lists do not match, a channel repeats, there
        are more containers than channels, both or neither of `volumes` and `piston_volumes` are
        given, a class is given with `piston_volumes`, no class is known for a channel's tip, a
        mode is not an `LLDMode`, a liquid height is given beside an LLD mode, a limit curve or a
        TADM storage level is given, auto surface following is given beside a distance or under
        OFF without a liquid height, or a pre-mix asks for auto surface following.
      RuntimeError: If a channel used carries no tip, nothing knows where a container's liquid
        stands: no height given, volume tracking off, no LLD; a CAPACITIVE container has no
        height-volume functions, no liquid is found where a channel searched, or no floor is met
        where a channel touched.
      TooLittleVolumeError: If a tip has less room than it is to take.
      NotImplementedError: If a mode is PRESSURE or DUAL.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    containers = list(containers)
    n = len(containers)
    use_channels = use_channels if use_channels is not None else list(range(n))
    check_volume_arguments(volumes, piston_volumes, hamilton_liquid_classes, "drawn")
    if not containers:
      raise ValueError("no containers to aspirate from")
    if n > self.num_channels:
      raise ValueError(f"{n} containers for {self.num_channels} channels, one channel each")
    if len(use_channels) != n or len(set(use_channels)) != n:
      raise ValueError(f"use_channels must name one distinct channel per container: {use_channels}")
    per_container: Dict[str, Optional[Sequence[Any]]] = {
      "volumes": volumes,
      "piston_volumes": piston_volumes,
      "offsets": offsets,
      "liquid_heights": liquid_heights,
      "flow_rates": flow_rates,
      "hamilton_liquid_classes": hamilton_liquid_classes,
      "jet": jet,
      "blow_out": blow_out,
      "immersion_depths": immersion_depths,
      "blow_out_air_volumes": blow_out_air_volumes,
      "pre_wetting_volumes": pre_wetting_volumes,
      "clot_detection_heights": clot_detection_heights,
      "limit_curve_indices": limit_curve_indices,
      "minimum_allowed_z_positions_during": minimum_allowed_z_positions_during,
      "pre_mixes": pre_mixes,
      "mix_positions_from_liquid_surface": mix_positions_from_liquid_surface,
      "settling_times": settling_times,
      "swap_speeds": swap_speeds,
      "pull_out_distances_transport_air": pull_out_distances_transport_air,
      "transport_air_volumes": transport_air_volumes,
      "z_air": z_air,
      "container_segments": container_segments,
      "surface_following_distances": surface_following_distances,
    }
    for name, values in per_container.items():
      if values is not None and len(values) != n:
        raise ValueError(f"{name} length must match containers ({n})")
    if z_air is not None and pull_out_distances_transport_air is not None:
      raise ValueError("give one of z_air and pull_out_distances_transport_air")
    if any(index != 0 for index in limit_curve_indices or []) or tadm_storage_level is not None:
      raise ValueError(
        "TADM is not verified on the Prep yet; give limit curve 0 and no storage level"
      )
    liquid, drawn, classes = get_volumes_and_classes(
      containers,
      use_channels,
      self._require_mounted_tips(use_channels),
      volumes,
      piston_volumes,
      hamilton_liquid_classes,
      [False] * n if jet is None else list(jet),
      [False] * n if blow_out is None else list(blow_out),
      lookup=self._driver.liquid_class_lookup,
    )

    def by_class(name: str, given: Optional[Sequence[Any]]) -> Optional[List[Any]]:
      """What is given, else what the liquid classes say, else None: the batch's own default."""
      return from_class(name, given, n, classes, ASPIRATE_CLASS_ATTRIBUTES)

    flow_rates = by_class("flow_rates", flow_rates)
    blow_out_air_volumes = by_class("blow_out_air_volumes", blow_out_air_volumes)
    settling_times = by_class("settling_times", settling_times)
    swap_speeds = by_class("swap_speeds", swap_speeds)
    transport_air_volumes = by_class("transport_air_volumes", transport_air_volumes)
    pre_wetting_volumes = by_class("pre_wetting_volumes", pre_wetting_volumes)
    clot_detection_heights = by_class("clot_detection_heights", clot_detection_heights)
    modes = self._get_lld_modes(
      containers,
      lld_mode,
      auto_surface_following,
      surface_following_distances,
      liquid_heights,
      pre_mixes,
    )
    # None sends each container's profile as it is, which the firmware follows by its own.
    following: List[Optional[float]] = (
      [None] * n if auto_surface_following else list(surface_following_distances or [0.0] * n)
    )
    pressure = [m.name for m in modes if m in (self.LLDMode.PRESSURE, self.LLDMode.DUAL)]
    if pressure:
      raise NotImplementedError(
        f"{pressure[0]} LLD is not supported on the Prep: its pressure search has not detected "
        "liquid, and a missed search keeps drawing. Use CAPACITIVE or ZTOUCH."
      )
    touched = [j for j in range(n) if modes[j] == self.LLDMode.ZTOUCH]
    offsets = (
      offsets if offsets is not None else self._get_resource_offsets(containers, use_channels)
    )
    deck = self._require_deck()
    z_cavity_bottom = [
      round(c.get_location_wrt(deck, "c", "c", "cavity_bottom").z + o.z, 2)
      for c, o in zip(containers, offsets)
    ]
    z_top = [
      round(c.get_location_wrt(deck, "c", "c", "t").z + o.z, 2) for c, o in zip(containers, offsets)
    ]
    self._check_searches(containers, liquid_heights, modes)
    if touched:
      self._check_ztouch(
        containers,
        use_channels,
        touched,
        z_cavity_bottom,
        search_speed=search_speed,
        approach_speed=approach_speed,
      )
      logger.warning(
        "channels %s aspirate on Z touch: from the floor of %s, air where no liquid is",
        sorted({use_channels[job] for job in touched}),
        [containers[job].name for job in touched],
      )
    # One command carries one LLD category, so each mode is planned on its own.
    groups = [[job for job in range(n) if modes[job] == mode] for mode in dict.fromkeys(modes)]
    batches: List[ChannelBatch] = []
    for group in groups:
      _, planned = self._plan_batched(
        deck,
        [containers[job] for job in group],
        [use_channels[job] for job in group],
        [offsets[job] for job in group],
        x_grouping_tolerance,
        minimum_traverse_height_end,
      )
      batches.extend(replace(b, indices=[group[job] for job in b.indices]) for b in planned)
    batches.sort(key=lambda b: b.x_position)

    def pick(values: Optional[Sequence[_T]], batch: ChannelBatch) -> Optional[List[_T]]:
      """The batch's entries of a per-container list, None when it is None."""
      return None if values is None else [values[job] for job in batch.indices]

    async def aspirate_batch(batch: ChannelBatch, check_only: bool = False) -> List[float]:
      """Aspirate the batch's containers in one command; the last leaves the tips at the end."""
      last = batch is batches[-1]
      batch_modes = [modes[job] for job in batch.indices]
      heights_z: Optional[List[float]] = None
      lowest = pick(minimum_allowed_z_positions_during, batch)
      on_ztouch = batch_modes[0] == self.LLDMode.ZTOUCH
      on_search = batch_modes[0] == self.LLDMode.CAPACITIVE
      if on_search:
        # The draw goes without LLD, at the surface found; the check before any motion has the
        # modelled bottom.
        heights_z = (
          [z_cavity_bottom[job] for job in batch.indices]
          if check_only
          else await self._search_liquid_of_batch(
            batch,
            containers,
            z_cavity_bottom=z_cavity_bottom,
            z_top=z_top,
            search_speed=search_speed,
            approach_speed=approach_speed,
            sensitivity=clld_sensitivity,
          )
        )
        # A surface under the modelled bottom lowers the floor sent, or the tip would stop above it.
        if lowest is None and any(z < z_cavity_bottom[j] for j, z in zip(batch.indices, heights_z)):
          lowest = [min(z_cavity_bottom[j], z) for j, z in zip(batch.indices, heights_z)]
        batch_modes = [self.LLDMode.OFF] * len(batch.indices)
      if on_ztouch:
        # The draw goes without LLD, off the floor touched so it does not press on it; the check
        # before any motion has the modelled floor.
        floors = (
          [z_cavity_bottom[job] for job in batch.indices]
          if check_only
          else await self._touch_floors_of_batch(
            batch,
            containers,
            z_cavity_bottom=z_cavity_bottom,
            z_top=z_top,
            search_speed=search_speed,
            approach_speed=approach_speed,
          )
        )
        heights_z = [round(f + self.ztouch_aspirate_height_above_bottom, 2) for f in floors]
        lowest = heights_z if lowest is None else lowest
        batch_modes = [self.LLDMode.OFF] * len(batch.indices)
      return await self._aspirate_batch(
        batch.x_position,
        [containers[job] for job in batch.indices],
        [drawn[job] for job in batch.indices],
        batch.channels,
        [offsets[job] for job in batch.indices],
        pick(liquid_heights, batch),
        batch_modes[0],
        pick(flow_rates, batch),
        liquid=[liquid[job] for job in batch.indices],
        clld_sensitivity=clld_sensitivity,
        immersion_depths=pick(immersion_depths, batch),
        blow_out_air_volumes=pick(blow_out_air_volumes, batch),
        pre_wetting_volumes=pick(pre_wetting_volumes, batch),
        clot_detection_heights=pick(clot_detection_heights, batch),
        z_fluid=heights_z,
        minimum_allowed_z_positions_during=lowest,
        pre_mixes=pick(pre_mixes, batch),
        mix_positions_from_liquid_surface=pick(mix_positions_from_liquid_surface, batch),
        settling_times=pick(settling_times, batch),
        swap_speeds=pick(swap_speeds, batch),
        pull_out_distances_transport_air=pick(pull_out_distances_transport_air, batch),
        transport_air_volumes=pick(transport_air_volumes, batch),
        z_air=pick(z_air, batch),
        minimum_traverse_height_end=(
          minimum_traverse_height_end if last else minimum_traverse_height_during
        ),
        tadm=tadm,
        container_segments=pick(container_segments, batch),
        surface_following_distances=pick(following, batch),
        command_version=command_version,
        check_only=check_only,
        floor_touched=on_ztouch,
        surface_found=on_search,
      )

    # Every refusal the model can decide comes before the first command.
    taken = [0.0] * n
    for batch in batches:
      for job, volume in zip(batch.indices, await aspirate_batch(batch, check_only=True)):
        taken[job] = volume
    self._check_tips_have_room(self._require_mounted_tips(use_channels), taken)
    await self._check_tips_and_raise(use_channels, minimum_traverse_height_start)
    await self._execute_batched(aspirate_batch, batches, minimum_traverse_height_during)

  async def _dispense_batch(
    self,
    x_position: float,
    containers: List[Container],
    pushed: List[float],
    use_channels: List[int],
    resource_offsets: List[Coordinate],
    liquid_heights: Optional[List[Optional[float]]],
    lld_mode: Optional[Pipettes.LLDMode],
    flow_rates: Optional[List[Optional[float]]],
    *,
    liquid: List[float],
    immersion_depths: Optional[List[float]],
    minimum_allowed_z_positions_during: Optional[List[float]],
    transport_air_volumes: Optional[List[float]],
    cut_off_speeds: Optional[List[float]],
    stop_back_volumes: Optional[List[float]],
    blow_out_air_volumes: Optional[List[Optional[float]]],
    settling_times: Optional[List[float]],
    swap_speeds: Optional[List[float]],
    pull_out_distances_transport_air: Optional[List[float]],
    minimum_traverse_height_end: Optional[float],
    clld_sensitivity: Optional[int],
    z_fluid: Optional[List[float]],
    z_air: Optional[List[float]],
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]],
    surface_following_distances: List[Optional[float]],
    command_version: Optional[Literal["v1", "v2"]],
    check_only: bool,
  ) -> List[float]:
    """Dispense one batch in one command, the channels already over it; book and settle volumes.

    A tip holding less than asked gives what it holds, the rest is air, with a warning.

    Every other argument is `dispense`'s, one entry per container of the batch where per container.

    Args:
      x_position: the batch's X, sent for every channel, in mm.
      pushed: the piston volumes, per container, in uL.
      liquid: the liquid each gives, per container, in uL: what is booked.
      resource_offsets: as `dispense` resolved them.
      z_fluid: the tip bottom height to dispense at, in mm, per container: above the floor
        touched under ZTOUCH, the surface found under CAPACITIVE. From the liquid heights when
        None.
      minimum_traverse_height_end: the tip bottom height every tip is left at, in mm.
      surface_following_distances: per container, how far the tip rises with the surface, in mm:
        None follows the profile as it is; 0 does not follow.
      check_only: refuse what would be refused; nothing is booked or sent.

    Returns:
      The liquid volume each channel gives, in uL.
    """
    ops = self._build_transfers(
      containers,
      pushed,
      use_channels,
      offsets=resource_offsets,
      liquid_height=liquid_heights,
      flow_rates=flow_rates,
      blow_out_air_volume=blow_out_air_volumes,
    )
    ctx = self._resolve_channel_context(
      ops,
      use_channels,
      z_fluid=z_fluid,
      z_air=z_air,
      z_minimum=minimum_allowed_z_positions_during,
    )
    deck = self._require_deck()
    bottoms = [op.resource.get_location_wrt(deck, "c", "c", "cavity_bottom").z for op in ops]
    # A surface raised by d from h is the one a draw of the same volume lowers from h + d.
    segments = [
      container_segments[i]
      if container_segments is not None
      else _get_container_segments(
        op.resource,
        liquid_height=ctx.z_fluid[i] - bottoms[i] + (surface_following_distances[i] or 0.0),
        piston_volume=ctx.volumes[i],
        surface_following_distance=surface_following_distances[i],
        profile_start=ctx.z_minimum[i] - bottoms[i],
      )
      for i, op in enumerate(ops)
    ]
    locations = [
      Coordinate(
        x_position,
        op.resource.get_location_wrt(deck, "c", "c", "cavity_bottom").y + op.offset.y,
        ctx.z_fluid[i],
      )
      for i, op in enumerate(ops)
    ]

    async def dispense_in_one_move(check_only: bool) -> None:
      """Dispense every channel in one command, or only refuse what it would refuse."""
      await self._dispense_in_one_move(
        use_channels,
        locations,
        [g.top_of_well for g in ctx.well_geometry],
        ctx.z_minimum,
        ctx.volumes,
        # Without segments the firmware follows tube_radius, and 0 does not follow
        tube_radii=[
          0.0 if d == 0 else _effective_radius(op.resource)
          for d, op in zip(surface_following_distances, ops)
        ],
        lld_mode=lld_mode,
        clld_sensitivity=clld_sensitivity,
        immersion_depths=immersion_depths,
        flow_rates=[op.flow_rate if op.flow_rate is not None else 120.0 for op in ops],
        cut_off_speeds=cut_off_speeds,
        stop_back_volumes=stop_back_volumes,
        settling_times=settling_times,
        swap_speeds=swap_speeds,
        pull_out_distances_transport_air=pull_out_distances_transport_air,
        transport_air_volumes=transport_air_volumes,
        minimum_traverse_height_end=minimum_traverse_height_end,
        z_air=z_air,
        container_segments=segments,
        command_version=command_version,
        check_only=check_only,
      )

    await dispense_in_one_move(check_only=True)
    if check_only:
      return liquid
    booked = list(liquid)
    if does_volume_tracking():
      for i, (ch, op) in enumerate(zip(use_channels, ops)):
        held = op.tip.tracker.get_used_volume()
        if not op.tip.tracker.is_disabled and held < liquid[i]:
          booked[i] = max(held, 0.0)
          logger.warning(
            "channel %d dispenses %.1f uL into %s from a tip holding %.1f uL; the rest is air",
            ch,
            liquid[i],
            op.resource.name,
            held,
          )
    volume_intents = [
      VolumeTransferIntent(
        channel=ch,
        container=op.resource,
        tip=op.tip,
        volume_ul=booked[i],
        direction="dispense",
      )
      for i, (ch, op) in enumerate(zip(use_channels, ops))
    ]
    queue_volume_transfers(volume_intents)

    dispensed = {ch: False for ch in use_channels}
    try:
      await dispense_in_one_move(check_only=False)
      dispensed = all_channels_succeeded(use_channels)
    except ChannelizedError as e:
      # It can fail on some channels and not others, and the device says which.
      dispensed = successes_from_failed_channels(use_channels, e.errors)
      raise
    finally:
      # What each channel put down is what the well now holds, and its tip no longer does
      finalize_volume_ops(volume_intents, dispensed)
    return liquid

  def _check_containers_have_room(
    self, containers: Sequence[Container], volumes: Sequence[float]
  ) -> None:
    """Refuse more than a container has room for over all its jobs.

    Args:
      containers: per job.
      volumes: the liquid volume each job gives, in uL.

    Raises:
      TooLittleVolumeError: If a container has less room than all its jobs give.
    """
    if not does_volume_tracking():
      return
    asked: Dict[int, float] = {}
    for container, volume in zip(containers, volumes):
      asked[id(container)] = asked.get(id(container), 0.0) + volume
    for container in {id(c): c for c in containers}.values():
      room = container.tracker.get_free_volume()
      if not container.tracker.is_disabled and asked[id(container)] - room > 1e-6:
        raise TooLittleVolumeError(
          f"{container.name} has room for {room} uL, {asked[id(container)]} uL asked to go in"
        )

  async def dispense(
    self,
    containers: Sequence[Container],
    volumes: Optional[Sequence[float]] = None,
    use_channels: Optional[List[int]] = None,
    offsets: Optional[List[Coordinate]] = None,
    liquid_heights: Optional[Sequence[Optional[float]]] = None,
    lld_mode: Union[Pipettes.LLDMode, Sequence[Pipettes.LLDMode], None] = None,
    flow_rates: Optional[Sequence[Optional[float]]] = None,
    *,
    hamilton_liquid_classes: Optional[Sequence[HamiltonLiquidClass]] = None,
    jet: Optional[Sequence[bool]] = None,
    blow_out: Optional[Sequence[bool]] = None,
    piston_volumes: Optional[Sequence[float]] = None,
    search_speed: float = 10.0,
    approach_speed: float = 125.0,
    side_touch_off_distance: float = 0.0,
    immersion_depths: Optional[Sequence[float]] = None,
    minimum_allowed_z_positions_during: Optional[Sequence[float]] = None,
    transport_air_volumes: Optional[Sequence[float]] = None,
    cut_off_speeds: Optional[Sequence[float]] = None,
    stop_back_volumes: Optional[Sequence[float]] = None,
    surface_following_distances: Optional[Sequence[float]] = None,
    auto_surface_following: bool = False,
    blow_out_air_volumes: Optional[Sequence[Optional[float]]] = None,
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
    clld_sensitivity: Optional[int] = None,
    z_air: Optional[List[float]] = None,
    container_segments: Optional[List[List[PrepCmd.SegmentDescriptor]]] = None,
    command_version: Optional[Literal["v1", "v2"]] = None,
  ) -> None:
    """Push liquid into each container from a channel's tip, one command per batch.

    Batched as `aspirate`: one channel per container, containers within `x_grouping_tolerance` of
    one X share a batch, the channels go to each batch in ascending X, and its volumes are booked
    when it dispenses. Every refusal the model can decide comes before the first move.
    The firmware never searches: CAPACITIVE searches first, as `probe_liquid_heights`, dispenses
    at the surface found without LLD, sets the tracker to the measured volume, warning when it is
    20 % off, and refuses a container without liquid; ZTOUCH touches the floor first, as
    `_probe_batch_floors`, and dispenses `ztouch_dispense_height_above_bottom` above it without
    LLD. A dispense past what a tip holds goes ahead and pushes air, with a warning.

    Args:
      containers: one per channel used, at most as many as there are channels.
      volumes: how much liquid to put in each container, in uL, corrected by the liquid class.
        One of this and `piston_volumes`.
      use_channels: which channels, 0-indexed from the back. The first len(containers) when None.
      offsets: added to where each channel goes in its container, in mm. The z shifts
        the heights. Channels sharing a container spread across it in Y when None.
      liquid_heights: where the liquid stands above each cavity bottom, in mm. 0 when None.
        Refused beside an LLD mode, whose search finds the surface.
      lld_mode: how the liquid, or under ZTOUCH the floor, is found, one for all or one per
        container: OFF, CAPACITIVE or ZTOUCH. OFF goes to the height given. OFF when None;
        CAPACITIVE under `auto_surface_following`.
      flow_rates: in uL/s, per container. The liquid class's, else 120.0, when None.
      hamilton_liquid_classes: the class for each container's volume. Looked up for the
        channel's tip, water, `jet` and `blow_out` when None.
      jet: whether each dispense is a jet, for the lookup only: the Prep sends no dispensing mode.
        False when None.
      blow_out: whether each dispense blows out, for the lookup only. False when None.
      piston_volumes: how much each piston pushes out, in uL, per container, as given, with no
        liquid class. One of this and `volumes`.
      search_speed: of the driver's own search, liquid or floor, in mm/s.
      approach_speed: down to that search's start, in mm/s: `well_search_start_clearance` over a
        well's top or `search_start_clearance` over any other's for the liquid, the top for the
        floor.
      side_touch_off_distance: sideways move against the wall to shed the drop, in mm. Only 0: the
        Prep has none.
      immersion_depths: how far into the liquid each tip goes, in mm; negative is out of it. 0.0
        when None.
      minimum_allowed_z_positions_during: how low each tip bottom may go, in mm, per container.
        The cavity bottom when None; under ZTOUCH the floor touched.
      transport_air_volumes: the firmware's transport air volume, in uL, per container. The
        liquid class's, else 0.0, when None.
      cut_off_speeds: the firmware's cutoff speed, per container. The liquid class's stop flow
        rate, else 5.0, when None.
      stop_back_volumes: the firmware's stop-back volume, in uL, per container. The liquid
        class's, else 0.0, when None.
      surface_following_distances: how far each tip follows the rising surface, in mm, per
        container: its profile scaled to that. 0.0 when None: no following.
      auto_surface_following: follow each container's profile as it is, from the surface found or
        the one at `liquid_heights` under OFF. Refused beside a distance. An empty container has
        no surface to find: give OFF and `liquid_heights` there.
      blow_out_air_volumes: None or 0 per container: the dispense sends out all the tip holds.
      post_mixes: a `Mix` per container, mixed after the dispense, None for no mixing. Only None
        until post-mixing is verified on the device.
      mix_positions_from_liquid_surface: mixing depth under the surface, in mm, per container. 0.0
        when None; only 0.0 until post-mixing is verified on the device.
      settling_times: how long the tip waits in the liquid, in s, per container. The liquid
        class's, else 0.0, when None.
      swap_speeds: how fast the tip leaves the liquid, in mm/s, per container. The liquid
        class's, else 10.0, when None.
      pull_out_distances_transport_air: rise from the dispense height where the slow exit ends,
        in mm, per container. 10.0 when None; refused beside `z_air`.
      limit_curve_indices: TADM limit curve, 0 for none, per container. Only 0 until TADM is
        verified on the device.
      minimum_traverse_height_start: the height every low channel's tip bottom is raised to before
        the first batch, in mm. Z safety when None.
      minimum_traverse_height_during: each tip bottom's height at the end of every batch but the
        last, in mm. The traverse height less each tip's overhang when None, then Z safety.
      minimum_traverse_height_end: the tip bottom height every tip is left at, in mm. The
        traverse height less each tip's overhang when None.
      x_grouping_tolerance: containers within this X distance share a batch, in mm.
        `default_x_grouping_tolerance` when None.
      resource_offsets: deprecated, use `offsets`.
      clld_sensitivity: the capacitive search's sensitivity. `default_clld_sensitivity` when None.
      z_air: the tip bottom height where each slow exit ends, in mm, in place of the pull-out
        distance. The dispense height plus the pull-out distance when None.
      container_segments: each container's cross-sections, sent as they are, per container. None
        sends none.
      command_version: "v1" or "v2" dispense commands. What the firmware supports when None.

    Raises:
      ValueError: If an argument is out of range, the lists do not match, a channel repeats, there
        are more containers than channels, the LLD mode is not OFF, CAPACITIVE or ZTOUCH, both or
        neither of `volumes` and `piston_volumes` are given, a class is given with
        `piston_volumes`, no class is known for a channel's tip, a flow rate is not above 0, a
        blow-out air volume is above 0, a liquid height is given beside an LLD mode, a floor search
        is out of reach, or auto surface following is given beside a distance or under OFF
        without a liquid height.
      RuntimeError: If a channel used carries no tip, a CAPACITIVE container has no height-volume
        functions, no liquid is found where a channel searched or a container has less room than
        measured, or no floor is met where a channel touched.
      TooLittleVolumeError: If a container has less room than it is to take.
    """
    if resource_offsets is not None:
      warnings.warn(
        "`resource_offsets` is deprecated, use `offsets`.", DeprecationWarning, stacklevel=2
      )
      if offsets is None:
        offsets = resource_offsets
    containers = list(containers)
    n = len(containers)
    use_channels = use_channels if use_channels is not None else list(range(n))
    check_volume_arguments(volumes, piston_volumes, hamilton_liquid_classes, "pushed out")
    if blow_out_air_volumes is not None and any(v for v in blow_out_air_volumes):
      raise ValueError(
        "the dispense sends out all the tip holds; set blow-out air on aspirate, "
        f"got blow_out_air_volumes={list(blow_out_air_volumes)}"
      )
    if not containers:
      raise ValueError("no containers to dispense into")
    if n > self.num_channels:
      raise ValueError(f"{n} containers for {self.num_channels} channels, one channel each")
    if len(use_channels) != n or len(set(use_channels)) != n:
      raise ValueError(f"use_channels must name one distinct channel per container: {use_channels}")
    per_container: Dict[str, Optional[Sequence[Any]]] = {
      "volumes": volumes,
      "piston_volumes": piston_volumes,
      "offsets": offsets,
      "liquid_heights": liquid_heights,
      "flow_rates": flow_rates,
      "hamilton_liquid_classes": hamilton_liquid_classes,
      "jet": jet,
      "blow_out": blow_out,
      "immersion_depths": immersion_depths,
      "minimum_allowed_z_positions_during": minimum_allowed_z_positions_during,
      "transport_air_volumes": transport_air_volumes,
      "cut_off_speeds": cut_off_speeds,
      "stop_back_volumes": stop_back_volumes,
      "blow_out_air_volumes": blow_out_air_volumes,
      "post_mixes": post_mixes,
      "mix_positions_from_liquid_surface": mix_positions_from_liquid_surface,
      "settling_times": settling_times,
      "swap_speeds": swap_speeds,
      "pull_out_distances_transport_air": pull_out_distances_transport_air,
      "limit_curve_indices": limit_curve_indices,
      "z_air": z_air,
      "container_segments": container_segments,
      "surface_following_distances": surface_following_distances,
    }
    for name, values in per_container.items():
      if values is not None and len(values) != n:
        raise ValueError(f"{name} length must match containers ({n})")
    if z_air is not None and pull_out_distances_transport_air is not None:
      raise ValueError("give one of z_air and pull_out_distances_transport_air")
    if side_touch_off_distance != 0:
      raise ValueError(f"the Prep has no side touch-off; give 0, not {side_touch_off_distance}")
    if any(m is not None for m in post_mixes or []) or any(
      d != 0 for d in mix_positions_from_liquid_surface or []
    ):
      raise ValueError("post-mixing is not verified on the Prep yet; give no post_mixes")
    if any(index != 0 for index in limit_curve_indices or []):
      raise ValueError("TADM is not verified on the Prep yet; give limit curve 0")
    liquid, pushed, classes = get_volumes_and_classes(
      containers,
      use_channels,
      self._require_mounted_tips(use_channels),
      volumes,
      piston_volumes,
      hamilton_liquid_classes,
      [False] * n if jet is None else list(jet),
      [False] * n if blow_out is None else list(blow_out),
      lookup=self._driver.liquid_class_lookup,
    )

    def by_class(name: str, given: Optional[Sequence[Any]]) -> Optional[List[Any]]:
      """What is given, else what the liquid classes say, else None: the batch's own default."""
      return from_class(name, given, n, classes, DISPENSE_CLASS_ATTRIBUTES)

    flow_rates = by_class("flow_rates", flow_rates)
    transport_air_volumes = by_class("transport_air_volumes", transport_air_volumes)
    stop_back_volumes = by_class("stop_back_volumes", stop_back_volumes)
    settling_times = by_class("settling_times", settling_times)
    swap_speeds = by_class("swap_speeds", swap_speeds)
    if cut_off_speeds is None and classes is not None:
      cut_off_speeds = [hlc.dispense_stop_flow_rate for hlc in classes]
    modes = self._get_lld_modes(
      containers,
      lld_mode,
      auto_surface_following,
      surface_following_distances,
      liquid_heights,
      post_mixes,
    )
    # None sends each container's profile as it is, which the firmware follows by its own.
    following: List[Optional[float]] = (
      [None] * n if auto_surface_following else list(surface_following_distances or [0.0] * n)
    )
    touched = [j for j in range(n) if modes[j] == self.LLDMode.ZTOUCH]
    offsets = (
      offsets if offsets is not None else self._get_resource_offsets(containers, use_channels)
    )
    deck = self._require_deck()
    z_cavity_bottom = [
      round(c.get_location_wrt(deck, "c", "c", "cavity_bottom").z + o.z, 2)
      for c, o in zip(containers, offsets)
    ]
    z_top = [
      round(c.get_location_wrt(deck, "c", "c", "t").z + o.z, 2) for c, o in zip(containers, offsets)
    ]
    self._check_searches(containers, liquid_heights, modes)
    if touched:
      self._check_ztouch(
        containers,
        use_channels,
        touched,
        z_cavity_bottom,
        search_speed=search_speed,
        approach_speed=approach_speed,
      )
      logger.warning(
        "channels %s dispense on Z touch: onto the floor of %s",
        sorted({use_channels[job] for job in touched}),
        [containers[job].name for job in touched],
      )
    # One command carries one LLD category, so each mode is planned on its own.
    groups = [[job for job in range(n) if modes[job] == mode] for mode in dict.fromkeys(modes)]
    batches: List[ChannelBatch] = []
    for group in groups:
      _, planned = self._plan_batched(
        deck,
        [containers[job] for job in group],
        [use_channels[job] for job in group],
        [offsets[job] for job in group],
        x_grouping_tolerance,
        minimum_traverse_height_end,
      )
      batches.extend(replace(b, indices=[group[job] for job in b.indices]) for b in planned)
    batches.sort(key=lambda b: b.x_position)

    def pick(values: Optional[Sequence[_T]], batch: ChannelBatch) -> Optional[List[_T]]:
      """The batch's entries of a per-container list, None when it is None."""
      return None if values is None else [values[job] for job in batch.indices]

    async def dispense_batch(batch: ChannelBatch, check_only: bool = False) -> List[float]:
      """Dispense the batch's containers in one command; the last leaves the tips at the end."""
      last = batch is batches[-1]
      batch_modes = [modes[job] for job in batch.indices]
      heights_z: Optional[List[float]] = None
      lowest = pick(minimum_allowed_z_positions_during, batch)
      if batch_modes[0] == self.LLDMode.CAPACITIVE:
        # The dispense goes without LLD, at the surface found; the check before any motion has
        # the modelled bottom.
        heights_z = (
          [z_cavity_bottom[job] for job in batch.indices]
          if check_only
          else await self._search_liquid_of_batch(
            batch,
            containers,
            z_cavity_bottom=z_cavity_bottom,
            z_top=z_top,
            search_speed=search_speed,
            approach_speed=approach_speed,
            sensitivity=clld_sensitivity,
          )
        )
        # A surface under the modelled bottom lowers the floor sent, or the tip would stop above it.
        if lowest is None and any(z < z_cavity_bottom[j] for j, z in zip(batch.indices, heights_z)):
          lowest = [min(z_cavity_bottom[j], z) for j, z in zip(batch.indices, heights_z)]
        batch_modes = [self.LLDMode.OFF] * len(batch.indices)
        # The search may have found more liquid than the model had: the room is checked again.
        for channel, job in zip(batch.channels, batch.indices):
          room = containers[job].tracker.get_free_volume()
          if not check_only and does_volume_tracking() and given[job] > room + 1e-6:
            raise RuntimeError(
              f"{containers[job].name} has room for {room:.1f} uL as measured, not the "
              f"{given[job]:.1f} uL channel {channel} is to dispense"
            )
      if batch_modes[0] == self.LLDMode.ZTOUCH:
        # The dispense goes without LLD, off the floor touched so the orifice is not sealed on
        # it; the check before any motion has the modelled floor.
        floors = (
          [z_cavity_bottom[job] for job in batch.indices]
          if check_only
          else await self._touch_floors_of_batch(
            batch,
            containers,
            z_cavity_bottom=z_cavity_bottom,
            z_top=z_top,
            search_speed=search_speed,
            approach_speed=approach_speed,
          )
        )
        heights_z = [round(f + self.ztouch_dispense_height_above_bottom, 2) for f in floors]
        lowest = floors if lowest is None else lowest
        batch_modes = [self.LLDMode.OFF] * len(batch.indices)
      return await self._dispense_batch(
        batch.x_position,
        [containers[job] for job in batch.indices],
        [pushed[job] for job in batch.indices],
        batch.channels,
        [offsets[job] for job in batch.indices],
        pick(liquid_heights, batch),
        batch_modes[0],
        pick(flow_rates, batch),
        liquid=[liquid[job] for job in batch.indices],
        immersion_depths=pick(immersion_depths, batch),
        minimum_allowed_z_positions_during=lowest,
        transport_air_volumes=pick(transport_air_volumes, batch),
        cut_off_speeds=pick(cut_off_speeds, batch),
        stop_back_volumes=pick(stop_back_volumes, batch),
        blow_out_air_volumes=pick(blow_out_air_volumes, batch),
        settling_times=pick(settling_times, batch),
        swap_speeds=pick(swap_speeds, batch),
        pull_out_distances_transport_air=pick(pull_out_distances_transport_air, batch),
        minimum_traverse_height_end=(
          minimum_traverse_height_end if last else minimum_traverse_height_during
        ),
        clld_sensitivity=clld_sensitivity,
        z_fluid=heights_z,
        z_air=pick(z_air, batch),
        container_segments=pick(container_segments, batch),
        surface_following_distances=[following[job] for job in batch.indices],
        command_version=command_version,
        check_only=check_only,
      )

    # Every refusal the model can decide comes before the first command.
    given = [0.0] * n
    for batch in batches:
      for job, volume in zip(batch.indices, await dispense_batch(batch, check_only=True)):
        given[job] = volume
    self._check_containers_have_room(containers, given)
    await self._check_tips_and_raise(use_channels, minimum_traverse_height_start)
    await self._execute_batched(dispense_batch, batches, minimum_traverse_height_during)

  # ----------------------------------------
  # Auto-calibration (only for experienced users)
  # ----------------------------------------

  async def _probe_one_edge(
    self,
    channel_idx: int,
    x_start: float,
    ys: Dict[int, float],
    traverse_height: float,
    probing_height: float,
    n_replicates: int,
    search: Callable[[], Awaitable[Optional[float]]],
  ) -> List[Optional[float]]:
    """Approach one edge and search it `n_replicates` times, returning what each search found.

    Args:
      channel_idx: the probing channel.
      x_start: where the gantry stands for this edge, in mm.
      ys: where every channel stands for it: the probing one at the start of its search, the others
        clear of where that search ends.
      traverse_height: the height to travel at, in mm.
      probing_height: the height to search at, in mm.
      n_replicates: how many searches.
      search: the search itself.

    A search that detects nothing leaves the channel at the end of it, so the approach is made
    again before the next try.
    """

    async def approach() -> None:
      await self.move_to_xy_positions(x_start, ys, minimum_traverse_height_start=traverse_height)
      await self.move_tool_bottom_to_z_positions({channel_idx: probing_height})

    await approach()
    found: List[Optional[float]] = []
    for _ in range(n_replicates):
      surface = await search()
      found.append(surface)
      if surface is None:
        await approach()
    return found

  async def probe_edges_using_clld(
    self,
    channel_idx: int,
    target: Coordinate,
    n_replicates: int = 2,
    back_approach: float = 15.0,
    front_approach: float = 9.0,
    side_approach: float = 12.0,
    below_the_top: float = 1.0,
    between_edges: float = 20.0,
    search_speed: float = 5.0,
    tip_bottom_diameter: float = 1.2,
    stop_disc_diameter: float = 7.0,
    allow_without_tip: bool = False,
  ) -> Dict[str, List[Optional[float]]]:
    """Find the four edges of something on the deck, with the channel's cLLD.

    One edge at a time: the channel goes to the height of what it is probing, comes at the edge from
    outside, and is lifted clear before the next one. What each search answers is the surface the
    channel met, so the four together bracket the object. The channels end at Z safety.

    Args:
      channel_idx: the probing channel, 0-indexed from the back. Only a channel whose cLLD detects
        answers anything; another sweeps and finds nothing.
      target: the centre of what is being probed, and its top, in deck mm.
      n_replicates: how many times to search each edge.
      back_approach: how far behind the centre the backward-facing search starts, in mm.
      front_approach: how far in front of it the forward-facing search starts, in mm.
      side_approach: how far to either side the X searches start, in mm.
      below_the_top: how far below the target's top to probe, in mm.
      between_edges: how far above the top to lift between edges, in mm.
      search_speed: search speed for the Y searches, in mm/s.
      tip_bottom_diameter: diameter of the tip bottom in mm, when a tip is mounted.
      stop_disc_diameter: diameter of the stop disc (tip mounting shaft) in mm, when none is.
      allow_without_tip: whether to probe without a mounted tip. False requires one.

    Returns:
      What each search found, keyed "back", "front", "right" and "left", each list as long as
      `n_replicates`, with None where nothing was detected.

    Raises:
      RuntimeError: If the channel holds no tip and `allow_without_tip` is False.
    """
    # Asked here rather than at the first search, which would refuse it once the channel had moved.
    await self._diameter_that_probes(
      channel_idx, allow_without_tip, tip_bottom_diameter, stop_disc_diameter
    )

    reach = self.configuration.channels[channel_idx].x_range
    rightmost = (
      target.x + side_approach if reach is None else min(target.x + side_approach, reach[1])
    )

    def y_search(
      direction: Literal["forward", "backward"],
    ) -> Callable[[], Awaitable[Optional[float]]]:
      return functools.partial(
        self.probe_y_using_clld,
        channel_idx,
        direction,
        search_end_position=target.y,
        search_speed=search_speed,
        tip_bottom_diameter=tip_bottom_diameter,
        stop_disc_diameter=stop_disc_diameter,
        allow_without_tip=allow_without_tip,
      )

    def x_search(direction: Literal["left", "right"]) -> Callable[[], Awaitable[Optional[float]]]:
      return functools.partial(
        self.probe_x_using_clld,
        channel_idx,
        direction,
        search_end_position=target.x + (1.0 if direction == "left" else -1.0),
        tip_bottom_diameter=tip_bottom_diameter,
        stop_disc_diameter=stop_disc_diameter,
        allow_without_tip=allow_without_tip,
      )

    def with_room_for_the_search(y_start: float) -> Dict[int, float]:
      """Where every channel stands: this one at `y_start`, the others clear of its whole search.

      A neighbour has to be clear of where the search *ends* as well as where it begins, or the
      channel runs out of room partway and the search is refused.
      """
      nearest, furthest = min(y_start, target.y), max(y_start, target.y)
      standing = {channel_idx: y_start}
      for other in range(self.num_channels):
        if other == channel_idx:
          continue
        spacing = self._min_spacing_between(channel_idx, other)
        standing[other] = nearest - spacing if other > channel_idx else furthest + spacing
      return standing

    # Each edge, as the machine meets it: where the channels stand, and the search that finds it.
    edges: Dict[str, Tuple[float, Dict[int, float], Callable[[], Awaitable[Optional[float]]]]] = {
      "back": (target.x, with_room_for_the_search(target.y + back_approach), y_search("forward")),
      "front": (
        target.x,
        with_room_for_the_search(target.y - front_approach),
        y_search("backward"),
      ),
      "right": (rightmost, with_room_for_the_search(target.y), x_search("left")),
      "left": (target.x - side_approach, with_room_for_the_search(target.y), x_search("right")),
    }

    await self.move_to_safe_z()
    measurements: Dict[str, List[Optional[float]]] = {}
    for edge, (x_start, ys, search) in edges.items():
      measurements[edge] = await self._probe_one_edge(
        channel_idx,
        x_start,
        ys,
        traverse_height=target.z,
        probing_height=target.z - below_the_top,
        n_replicates=n_replicates,
        search=search,
      )
      await self.move_tool_bottom_to_z_positions({channel_idx: target.z + between_edges})
    await self.move_to_safe_z()
    return measurements

  async def probe_calibration_block_cct(
    self,
    channel_idx: int = 0,
    n_replicates: int = 3,
    search_start_position: float = 30.0,
    below_the_top: float = 1.0,
    tip_bottom_diameter: float = 1.2,
  ) -> Coordinate:
    """Find the calibration block's top centre with the channel's ztouch and cLLD.

    The top is probed first, then the four sides at that height, so the sides are searched at a
    measured height rather than a modelled one.

    Args:
      channel_idx: the probing channel, 0-indexed from the back.
      n_replicates: how many searches per height and per edge.
      search_start_position: where the Z probe starts, in mm.
      below_the_top: how far below the measured top to search the sides, in mm.
      tip_bottom_diameter: diameter of the tip bottom in mm.

    Returns:
      Where the block's top centre was found, in deck mm.

    Raises:
      RuntimeError: If there is no deck, the deck carries no calibration block, or an edge was not
        found.
    """
    if self.deck is None:
      raise RuntimeError("no deck to measure from; have you called `prep.setup()`?")
    block = getattr(self.deck, "calibration_block", None)
    if block is None:
      raise RuntimeError("this deck carries no calibration block")
    modelled = block.get_location_wrt(self.deck, "c", "c", "t")

    await self.move_to_safe_z()
    await self.move_to_xy_positions(x=modelled.x, ys={channel_idx: modelled.y}, make_space=True)

    heights: List[float] = []
    start = search_start_position
    for _ in range(n_replicates):
      height = await self.probe_z_using_ztouch(channel_idx, search_start_position=start)
      if height is None:
        raise RuntimeError("the calibration block's top was not found")
      heights.append(height)
      start = height + 5
    await self.move_to_safe_z()
    top = round(sum(heights) / len(heights), 2)

    edges = await self.probe_edges_using_clld(
      channel_idx=channel_idx,
      target=Coordinate(modelled.x, modelled.y, top),
      n_replicates=n_replicates,
      below_the_top=below_the_top,
      tip_bottom_diameter=tip_bottom_diameter,
    )

    found = {}
    for edge, measurements in edges.items():
      surfaces = [s for s in measurements if s is not None]
      if not surfaces:
        raise RuntimeError(f"the {edge} edge of the calibration block was not found")
      found[edge] = sum(surfaces) / len(surfaces)
    return Coordinate(
      round((found["left"] + found["right"]) / 2, 2),
      round((found["front"] + found["back"]) / 2, 2),
      top,
    )

  async def probe_deck_corner_z_offsets(
    self,
    channel_idx: int = 1,
    n_replicates: int = 3,
    search_start_position: float = 30.0,
    xs: Tuple[float, float] = (30.0, 235.0),
    ys: Tuple[float, float] = (-2.5, 375.0),
  ) -> Dict[str, float]:
    """Probe the deck's height at its four corners with the channel's ztouch.

    Args:
      channel_idx: the probing channel, 0-indexed from the back.
      n_replicates: how many searches per corner.
      search_start_position: where each search starts, in mm.
      xs: the two gantry positions to probe at, in mm.
      ys: the two channel positions to probe at, in mm.

    Returns:
      What each corner answered, keyed "x,y", in deck mm.

    Raises:
      RuntimeError: If a corner was not found.
    """
    await self.move_to_safe_z()
    corners: Dict[str, float] = {}
    for x in xs:
      for y in ys:
        await self.move_to_xy_positions(x=x, ys={channel_idx: y}, make_space=True)

        heights: List[float] = []
        start = search_start_position
        for _ in range(n_replicates):
          height = await self.probe_z_using_ztouch(
            channel_idx=channel_idx, search_start_position=start
          )
          if height is not None:
            heights.append(height)
            start = height + 5
        if not heights:
          raise RuntimeError(f"the deck was not found at ({x}, {y})")
        corners[f"{x},{y}"] = round(sum(heights) / len(heights), 2)
    await self.move_to_safe_z()
    return corners

  async def probe_all_resourceholder_edges(
    self,
    channel_idx: int = 0,
    n_replicates: int = 3,
    hole_x: float = 112.0,
    hole_y: float = 77.0,
    probe_z: float = -2.0,
    margin: float = 4.5,
  ) -> Dict[str, Dict[str, List[Optional[float]]]]:
    """Probe the four walls of every resource holder's aperture with the channel's cLLD.

    WARNING: the X/Y cLLD probing of the Prep is not as reliable as the STAR's. Only run this while
    you are at the device and can trigger the sensor by touching the channel with a finger, in case
    the conductive material is not recognised and the channel does not stop.

    The channel drops into each aperture and searches outward to each wall, starting a third of the
    way out and stepping back 5 mm from the wall just found for the repeats.

    Args:
      channel_idx: the probing channel, 0-indexed from the back.
      n_replicates: how many searches per edge.
      hole_x: how wide the aperture is drawn, in mm.
      hole_y: how deep it is drawn, in mm.
      probe_z: the height to search at, below the deck plane, in mm.
      margin: how far past an expected wall a search may travel, in mm.

    Returns:
      What each search found, by holder name, then keyed "front", "back", "left" and "right", each
      list as long as `n_replicates`, with None where nothing was detected.

    Raises:
      RuntimeError: If there is no deck, or it carries no resource holders.
    """
    if self.deck is None:
      raise RuntimeError("no deck to measure from; have you called `prep.setup()`?")
    holders = getattr(self.deck, "spots", None)
    if not holders:
      raise RuntimeError("this deck carries no resource holders")

    x_offset, y_offset = hole_x / 2.4, hole_y / 3
    found: Dict[str, Dict[str, List[Optional[float]]]] = {}
    for holder in holders:
      centre = holder.get_location_wrt(self.deck, "c", "c", "t")
      await self.move_to_safe_z()

      edges: Dict[str, List[Optional[float]]] = {}
      for edge, direction, axis, start_x, start_y, end_position in (
        ("front", "forward", "y", centre.x, centre.y - y_offset, centre.y - hole_y / 2 - margin),
        ("back", "backward", "y", centre.x, centre.y + y_offset, centre.y + hole_y / 2 + margin),
        ("left", "left", "x", centre.x - x_offset, centre.y, centre.x - hole_x / 2 - margin),
        ("right", "right", "x", centre.x + x_offset, centre.y, centre.x + hole_x / 2 + margin),
      ):
        await self.move_to_xy_positions(x=start_x, ys={channel_idx: start_y}, make_space=True)
        await self.move_tool_bottom_to_z_positions({channel_idx: probe_z})

        search_from = start_y if axis == "y" else start_x
        step = 5 if direction in ("forward", "left") else -5  # back into the hole

        measurements: List[Optional[float]] = []
        search_start = search_from
        for _ in range(n_replicates):
          if axis == "y":
            surface = await self.probe_y_using_clld(
              channel_idx=channel_idx,
              direction=cast(Literal["forward", "backward"], direction),
              search_start_position=search_start,
              search_end_position=end_position,
              minimum_traverse_height_start=probe_z,
              search_speed=5,
            )
          else:
            surface = await self.probe_x_using_clld(
              channel_idx=channel_idx,
              direction=cast(Literal["left", "right"], direction),
              search_start_position=search_start,
              search_end_position=end_position,
              minimum_traverse_height_start=probe_z,
            )
          measurements.append(surface)
          search_start = search_from if surface is None else surface + step
        edges[edge] = measurements

      await self.move_to_safe_z()
      found[holder.name] = edges

      if any(None in edge for edge in edges.values()):
        logger.warning("%s: missed an edge - %s", holder.name, edges)
        continue
      means = {
        edge: sum(cast(List[float], surfaces)) / len(surfaces) for edge, surfaces in edges.items()
      }
      cx, cy = (means["left"] + means["right"]) / 2, (means["front"] + means["back"]) / 2
      logger.info(
        "%s: centre (%.2f, %.2f)  model (%.2f, %.2f)  dx %+.2f  dy %+.2f  span %.2f x %.2f",
        holder.name,
        cx,
        cy,
        centre.x,
        centre.y,
        cx - centre.x,
        cy - centre.y,
        means["right"] - means["left"],
        means["back"] - means["front"],
      )
    return found
