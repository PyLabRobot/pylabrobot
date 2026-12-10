"""EVOware liquid classes for the MCA96 and the LiHa: lookup by name and volume, and conversion of
a sub-class (``evo_liquid_classes``) to firmware values (see the LiHa section below for its
conversions). Tecan's default classes are built in (``LiquidClassLibrary.defaults()``).

EVOware stores per liquid class and tip type ("MCADiTi" for MCA96 disposable
tips) volume sub-classes with air gaps, speeds (uL/s), delays (ms), retract and
position settings and a calibration (factor, offset). For the MCA96 plunger
(200 steps per uL) every value maps directly onto firmware parameters; this was
verified against EVOware USB captures for "Water free dispense" (1, 100, 175 uL,
200 uL tips) and "Water wet contact" (1, 50 uL, 50 uL tips):

  LAG / TAG volume (uL) * 200  -> leading / trailing air gap (PPR steps)
  speed (uL/s) * 200           -> SLP speed (steps/s)
  Retract speed (mm/s) * 10    -> SPA 2 Z speed (1/10 mm/s)
  steps = 200 * (factor * V + offset)

Numeric position codes are not documented in the EVOware help; only codes whose
meaning is confirmed by captures are accepted (see ``*_POSITIONS``). SLP start
and stop ramps are not part of the XML: aspiration always uses 1152000/3200000;
dispense ramps are known only for the speeds seen in captures (``DISPENSE_RAMPS``).
"""

from dataclasses import dataclass
from typing import Dict, Optional, Tuple, Union

from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import (
  GlobalLLD,
  LiquidClass,
  LiquidSubClass,
  PipettingValues,
)
from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_classes import (
  LiquidClassLibrary as ModelLibrary,
)

STEPS_PER_UL = 200
ASPIRATE_RAMPS = (1152000, 3200000)
# dispense SLP speed (steps/s) -> (start ramp, stop ramp), from EVOware captures
DISPENSE_RAMPS: Dict[int, Tuple[int, int]] = {
  2000: (1152000, 3200000),
  10000: (1152000, 3200000),
  80000: (1200000, 3200000),
  100000: (6000000, 6200000),
}

# Z position codes, per field, confirmed by captures. None = stay where the head is.
ASPIRATE_POSITIONS = {0: "z_max"}
ASPIRATE_RETRACT_POSITIONS = {2: "z_start"}
DISPENSE_POSITIONS = {0: "z_dispense", 6: "z_max"}
DISPENSE_RETRACT_POSITIONS = {2: "z_start", 3: "z_dispense"}

Slp = Tuple[int, int, int]


def dispense_slp(speed_steps: int) -> Slp:
  if speed_steps in DISPENSE_RAMPS:
    start, stop = DISPENSE_RAMPS[speed_steps]
  elif speed_steps <= 10000:
    start, stop = ASPIRATE_RAMPS  # all captured speeds <= 50 uL/s use these ramps
  else:
    raise NotImplementedError(
      f"SLP ramps for an MCA dispense speed of {speed_steps / STEPS_PER_UL:g} uL/s are not known "
      f"(known: {sorted(s / STEPS_PER_UL for s in DISPENSE_RAMPS)} uL/s and <= 50 uL/s)"
    )
  return (start, speed_steps, stop)


def aspirate_slp(speed_steps: int) -> Slp:
  return (ASPIRATE_RAMPS[0], speed_steps, ASPIRATE_RAMPS[1])


def _steps(ul: float) -> int:
  return round(STEPS_PER_UL * ul)


@dataclass(frozen=True)
class PipettingMode:
  """Single or multi pipetting parameters of a sub-class (firmware units)."""

  lead_air_gap: int
  lead_speed: int
  trail_air_gap: int
  trail_speed: int
  aspirate_speed: int
  aspirate_delay_ms: int
  excess_ul: float
  dispense_speed: int
  dispense_delay_ms: int
  dispense_tag: bool  # multi: re-aspirate the trailing air gap after each dispense
  calibration_factor: float
  calibration_offset_ul: float

  def aspirate_steps(self, volume: float) -> int:
    return _steps(self.calibration_factor * volume + self.calibration_offset_ul)


@dataclass(frozen=True)
class McaLiquidClass:
  name: str
  tip_type: str
  volume_range: Tuple[float, float]  # min <= V < max (EVOware upper bounds are "x.01")
  single: PipettingMode
  multi: PipettingMode
  aspirate_position: str
  aspirate_offset: int  # 1/10 mm, positive lowers
  aspirate_retract_position: str
  aspirate_retract_offset: int
  aspirate_retract_z_speed: int  # SPA 2 Z units
  dispense_position: str
  dispense_offset: int
  dispense_retract_position: Optional[str]
  dispense_retract_offset: int
  dispense_retract_z_speed: int
  source: str = ""

  @property
  def dispense_contact(self) -> bool:
    return self.dispense_position == "z_max"

  # mix strokes use the single-mode speeds (EVOware MCAMix capture)
  @property
  def mix_aspirate_slp(self) -> Slp:
    return aspirate_slp(self.single.aspirate_speed)

  @property
  def mix_dispense_slp(self) -> Slp:
    return dispense_slp(self.single.dispense_speed)


def _position(table, code, what, name):
  code = int(code)
  if code not in table:
    raise NotImplementedError(f"{name}: {what} position code {code} is not verified for the MCA")
  return table[code]


def _typed_mca_mode(values: PipettingValues) -> PipettingMode:
  """Convert model pipetting values to MCA firmware units."""
  if values.excess_unit != 0:
    raise NotImplementedError("excess volume in % is not supported")
  return PipettingMode(
    _steps(values.lead.volume),
    _steps(values.lead.speed),
    _steps(values.trail.volume),
    _steps(values.trail.speed),
    _steps(values.aspirate_speed),
    values.aspirate_delay,
    values.excess,
    _steps(values.dispense_speed),
    values.dispense_delay,
    values.dispense_tag,
    values.calibration.factor,
    values.calibration.offset,
  )


def _typed_mca(name: str, sc: LiquidSubClass, source: str) -> McaLiquidClass:
  """Convert an immutable model subclass to an MCA liquid class."""
  a, ar, d, dr = sc.aspirate_lld, sc.aspirate_retract, sc.dispense_lld, sc.dispense_retract
  if a.detect or d.detect:
    raise NotImplementedError(f"{name}: the MCA96 has no liquid level detection")
  return McaLiquidClass(
    name,
    sc.tip_type,
    (sc.min_volume, sc.max_volume),
    _typed_mca_mode(sc.single),
    _typed_mca_mode(sc.multi),
    _position(ASPIRATE_POSITIONS, a.position, "aspirate", name),
    round(10 * a.offset),
    _position(ASPIRATE_RETRACT_POSITIONS, ar.position, "aspirate retract", name),
    round(10 * ar.offset),
    round(10 * ar.speed),
    _position(DISPENSE_POSITIONS, d.position, "dispense", name),
    round(10 * d.offset),
    _position(DISPENSE_RETRACT_POSITIONS, dr.position, "dispense retract", name),
    round(10 * dr.offset),
    round(10 * dr.speed),
    source,
  )


def subclass_to_mca(name: str, sc: LiquidSubClass, source: str = "") -> McaLiquidClass:
  """The MCA liquid class of sub-class ``sc`` of class ``name``."""
  return _typed_mca(name, sc, source)


class LiquidClassLibrary(ModelLibrary):
  """Liquid classes by name, converted for the MCA or the LiHa on lookup. Starts empty;
  ``LiquidClassLibrary.defaults()`` holds Tecan's default classes."""

  def __init__(self, classes: Tuple[LiquidClass, ...] = (), source: str = "") -> None:
    super().__init__()
    self.sources: Dict[str, str] = {}
    for lc in classes:
      self.add(lc, source)

  @classmethod
  def defaults(cls) -> "LiquidClassLibrary":
    from pylabrobot.legacy.liquid_handling.backends.tecan.evo_liquid_class_defaults import (
      DEFAULT_LIQUID_CLASSES,
    )

    return cls(DEFAULT_LIQUID_CLASSES, "defaults")

  def add(self, liquid_class: LiquidClass, source: str = "") -> None:
    """Add a class, replacing one of the same name."""
    super().add(liquid_class)
    self.sources[liquid_class.name] = source

  def mca(
    self, name: Union[str, LiquidClass], volume: float, tip_type: str = "MCADiTi"
  ) -> McaLiquidClass:
    lc = self._class(name)
    return subclass_to_mca(lc.name, _subclass(lc, volume, tip_type), self._source(lc))

  def liha(
    self, name: Union[str, LiquidClass], volume: float, tip_type: str = "DiTi"
  ) -> "LihaLiquidClass":
    """The LiHa sub-class of ``name`` for ``volume`` uL with ``tip_type`` ("DiTi" for disposable
    tips), with the class-wide liquid detection settings."""
    lc = self._class(name)
    return subclass_to_liha(lc.name, lc.lld, _subclass(lc, volume, tip_type), self._source(lc))

  def _class(self, name: Union[str, LiquidClass]) -> LiquidClass:
    if isinstance(name, LiquidClass):
      return name
    try:
      # a customized class as EVOware notes it: '>> Water Mix Gentle <<\t11'
      return self.get(name)
    except KeyError:
      raise KeyError(f"liquid class {name!r} not found") from None

  def _source(self, lc: LiquidClass) -> str:
    return self.sources.get(lc.name, "") if self.classes.get(lc.name) is lc else ""


def _subclass(lc: LiquidClass, volume: float, tip_type: str) -> LiquidSubClass:
  for sc in lc.subclasses:
    if sc.tip_type == tip_type and sc.min_volume <= volume < sc.max_volume:
      return sc
  raise ValueError(f"liquid class {lc.name!r} has no {tip_type} sub-class for {volume} uL")


# --- LiHa -----------------------------------------------------------------------------------------
#
# Verified against EVOware LiHa run logs ("Water free dispense" and "Water wet contact", DiTi
# sub-classes 3-15, 15-200, 200-1000 and 50-200 uL; test_data/liha_logs/liquid_class_cases.json).
# The LiHa dilutor moves in full steps (DiluterSteps per DilutorVolume: 3 steps/uL here) and its
# speeds are set in half steps per second, so with s = steps per uL:
#   volume V uL                -> PPR / MTR  round(s * V)
#   speed v uL/s               -> SEP / SPP  round(2 * s * v)
#   aspirated volume           -> factor * V + offset (Calibration/Single or Multi)
#   Global LLD mode, conductivity -> SDM DetProc, Sense
#   Global LLD speed (mm/s)    -> SSL * 10;  doubleDist (mm) -> SDL * 10
#   LLD offset (mm)            -> SBL * 10 (submerge below the surface; negative = above it)
#   Retract speed (mm/s)       -> SSZ * 10
# Only position codes seen in the logs are known (LIHA_*_POSITIONS); others parse as "unverified ..."
# and each planner in liha.py accepts only the positions it reproduces.

# Aspirate/LLD position -> meaning (only with detect="True"): 3 = detected surface (+ submerge, with
# tracking); 0 = labware z_max after detecting (logged Mix with ">> Water Mix Gentle <<\t11":
# MET, then PAZ1007 = SML). Which planner accepts which position is checked in liha.py.
LIHA_ASPIRATE_POSITIONS = {3: "liquid_level", 0: "z_max"}
# Aspirate/Retract position: 4 = relative to the detected surface (offset -5 = 5 mm above it);
# 2 = labware z_start (in classes used for Mix, whose retract follows Dispense/Retract)
LIHA_ASPIRATE_RETRACT_POSITIONS = {4: "liquid_level", 2: "z_start"}
# Dispense/LLD position: 0 without detection = labware z_dispense (free dispense);
# 3 with detection = detected surface (wet contact)
LIHA_DISPENSE_POSITIONS = {(False, 0): "z_dispense", (True, 3): "liquid_level"}
# Dispense/Retract position: 1 = labware z_dispense; 2 = labware z_start (logged Mix: SSZ400 =
# retract speed 40 mm/s, MAZ1237 = STL)
LIHA_DISPENSE_RETRACT_POSITIONS = {1: "z_dispense", 2: "z_start"}


@dataclass(frozen=True)
class LihaMode:
  """Single or Multi pipetting values of a LiHa sub-class, in EVOware units (uL, uL/s, ms)."""

  aspirate_speed: float
  aspirate_delay_ms: int
  lead_air_gap: float
  lead_speed: float
  trail_air_gap: float
  trail_speed: float
  system_trail_air_gap: float
  system_trail_speed: float
  excess: float
  conditioning: float
  dispense_speed: float
  breakoff_speed: float
  dispense_delay_ms: int
  dispense_tag: bool
  calibration_factor: float
  calibration_offset: float

  def calibrated(self, volume: float) -> float:
    """Volume EVOware aspirates for a nominal ``volume`` (the notes' 'aspirate 156.00ul')."""
    return self.calibration_factor * volume + self.calibration_offset


@dataclass(frozen=True)
class LihaLiquidClass:
  """A LiHa liquid sub-class (EVOware units). Convert with ``LihaFirmwareValues``."""

  name: str
  tip_type: str
  volume_range: Tuple[float, float]  # min <= V < max
  single: LihaMode
  multi: LihaMode
  lld_mode: int  # SDM DetProc
  lld_sense: int  # SDM Sense ("conductivity")
  lld_speed: float  # mm/s
  lld_double_dist: float  # mm
  aspirate_position: str
  aspirate_offset: float  # mm below the surface
  aspirate_retract_position: str
  aspirate_retract_offset: float  # mm, negative = above
  aspirate_retract_speed: float  # mm/s
  dispense_lld: bool
  dispense_position: str
  dispense_offset: float
  dispense_retract_position: str
  dispense_retract_offset: float
  dispense_retract_speed: float
  source: str = ""
  # Aspirate/Mix: (volume uL, cycles) mixed at the detected height before aspirating, or None
  aspirate_mix: Optional[Tuple[float, int]] = None

  def mode(self, multi: bool = False) -> LihaMode:
    return self.multi if multi else self.single


@dataclass(frozen=True)
class LihaFirmwareValues:
  """Firmware values of a LiHa liquid class for a dilutor with ``steps_per_ul`` full steps per uL
  (``liha.LihaMachine.steps_per_ul``, e.g. 3)."""

  lc: LihaLiquidClass
  steps_per_ul: float

  def steps(self, ul: float) -> int:
    """PPR / MTR / PPA plunger steps (full steps)."""
    return round(self.steps_per_ul * ul)

  def speed(self, ul_per_s: float) -> int:
    """SEP / SPP plunger speed (half steps per second)."""
    return round(2 * self.steps_per_ul * ul_per_s)

  def aspirate_steps(self, volume: float, multi: bool = False) -> int:
    """MTR steps for aspirating the nominal ``volume`` (calibrated)."""
    return self.steps(self.lc.mode(multi).calibrated(volume))

  def dispense_steps(self, volume: float, multi: bool = False) -> int:
    """MTR steps (negative) for a single-mode full dispense: the calibrated volume plus the
    leading and trailing air gaps (logged e.g. 156 + 5 + 10 uL -> MTR-513)."""
    if multi:
      raise NotImplementedError("multi-dispense volumes are not verified for the LiHa")
    m = self.lc.single
    return -self.steps(m.calibrated(volume) + m.lead_air_gap + m.trail_air_gap)

  @property
  def detection_mode(self) -> Tuple[int, int]:
    """SDM DetProc, Sense."""
    return (self.lc.lld_mode, self.lc.lld_sense)

  @property
  def search_speed(self) -> int:
    """SSL (1/10 mm/s)."""
    return round(10 * self.lc.lld_speed)

  @property
  def retract_distance(self) -> int:
    """SDL safe detection retract distance (1/10 mm)."""
    return round(10 * self.lc.lld_double_dist)

  def submerge(self, dispense: bool = False) -> int:
    """SBL (1/10 mm below the surface; negative = above)."""
    return round(10 * (self.lc.dispense_offset if dispense else self.lc.aspirate_offset))

  def retract_speed(self, dispense: bool = False) -> int:
    """SSZ for the retract move (1/10 mm/s)."""
    lc = self.lc
    return round(10 * (lc.dispense_retract_speed if dispense else lc.aspirate_retract_speed))

  def retract_z_above_surface(self) -> int:
    """Aspirate retract target relative to the detected surface (1/10 mm, positive = up)."""
    return -round(10 * self.lc.aspirate_retract_offset)


def _typed_liha_mode(values: PipettingValues) -> LihaMode:
  """Convert model pipetting values to LiHa units."""
  if values.excess_unit != 0:
    raise NotImplementedError("excess volume in % is not supported")
  return LihaMode(
    values.aspirate_speed,
    values.aspirate_delay,
    values.lead.volume,
    values.lead.speed,
    values.trail.volume,
    values.trail.speed,
    values.system_trail.volume,
    values.system_trail.speed,
    values.excess,
    values.conditioning,
    values.dispense_speed,
    values.breakoff_speed,
    values.dispense_delay,
    values.dispense_tag,
    values.calibration.factor,
    values.calibration.offset,
  )


def _typed_liha(name: str, lld: GlobalLLD, sc: LiquidSubClass, source: str) -> LihaLiquidClass:
  """Convert an immutable model subclass to a LiHa liquid class."""

  def refuse(what: str) -> None:
    raise NotImplementedError(f"{name} ({sc.tip_type} {sc.min_volume}-{sc.max_volume}): {what}")

  if sc.dispense_mix.enabled:
    refuse("Dispense/Mix in the liquid class is not verified for the LiHa")
  mix = None
  if sc.aspirate_mix.enabled:
    if sc.aspirate_mix.position != 0 or sc.aspirate_mix.offset != 0:
      refuse(
        "Aspirate/Mix at another position or offset than where the tips detect is not verified"
      )
    mix = (sc.aspirate_mix.volume, sc.aspirate_mix.cycles)
  if sc.exit_signal:
    refuse("exit signal detection is not verified for the LiHa")
  if sc.tip_touch_direction != 0:
    refuse("tip touching is not verified for the LiHa")
  if not sc.aspirate_lld.detect:
    refuse("aspiration without liquid level detection is not verified for the LiHa")

  def code(table, key, what):
    if key not in table:
      value = key[1] if isinstance(key, tuple) else key
      return f"unverified {what} position {value}"
    return table[key]

  a, ar, d, dr = sc.aspirate_lld, sc.aspirate_retract, sc.dispense_lld, sc.dispense_retract
  return LihaLiquidClass(
    name,
    sc.tip_type,
    (sc.min_volume, sc.max_volume),
    _typed_liha_mode(sc.single),
    _typed_liha_mode(sc.multi),
    lld.mode,
    lld.conductivity,
    lld.speed,
    lld.double_dist,
    code(LIHA_ASPIRATE_POSITIONS, a.position, "aspirate"),
    a.offset,
    code(LIHA_ASPIRATE_RETRACT_POSITIONS, ar.position, "aspirate retract"),
    ar.offset,
    ar.speed,
    d.detect,
    code(LIHA_DISPENSE_POSITIONS, (d.detect, d.position), "dispense"),
    d.offset,
    code(LIHA_DISPENSE_RETRACT_POSITIONS, dr.position, "dispense retract"),
    dr.offset,
    dr.speed,
    source,
    mix,
  )


def subclass_to_liha(
  name: str, lld: GlobalLLD, sc: LiquidSubClass, source: str = ""
) -> LihaLiquidClass:
  """The LiHa liquid class of sub-class ``sc`` of class ``name`` with its class-wide liquid
  detection settings ``lld``."""
  return _typed_liha(name, lld, sc, source)
