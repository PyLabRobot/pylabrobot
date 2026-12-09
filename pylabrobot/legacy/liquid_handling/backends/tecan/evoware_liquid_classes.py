"""EVOware liquid classes for the MCA96: lookup by name and volume, and conversion of a sub-class
(``evo_liquid_classes``) to firmware values. Tecan's default classes are built in
(``LiquidClassLibrary.defaults()``).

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
