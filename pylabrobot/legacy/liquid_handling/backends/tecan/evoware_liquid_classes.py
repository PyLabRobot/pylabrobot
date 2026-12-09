"""EVOware liquid classes (DefaultLCs.XML / CustomLCs.XML) for the MCA96.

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

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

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


def _attr(element, path, name, cast=float):
  node = element.find(path)
  if node is None or node.get(name) is None:
    raise ValueError(f"liquid class element {path}@{name} missing")
  value = node.get(name)
  return value == "True" if cast is bool else cast(value)


def _mode(sc, mode: str) -> PipettingMode:
  a, d, c = f"Aspirate/{mode}", f"Dispense/{mode}", f"Calibration/{mode}"
  excess_unit = int(_attr(sc, f"{a}/Excess", "unit"))
  if excess_unit != 0:
    raise NotImplementedError("excess volume in % is not supported")
  return PipettingMode(
    lead_air_gap=_steps(_attr(sc, f"{a}/LAG", "volume")),
    lead_speed=_steps(_attr(sc, f"{a}/LAG", "speed")),
    trail_air_gap=_steps(_attr(sc, f"{a}/TAG", "volume")),
    trail_speed=_steps(_attr(sc, f"{a}/TAG", "speed")),
    aspirate_speed=_steps(_attr(sc, a, "speed")),
    aspirate_delay_ms=int(_attr(sc, a, "delay")),
    excess_ul=_attr(sc, f"{a}/Excess", "volume"),
    dispense_speed=_steps(_attr(sc, d, "speed")),
    dispense_delay_ms=int(_attr(sc, d, "delay")),
    dispense_tag=_attr(sc, d, "tag", bool),
    calibration_factor=_attr(sc, c, "factor"),
    calibration_offset_ul=_attr(sc, c, "offset"),
  )


def _position(table, code, what, name):
  code = int(code)
  if code not in table:
    raise NotImplementedError(f"{name}: {what} position code {code} is not verified for the MCA")
  return table[code]


def subclass_to_mca(name: str, sc, source: str = "") -> McaLiquidClass:
  if _attr(sc, "Aspirate/LLD", "detect", bool) or _attr(sc, "Dispense/LLD", "detect", bool):
    raise NotImplementedError(f"{name}: the MCA96 has no liquid level detection")
  return McaLiquidClass(
    name=name,
    tip_type=sc.get("tipType"),
    volume_range=(float(sc.get("min")), float(sc.get("max"))),
    single=_mode(sc, "Single"),
    multi=_mode(sc, "Multi"),
    aspirate_position=_position(
      ASPIRATE_POSITIONS, _attr(sc, "Aspirate/LLD", "position"), "aspirate", name
    ),
    aspirate_offset=round(10 * _attr(sc, "Aspirate/LLD", "offset")),
    aspirate_retract_position=_position(
      ASPIRATE_RETRACT_POSITIONS,
      _attr(sc, "Aspirate/Retract", "position"),
      "aspirate retract",
      name,
    ),
    aspirate_retract_offset=round(10 * _attr(sc, "Aspirate/Retract", "offset")),
    aspirate_retract_z_speed=round(10 * _attr(sc, "Aspirate/Retract", "speed")),
    dispense_position=_position(
      DISPENSE_POSITIONS, _attr(sc, "Dispense/LLD", "position"), "dispense", name
    ),
    dispense_offset=round(10 * _attr(sc, "Dispense/LLD", "offset")),
    dispense_retract_position=_position(
      DISPENSE_RETRACT_POSITIONS,
      _attr(sc, "Dispense/Retract", "position"),
      "dispense retract",
      name,
    ),
    dispense_retract_offset=round(10 * _attr(sc, "Dispense/Retract", "offset")),
    dispense_retract_z_speed=round(10 * _attr(sc, "Dispense/Retract", "speed")),
    source=source,
  )


def _parse(path: Path):
  text = path.read_text(encoding="utf-8-sig")
  text = re.sub(r"<Signature [^>]*/>", "", text)  # signatures contain invalid XML char refs
  return ET.fromstring(text)


@dataclass
class LiquidClassLibrary:
  """Raw EVOware liquid classes; MCA classes are converted on lookup."""

  classes: Dict[str, Tuple[ET.Element, str]]

  @classmethod
  def load(cls, *files: Union[str, Path]) -> "LiquidClassLibrary":
    classes: Dict[str, Tuple[ET.Element, str]] = {}
    for f in files:
      p = Path(f)
      if not p.exists():
        continue
      for lc in _parse(p).iter("LiquidClass"):  # CustomLCs.XML also holds an <EVOware> header
        classes[lc.get("name")] = (lc, p.name)  # later files (custom) override
    return cls(classes)

  @classmethod
  def from_database(cls, database_dir: Union[str, Path]) -> "LiquidClassLibrary":
    d = Path(database_dir)
    return cls.load(d / "DefaultLCs.XML", d / "CustomLCs.XML")

  def names(self) -> List[str]:
    return sorted(self.classes)

  def _subclass(self, name: str, volume: float, tip_type: str):
    if name not in self.classes:
      # a customized class as EVOware notes it ('>> Water Mix Gentle <<\t11'); parsing the XML
      # attribute turns the tab into a space
      name = name.replace("\t", " ")
    if name not in self.classes:
      raise KeyError(f"liquid class {name!r} not found")
    lc, source = self.classes[name]
    for sc in lc.iter("SubClass"):
      if sc.get("tipType") != tip_type:
        continue
      low, high = float(sc.get("min", "nan")), float(sc.get("max", "nan"))
      if low <= volume < high:
        return lc, sc, source
    raise ValueError(f"liquid class {name!r} has no {tip_type} sub-class for {volume} uL")

  def mca(self, name: str, volume: float, tip_type: str = "MCADiTi") -> McaLiquidClass:
    _, sc, source = self._subclass(name, volume, tip_type)
    return subclass_to_mca(name, sc, source)
