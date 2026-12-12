"""What every measurement feature (RUN) shares: the RUN parameters and their encoding, the plate and
its wells."""

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

from pylabrobot.bmg_labtech.protocol.measurement import (
  CORNERS,
  READING_DIRECTIONS,
  WELL_SCAN_MODES,
  Corner,
  MonochromatorSettings,
  ReadingDirection,
  WellScan,
  encode_well_mask,
  get_measured_wells,
)
from pylabrobot.lib.optics.filters import DichroicFilter, OpticalFilter
from pylabrobot.resources import Plate, Well

from ..responses import MeasurementData
from .shaker import ShakePattern, Shaker

if TYPE_CHECKING:
  from ..master import CLARIOstarFirmware2Driver


MeasurementMode = Literal["absorbance", "fluorescence", "luminescence"]


@dataclass(frozen=True)
class MeasurementSettings:
  """How a read reads the plate: the fields of the CLARIOstar's ``MeasurementSettings``, with the
  defaults and ranges of a CLARIOstar on firmware 2.x.

  Attributes:
    pause_before_reading: whole seconds to wait before the read, after any shaking; None does not
      wait.  The driver waits; the reader is idle meanwhile.
    corner: the corner the reader starts at.
    reading_direction: row_major reads row by row (the reader's default); column_major column by
      column.
    bidirectional: read every other row or column backwards (meander, the default); False reads all
      in one direction.  Results are in plate order whatever the reading order.
    settling_time: seconds to settle before each well, 0.02-1.0 in 20 ms steps (the reader refuses
      others, quit code 43); None for the read's default.
    well_scan: read each well at its centre (point), or average along a circle (orbital) or a spiral
      of ``scan_diameter``.  A matrix well scan is not supported.
    scan_diameter: orbital or spiral diameter, a whole mm from 1 to the plate's well diameter (the
      reader refuses a wider one, quit code 65).
    flashes: flashes per well, 1-500 (the reader refuses more, quit code 60); None for the read's
      default.
    matrix_size: points per side of a matrix scan; a matrix well scan is not supported, so None.

  Raises:
    ValueError: on construction, listing every field of the wrong kind or out of the reader's range
      (``check`` adds the rules that need the plate).
  """

  pause_before_reading: Optional[int] = None
  corner: Corner = "top_left"
  reading_direction: ReadingDirection = "row_major"
  bidirectional: bool = True
  settling_time: Optional[float] = None
  well_scan: WellScan = "point"
  scan_diameter: int = 3
  flashes: Optional[int] = None
  matrix_size: Optional[int] = None

  def __post_init__(self) -> None:
    """Raise listing every field of the wrong kind or out of the reader's range."""
    errors = []
    pause = self.pause_before_reading
    if pause is not None and (isinstance(pause, bool) or not isinstance(pause, int) or pause < 0):
      errors.append(f"pause_before_reading must be whole seconds, at least 0, is {pause!r}")
    if self.corner not in CORNERS:
      errors.append(f"corner must be one of {list(CORNERS)}, got {self.corner!r}")
    if self.reading_direction not in READING_DIRECTIONS:
      errors.append(
        f"reading_direction must be one of {list(READING_DIRECTIONS)}, got "
        f"{self.reading_direction!r}"
      )
    if not isinstance(self.bidirectional, bool):
      errors.append(f"bidirectional must be True or False, is {self.bidirectional!r}")
    settling = self.settling_time
    if settling is not None and (
      isinstance(settling, bool)
      or not isinstance(settling, (int, float))
      or not 0.02 <= settling <= 1.0
    ):
      errors.append(f"settling_time must be 0.02-1.0 s, is {settling!r}")
    if self.well_scan == "matrix" or self.matrix_size is not None:
      errors.append("a matrix well scan is not supported by this driver")
    elif self.well_scan not in WELL_SCAN_MODES:
      errors.append(f"well_scan must be one of {list(WELL_SCAN_MODES)}, got {self.well_scan!r}")
    diameter = self.scan_diameter
    if isinstance(diameter, bool) or not isinstance(diameter, int) or not 1 <= diameter <= 0xFF:
      errors.append(f"scan_diameter must be a whole mm of 1-255, is {diameter!r}")
    flashes = self.flashes
    if flashes is not None and (
      isinstance(flashes, bool) or not isinstance(flashes, int) or not 1 <= flashes <= 500
    ):
      errors.append(f"flashes must be 1-500, is {flashes!r}")
    if errors:
      raise ValueError("; ".join(errors))

  def check(self, plate: Plate) -> None:
    """Raise if these settings cannot read ``plate``: a well scan wider than its wells.

    Raises:
      ValueError: if ``scan_diameter`` is above the well diameter for an orbital or spiral scan.
    """
    if self.well_scan == "point":
      return
    first = plate.get_all_items()[0]
    well_size = min(first.get_size_x(), first.get_size_y())
    if self.scan_diameter > well_size:
      raise ValueError(
        f"scan_diameter {self.scan_diameter} mm is wider than the wells of {plate.name} "
        f"({well_size} mm)"
      )


@dataclass(frozen=True)
class ShakeSettings:
  """Shaking the plate before the read: the fields of the CLARIOstar's ``ShakeSettings``.  The
  shaker shakes right before the read, as Voyager does.

  Attributes:
    pattern: how the plate moves: "orbital", "linear" or "double_orbital".
    speed: rpm, a multiple of 100; the tested reader reports 700 rpm as its maximum.
    duration: whole seconds.

  Raises:
    ValueError: on construction, if a field is invalid (``Shaker.build_shake``).
  """

  pattern: ShakePattern
  speed: int
  duration: int

  def __post_init__(self) -> None:
    """Raise if a field is invalid (``Shaker.build_shake``)."""
    Shaker.build_shake(self.pattern, self.speed, self.duration)


FilterSlot = Union[int, OpticalFilter]
DichroicSlot = Union[int, DichroicFilter]

# The fixed filter positions of a reader with seven monochromator slides: excitation and emission
# filters 1-4, dichroics 1-3 (Voyager's FixedFilterPositions(4, 3, 4) for the CLARIOstar).
FIXED_FILTER_SLOTS = {"excitation": 4, "dichroic": 3, "emission": 4}
# Slide value of an open path, and the slits BMG's filter software sets: fluorescence through the
# monochromator (excitation 3, emission 4), open (1) on a filter's side with a fixed dichroic.
_OPEN = 1
_EXCITATION_SLIT = 3
_EMISSION_SLIT = 4
_OPEN_SLIT = 1


def _raw(value: int) -> float:
  """A slide position as the nm field ``encode_monochromator`` sends it (value / 10 nm)."""
  return value / 10


def get_filter_slot(path: str, filter_slot: Union[FilterSlot, DichroicSlot, str]) -> int:
  """The slot of a fixed filter, given as its slot or as a filter.

  Raises:
    ValueError: if it is given by name (the reader names none), or the slot does not exist.
  """
  if isinstance(filter_slot, str):
    raise ValueError(
      f"give the {path} filter by its slot (1-{FIXED_FILTER_SLOTS[path]}) or as a filter: the "
      "reader does not name its filters"
    )
  slot = filter_slot if isinstance(filter_slot, int) else filter_slot.slot
  if isinstance(slot, bool) or not 1 <= slot <= FIXED_FILTER_SLOTS[path]:
    raise ValueError(f"the {path} filter slot must be 1-{FIXED_FILTER_SLOTS[path]}, got {slot!r}")
  return slot


def _get_filter_slides(path: str, slot: int) -> Tuple[float, float]:
  """The (short-pass, long-pass) slide values of fixed filter ``slot``, as BMG's filter software
  places it: excitation filters 1-2 on the short-pass slide (positions 2-3), 3-4 on the long-pass
  slide; emission filters 1-2 on the long-pass slide, 3-4 on the short-pass slide; the other
  slide open."""
  first_slide = slot <= 2
  position = slot + 1 if first_slide else slot - 1
  if (path == "excitation") == first_slide:
    return _raw(position), _raw(_OPEN)
  return _raw(_OPEN), _raw(position)


def _get_band_edge(optical_filter: FilterSlot, edge: Literal["lower", "upper"]) -> Optional[float]:
  """A filter's lower or upper band edge in nm, from its single passband; None when unknown."""
  if not isinstance(optical_filter, OpticalFilter) or len(optical_filter.passbands) != 1:
    return None
  lower, upper = optical_filter.passbands[0]
  return lower if edge == "lower" else upper


def compute_fixed_filter_settings(
  excitation: Union[Tuple[float, float], FilterSlot],
  emission: Union[Tuple[float, float], FilterSlot],
  dichroic: Union[None, float, DichroicSlot] = None,
) -> MonochromatorSettings:
  """The monochromator of a fluorescence chromatic through fixed filters, the monochromator, or
  both, as BMG's filter software sets it on a CLARIOstar with seven slides.

  - A fixed excitation or emission filter goes by slot (``_get_filter_slides``); a monochromator
    side by (wavelength, bandwidth), with the nominal band edges.
  - A fixed dichroic in slot n sets the beam splitter to position n + 1 and opens the slit on each
    side with a fixed filter; a dichroic in nm splits there; None splits midway between the
    excitation's upper and the emission's lower band edge, as Voyager does automatically.

  Args:
    excitation: (wavelength, bandwidth) in nm, or the excitation filter (slot 1-4, or a filter).
    emission: (wavelength, bandwidth) in nm, or the emission filter (slot 1-4, or a filter).
    dichroic: the dichroic (slot 1-3, or a filter), a split in nm, or None for the automatic one.

  Raises:
    ValueError: if a slot does not exist, or the automatic dichroic lacks a band edge (a fixed
      filter given by its slot alone).
  """
  if isinstance(excitation, tuple):
    wavelength, bandwidth = excitation
    excitation_upper, excitation_lower = wavelength + bandwidth / 2, wavelength - bandwidth / 2
    excitation_edge: Optional[float] = excitation_upper
    excitation_fixed = False
  else:
    excitation_upper, excitation_lower = _get_filter_slides(
      "excitation", get_filter_slot("excitation", excitation)
    )
    excitation_edge = _get_band_edge(excitation, "upper")
    excitation_fixed = True
  if isinstance(emission, tuple):
    wavelength, bandwidth = emission
    emission_upper, emission_lower = wavelength + bandwidth / 2, wavelength - bandwidth / 2
    emission_edge: Optional[float] = emission_lower
    emission_fixed = False
  else:
    emission_upper, emission_lower = _get_filter_slides(
      "emission", get_filter_slot("emission", emission)
    )
    emission_edge = _get_band_edge(emission, "lower")
    emission_fixed = True
  dichroic_fixed = isinstance(dichroic, (int, DichroicFilter))
  if isinstance(dichroic, (int, DichroicFilter)):
    split = _raw(get_filter_slot("dichroic", dichroic) + 1)
  elif dichroic is not None:
    split = dichroic
  elif excitation_edge is None or emission_edge is None:
    raise ValueError(
      "the automatic dichroic needs the excitation's upper and the emission's lower band edge: "
      "give each fixed filter as an OpticalFilter with its passband, or give the dichroic"
    )
  else:
    split = (excitation_edge + emission_edge) / 2
  return MonochromatorSettings(
    excitation_lower=excitation_lower,
    excitation_upper=excitation_upper,
    dichroic=split,
    emission_lower=emission_lower,
    emission_upper=emission_upper,
    excitation_slit=_OPEN_SLIT if excitation_fixed and dichroic_fixed else _EXCITATION_SLIT,
    emission_slit=_OPEN_SLIT if emission_fixed and dichroic_fixed else _EMISSION_SLIT,
  )


class Measurement:
  """What every measurement feature shares: the plate, the wells and the checks of their settings.

  A feature builds its RUN fields with the driver's builders and runs them through the driver.
  """

  def __init__(self, driver: "CLARIOstarFirmware2Driver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    self._driver = driver

  def _check_mode(self, mode: MeasurementMode, bottom_optic: bool = False) -> None:
    """Raise unless the reader has ``mode`` enabled, and the bottom optic for a read from below,
    as the EEPROM read at setup says.

    Raises:
      RuntimeError: if the configuration is not read yet, or the mode or the bottom optic is
        missing.
    """
    configuration = self._driver.configuration
    enabled = {
      "absorbance": configuration.absorbance,
      "fluorescence": configuration.fluorescence,
      "luminescence": configuration.luminescence,
    }[mode]
    if enabled is None:
      raise RuntimeError("the reader's measurement modes are not read yet; call `setup` first")
    if not enabled:
      raise RuntimeError(f"the reader has no {mode}")
    if bottom_optic and not configuration.bottom_optic:
      raise RuntimeError("the reader has no bottom optic")

  def _get_plate(self, plate: Optional[Plate]) -> Plate:
    """``plate``, or the plate on the plate holder.

    Raises:
      RuntimeError: if ``plate`` is None and no plate is on the plate holder.
    """
    if plate is not None:
      return plate
    plate_holder = self._driver.drawer.plate_holder
    if plate_holder is None:
      raise RuntimeError(
        "the drawer has no plate holder; build the reader as a CLARIOstarFirmware2Device"
      )
    if not isinstance(plate_holder.resource, Plate):
      raise RuntimeError(f"no plate on {plate_holder.name}")
    return plate_holder.resource

  @staticmethod
  def _get_settings(
    settings: Optional[MeasurementSettings], plate: Plate, *, flashes: int, settling_time: float
  ) -> MeasurementSettings:
    """``settings`` (the defaults when None), checked against ``plate``, with the read's default
    flashes and settling time where they are None.

    Raises:
      ValueError: if the settings cannot read ``plate`` (``MeasurementSettings.check``).
    """
    settings = MeasurementSettings() if settings is None else settings
    settings.check(plate)
    return replace(
      settings,
      flashes=flashes if settings.flashes is None else settings.flashes,
      settling_time=settling_time if settings.settling_time is None else settings.settling_time,
    )

  @staticmethod
  def _get_run_fields(settings: MeasurementSettings) -> Dict[str, Any]:
    """The driver builders' keyword arguments of resolved ``settings`` (``_get_settings``)."""
    return {
      "flashes": settings.flashes,
      "settling_time": settings.settling_time,
      "well_scan": settings.well_scan,
      "scan_diameter": settings.scan_diameter,
      "corner": settings.corner,
      "reading_direction": settings.reading_direction,
      "bidirectional": settings.bidirectional,
    }

  async def _prepare(
    self, settings: MeasurementSettings, shake_settings: Optional[ShakeSettings]
  ) -> None:
    """Shake before the read (``shake_settings``), then wait ``pause_before_reading``; neither
    under ``estimate_duration``, whose estimate leaves them out."""
    if self._driver.estimating:
      return
    if shake_settings is not None:
      await self._driver.shaker.shake(
        shake_settings.pattern, shake_settings.speed, shake_settings.duration
      )
    if settings.pause_before_reading:
      await asyncio.sleep(settings.pause_before_reading)

  @staticmethod
  def _compute_default_focal_height(wells: Sequence[Well], percent: float) -> float:
    """The focal height ``percent`` of the depth up ``wells``, mm above the plate's base, as the
    CLARIOstar computes it: the well's location, its floor and the percent of its depth, rounded
    to 0.1 mm.

    Raises:
      ValueError: if a well has no location or floor thickness, or the wells differ in that height.
    """
    heights = set()
    for well in wells:
      if well.location is None:
        raise ValueError(f"well {well.name} has no location on its plate")
      try:
        floor = well.material_z_thickness
      except NotImplementedError as error:
        raise ValueError(f"well {well.name} has no floor thickness; give focal_height") from error
      heights.add(round(well.location.z + floor + well.get_size_z() * percent / 100, 1))
    if len(heights) > 1:
      raise ValueError(
        f"the wells' default focal heights differ ({sorted(heights)} mm); give focal_height"
      )
    return heights.pop()

  @staticmethod
  def _get_well_mask(plate: Plate, wells: Optional[Sequence[Well]]) -> Optional[bytes]:
    """The well mask of ``wells`` on ``plate``; None for every well."""
    if wells is None:
      return None
    return encode_well_mask(plate.num_items_x, plate.num_items_y, get_measured_wells(plate, wells))

  @staticmethod
  def _check_wells(data: MeasurementData, measured: List[Tuple[int, int]]) -> None:
    """Raise unless the reader measured as many wells as were asked for."""
    if data.wells != len(measured):
      raise RuntimeError(f"the reader measured {data.wells} wells, {len(measured)} were asked for")

  @staticmethod
  def _get_scan_wavelengths(
    start_wavelength: int, end_wavelength: int, step_size: int
  ) -> List[int]:
    """The wavelengths of a spectrum from ``start_wavelength`` to ``end_wavelength``.

    Raises:
      ValueError: unless the step is a whole nm of at least 1 dividing the range, and the end is
        above the start.
    """
    if end_wavelength <= start_wavelength:
      raise ValueError(f"end_wavelength {end_wavelength} must be above {start_wavelength}")
    if step_size < 1 or (end_wavelength - start_wavelength) % step_size:
      raise ValueError(f"step_size {step_size} must be a whole nm of at least 1 dividing the range")
    return list(range(start_wavelength, end_wavelength + 1, step_size))
