"""What every measurement feature (RUN) shares: the RUN parameters and their encoding, the plate and
its wells."""

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from pylabrobot.bmg_labtech.protocol.measurement import (
  CORNERS,
  READING_DIRECTIONS,
  WELL_SCAN_MODES,
  Corner,
  ReadingDirection,
  WellScan,
  encode_well_mask,
  get_measured_wells,
)

# Re-exported, so the VANTAstar's settings can be imported from its measurement module.
from pylabrobot.bmg_labtech.protocol.measurement import (
  MonochromatorSettings as MonochromatorSettings,
)
from pylabrobot.bmg_labtech.protocol.measurement import PlateGeometry as PlateGeometry
from pylabrobot.resources import Plate, Well

from ..responses import MeasurementData
from .shaker import ShakePattern, Shaker

if TYPE_CHECKING:
  from ..master import VANTAstarDriver

# Luminescence's aperture distance when none is given (Voyager's default, 0.5 mm).
DEFAULT_APERTURE_DISTANCE = 0.5


@dataclass(frozen=True)
class MeasurementSettings:
  """How a read reads the plate: the fields of the CLARIOstar's ``MeasurementSettings``, with the
  VANTAstar's defaults and ranges.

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
      errors.append("a matrix well scan is not supported on the VANTAstar")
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


class Measurement:
  """What every measurement feature shares: the plate, the wells and the checks of their settings.

  A feature builds its RUN fields with the driver's builders and runs them through the driver.
  """

  def __init__(self, driver: "VANTAstarDriver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    self._driver = driver

  def _get_plate(self, plate: Optional[Plate]) -> Plate:
    """``plate``, or the plate on the plate holder.

    Raises:
      RuntimeError: if ``plate`` is None and no plate is on the plate holder.
    """
    if plate is not None:
      return plate
    plate_holder = self._driver.drawer.plate_holder
    if plate_holder is None:
      raise RuntimeError("the drawer has no plate holder; build the reader as a VANTAstarDevice")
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
