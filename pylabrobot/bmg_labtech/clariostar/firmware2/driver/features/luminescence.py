"""Luminescence: endpoint reads, all the emitted light, an emission band or a fixed emission
filter, and the gain and focus adjustment.  Not tested on a reader."""

import logging
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional, Sequence, Tuple

from pylabrobot.bmg_labtech.protocol.measurement import (
  LUMINESCENCE_NO_FILTER,
  MonochromatorSettings,
  get_measured_wells,
  get_plate_geometry,
  get_well_identifier,
)
from pylabrobot.bmg_labtech.protocol.responses import GainFocus
from pylabrobot.lib.luminescence.results import LuminescenceResult
from pylabrobot.lib.optics.filters import OpticalFilter
from pylabrobot.resources import Plate, Well

from .measurement import (
  FilterSlot,
  Measurement,
  MeasurementSettings,
  ShakeSettings,
  _get_filter_slides,
  get_filter_slot,
)

if TYPE_CHECKING:
  from ..master import CLARIOstarFirmware2Driver

logger = logging.getLogger(__name__)

# Settling time when the measurement settings give none: Voyager's luminescence protocol.
_DEFAULT_SETTLING_TIME = 0.02
# The emission slit BMG's filter software sets for a luminescence read through an emission band.
_LUMINESCENCE_BAND_SLIT = 5
# The emission bands the monochromator takes, nm.
MINIMUM_EMISSION_BANDWIDTH = 8.0
MAXIMUM_EMISSION_BANDWIDTH = 100.0


def compute_luminescence_band(wavelength: float, bandwidth: float) -> MonochromatorSettings:
  """The monochromator of a luminescence read through an emission band: nominal edges (centre +/-
  bandwidth / 2), the dichroic open (raw 1), emission slit 5, excitation unused, as BMG's filter
  software sets them (it narrows the edges by about 0.3 nm: 520/40 nm gives 500.3-539.7 nm).

  Raises:
    ValueError: if the bandwidth is not 8-100 nm.
  """
  if not MINIMUM_EMISSION_BANDWIDTH <= bandwidth <= MAXIMUM_EMISSION_BANDWIDTH:
    raise ValueError(
      f"emission_bandwidth must be {MINIMUM_EMISSION_BANDWIDTH}-{MAXIMUM_EMISSION_BANDWIDTH} nm, "
      f"got {bandwidth}"
    )
  return MonochromatorSettings(
    excitation_lower=0,
    excitation_upper=0,
    dichroic=0.1,
    emission_lower=wavelength - bandwidth / 2,
    emission_upper=wavelength + bandwidth / 2,
    excitation_slit=0,
    emission_slit=_LUMINESCENCE_BAND_SLIT,
  )


def compute_luminescence_filter(emission_filter: FilterSlot) -> MonochromatorSettings:
  """The monochromator of a luminescence read through a fixed emission filter: the filter's slides
  (``_get_filter_slides``), the dichroic open, the luminescence lens in the emission slit (6),
  excitation unused, as BMG's filter software sets them.

  Raises:
    ValueError: if the slot does not exist.
  """
  upper, lower = _get_filter_slides("emission", get_filter_slot("emission", emission_filter))
  return MonochromatorSettings(
    excitation_lower=0,
    excitation_upper=0,
    dichroic=0.1,
    emission_lower=lower,
    emission_upper=upper,
    excitation_slit=0,
    emission_slit=LUMINESCENCE_NO_FILTER.emission_slit,
  )


class Luminescence(Measurement):
  """Luminescence measurement (RUN, MeasurementMode 1).  Not tested on a reader.

  Reached as ``driver.luminescence``.
  """

  def __init__(self, driver: "CLARIOstarFirmware2Driver"):
    """
    Args:
      driver: the driver to send commands through.
    """
    super().__init__(driver)
    self._default_focal_height_percent_of_well_depth = 25.0

  @property
  def default_focal_height_percent_of_well_depth(self) -> float:
    """The focal height a read takes when none is given: this percent of the wells' depth above
    their floor (25 %, as the firmware 1.x driver)."""
    return self._default_focal_height_percent_of_well_depth

  @default_focal_height_percent_of_well_depth.setter
  def default_focal_height_percent_of_well_depth(self, value: float) -> None:
    """Set the default, raising unless it is 0 to 100 %."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
      raise ValueError(
        f"default_focal_height_percent_of_well_depth must be 0 to 100 %, got {value!r}"
      )
    self._default_focal_height_percent_of_well_depth = value

  @staticmethod
  def _get_monochromator(
    emission_wavelength: Optional[float],
    emission_bandwidth: Optional[float],
    emission_filter: Optional[FilterSlot],
    monochromator: Optional[MonochromatorSettings],
  ) -> MonochromatorSettings:
    """The monochromator of a read: ``monochromator``, the emission band's, the emission filter's,
    or all the light.

    Raises:
      ValueError: if only one of the band's two values is given, or more than one of the band, the
        filter and ``monochromator``.
    """
    if (emission_wavelength is None) != (emission_bandwidth is None):
      raise ValueError("give emission_wavelength and emission_bandwidth together")
    given = [
      name
      for name, value in (
        ("an emission band", emission_wavelength),
        ("an emission filter", emission_filter),
        ("monochromator settings", monochromator),
      )
      if value is not None
    ]
    if len(given) > 1:
      raise ValueError(f"give one of {', '.join(given)}")
    if monochromator is not None:
      return monochromator
    if emission_filter is not None:
      return compute_luminescence_filter(emission_filter)
    if emission_wavelength is not None and emission_bandwidth is not None:
      return compute_luminescence_band(emission_wavelength, emission_bandwidth)
    return LUMINESCENCE_NO_FILTER

  @staticmethod
  def _get_filter_band(
    emission_filter: Optional[FilterSlot],
  ) -> Tuple[Optional[float], Optional[float]]:
    """The centre and width of a filter's passband for the result; None when not known."""
    if isinstance(emission_filter, OpticalFilter):
      return emission_filter.center_wavelength, emission_filter.bandwidth
    return None, None

  def _build_measure(
    self,
    integration_time: float,
    gain: Optional[int],
    focal_height: Optional[float],
    bottom_optic: bool,
    monochromator: MonochromatorSettings,
    plate: Optional[Plate],
    wells: Optional[Sequence[Well]],
    measurement_settings: Optional[MeasurementSettings],
  ) -> Tuple[Plate, MeasurementSettings, List[Tuple[int, int]], bytes]:
    """Check a read and build its RUN fields: the plate, the settings, the measured wells (row,
    column) and the fields.

    Raises:
      RuntimeError: if no plate is on the plate holder, or the reader has no luminescence or no
        bottom optic for a read from below.
      ValueError: if an argument is out of range.
    """
    if not 0.01 <= integration_time <= 655.35:
      raise ValueError(f"integration_time must be 0.01-655.35 s, got {integration_time}")
    if measurement_settings is not None and (
      measurement_settings.flashes is not None or measurement_settings.well_scan != "point"
    ):
      raise ValueError("a luminescence read takes no flashes and no well scan")
    self._check_mode("luminescence", bottom_optic)
    plate = self._get_plate(plate)
    settings = self._get_settings(
      measurement_settings, plate, flashes=1, settling_time=_DEFAULT_SETTLING_TIME
    )
    measured = get_measured_wells(plate, wells)
    if focal_height is None:
      focal_height = self._compute_default_focal_height(
        plate.get_all_items() if wells is None else wells,
        self._default_focal_height_percent_of_well_depth,
      )
    parameters = self._driver.build_luminescence_run(
      [monochromator],
      gains=None if gain is None else [gain],
      integration_time=integration_time,
      settling_time=_DEFAULT_SETTLING_TIME
      if settings.settling_time is None
      else settings.settling_time,
      focal_height=focal_height,
      bottom_optic=bottom_optic,
      geometry=get_plate_geometry(plate),
      well_mask=self._get_well_mask(plate, wells),
      corner=settings.corner,
      reading_direction=settings.reading_direction,
      bidirectional=settings.bidirectional,
    )
    return plate, settings, measured, parameters

  async def measure(
    self,
    *,
    integration_time: float = 1.0,
    gain: Optional[int] = None,
    focal_height: Optional[float] = None,
    bottom_optic: bool = False,
    emission_wavelength: Optional[float] = None,
    emission_bandwidth: Optional[float] = None,
    emission_filter: Optional[FilterSlot] = None,
    monochromator: Optional[MonochromatorSettings] = None,
    plate: Optional[Plate] = None,
    wells: Optional[Sequence[Well]] = None,
    measurement_settings: Optional[MeasurementSettings] = None,
    shake_settings: Optional[ShakeSettings] = None,
    simulated_data: Optional[LuminescenceResult] = None,
    timeout: float = 600.0,
  ) -> LuminescenceResult:
    """Measure the luminescence of the plate (endpoint).  NOT TESTED on a reader.

    By default all the emitted light is read through the luminescence lens, as in Voyager's
    luminescence protocol; ``emission_wavelength`` and ``emission_bandwidth`` read an emission band
    through the monochromator instead (``compute_luminescence_band``), ``emission_filter`` a fixed
    emission filter (``compute_luminescence_filter``).

    Args:
      integration_time: seconds of light collection per well (0.01-655.35, 10 ms steps).
      gain: the detector gain (0-4095 on the tested reader); None for the reader's automatic gain.
      focal_height: mm above the plate's base, in 0.1 mm steps; None takes
        ``default_focal_height_percent_of_well_depth`` of the wells' depth above their floor.
      bottom_optic: read from below; False reads from the top.
      emission_wavelength: nm, the centre of an emission band; None reads all the light.
      emission_bandwidth: nm, 8-100, the band's width; given with ``emission_wavelength``.
      emission_filter: a fixed emission filter, by its slot (1-4) or as a filter.
      monochromator: the monochromator settings to read with instead.
      plate: the plate to measure; None uses the plate on the plate holder.
      wells: the wells to measure; None measures every well.
      measurement_settings: how to read; None reads with the defaults (20 ms settling).  Its
        ``flashes`` and ``well_scan`` do not apply: a luminescence read integrates at the centre.
      shake_settings: shake the plate before the read; None does not shake.
      simulated_data: ignored by a reader; a simulated one
        (``CLARIOstarPlusFirmware2(simulation=True)``) reads its values from it.
      timeout: seconds the run may take.

    Returns:
      The counts of the measured wells.

    Raises:
      RuntimeError: if no plate is on the plate holder, the reader lacks luminescence (or the
        bottom optic for ``bottom_optic``), or the run ends without its data.
      ValueError: if an argument is out of range, or only one of the band's two values is given.
    """
    logger.warning(
      "luminescence has not been tested on a CLARIOstar on firmware 2.x; please report how it "
      "behaves"
    )
    monochromator = self._get_monochromator(
      emission_wavelength, emission_bandwidth, emission_filter, monochromator
    )
    _, settings, measured, parameters = self._build_measure(
      integration_time,
      gain,
      focal_height,
      bottom_optic,
      monochromator,
      plate,
      wells,
      measurement_settings,
    )
    await self._prepare(settings, shake_settings)
    start = datetime.now()
    data = await self._driver.run_measurement(parameters, timeout=timeout)
    end = datetime.now()
    self._check_wells(data, measured)
    filter_center, filter_bandwidth = self._get_filter_band(emission_filter)
    return LuminescenceResult(
      data={get_well_identifier(r, c): float(v) for (r, c), v in zip(measured, data.group(0))},
      emission_wavelength=emission_wavelength if emission_filter is None else filter_center,
      emission_bandwidth=emission_bandwidth if emission_filter is None else filter_bandwidth,
      temperature=data.temperature,
      start_timestamp=start,
      end_timestamp=end,
    )

  async def adjust_gain_and_focus(
    self,
    *,
    wells: Sequence[Well],
    focal_height: Optional[float] = None,
    adjust_focus: bool = True,
    target_percent: float = 90.0,
    bottom_optic: bool = False,
    emission_wavelength: Optional[float] = None,
    emission_bandwidth: Optional[float] = None,
    emission_filter: Optional[FilterSlot] = None,
    monochromator: Optional[MonochromatorSettings] = None,
    plate: Optional[Plate] = None,
    timeout: float = 300.0,
  ) -> GainFocus:
    """Find the gain, and the focal height unless ``adjust_focus`` is False, for a luminescence
    read on reference wells, as Voyager's automatic gain does (a focus scan down from 15.0 mm, or
    9.7 mm from below, in 0.5 mm steps).  Not tested on a reader.

    Args:
      wells: the reference wells: the brightest is set to ``target_percent``.
      focal_height: mm; the gain is adjusted at this height when ``adjust_focus`` is False; None
        takes the default, as in ``measure``.
      adjust_focus: also find the focal height.
      target_percent: the gain's target, percent of the detector range (1-100).
      bottom_optic: adjust for a read from below.
      emission_wavelength, emission_bandwidth, emission_filter, monochromator: the read's emission,
        as in ``measure``.
      plate: the plate; None uses the plate on the plate holder.
      timeout: seconds the adjustment may take.

    Returns:
      The gain found, the focal height found (None when not adjusted) and the well the reader
      fitted the gain on; pass the gain and the focal height to ``measure``.

    Raises:
      RuntimeError: if no plate is on the plate holder, or the reader lacks luminescence.
      ValueError: if an argument is out of range.
    """
    if not 1 <= target_percent <= 100:
      raise ValueError(f"target_percent must be 1-100, got {target_percent}")
    self._check_mode("luminescence", bottom_optic)
    settings = self._get_monochromator(
      emission_wavelength, emission_bandwidth, emission_filter, monochromator
    )
    plate = self._get_plate(plate)
    if focal_height is None:
      focal_height = self._compute_default_focal_height(
        wells, self._default_focal_height_percent_of_well_depth
      )
    parameters = self._driver.build_gain_focus(
      settings,
      focal_height=focal_height,
      target_percent=target_percent,
      adjust_focus=adjust_focus,
      mode="luminescence",
      bottom_optic=bottom_optic,
      geometry=get_plate_geometry(plate),
      well_mask=self._get_well_mask(plate, wells),
    )
    return await self._driver.adjust_gain_and_focus(parameters, timeout=timeout)
