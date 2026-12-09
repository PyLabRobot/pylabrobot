"""Immutable EVOware liquid classes in native EVOware units."""

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class GlobalLLD:
  """Class-wide liquid detection settings."""

  mode: int
  conductivity: int
  speed: float
  double_dist: float


@dataclass(frozen=True)
class AirGap:
  """Air gap volume and speed."""

  volume: float
  speed: float


@dataclass(frozen=True)
class Calibration:
  """Linear volume calibration."""

  factor: float
  offset: float


@dataclass(frozen=True)
class PipettingValues:
  """Single or multi pipetting values."""

  aspirate_speed: float
  aspirate_delay: int
  lead: AirGap
  trail: AirGap
  system_trail: AirGap
  excess: float
  excess_unit: int
  conditioning: float
  dispense_speed: float
  breakoff_speed: float
  dispense_delay: int
  dispense_tag: bool
  calibration: Calibration


@dataclass(frozen=True)
class PositionLLD:
  """Liquid detection and target position."""

  detect: bool
  position: int
  offset: float


@dataclass(frozen=True)
class Retract:
  """Retraction position, offset and speed."""

  position: int
  offset: float
  speed: float


@dataclass(frozen=True)
class Mix:
  """Mixing settings."""

  enabled: bool
  position: int
  offset: float
  volume: float
  cycles: int


@dataclass(frozen=True)
class LiquidSubClass:
  """Tip-specific pipetting settings and half-open volume range."""

  tip_type: str
  min_volume: float
  max_volume: float
  single: PipettingValues
  multi: PipettingValues
  aspirate_lld: PositionLLD
  aspirate_retract: Retract
  aspirate_mix: Mix
  dispense_lld: PositionLLD
  dispense_retract: Retract
  dispense_mix: Mix
  exit_signal: bool
  tip_touch_direction: int


@dataclass(frozen=True)
class LiquidClass:
  """Named class with class-wide and tip-specific settings."""

  name: str
  lld: GlobalLLD
  density: float
  subclasses: Tuple[LiquidSubClass, ...]


class LiquidClassLibrary:
  """Mutable name-indexed collection of immutable liquid classes."""

  def __init__(self, classes: Tuple[LiquidClass, ...] = ()) -> None:
    self.classes: Dict[str, LiquidClass] = {lc.name: lc for lc in classes}

  @classmethod
  def defaults(cls) -> "LiquidClassLibrary":
    """Create an independent library containing the bundled factory classes."""
    from .evo_liquid_class_defaults import DEFAULT_LIQUID_CLASSES

    return cls(DEFAULT_LIQUID_CLASSES)

  def add(self, liquid_class: LiquidClass) -> None:
    """Add or replace a class by name."""
    self.classes[liquid_class.name] = liquid_class

  def get(self, name: str) -> LiquidClass:
    """Look up a class by name."""
    if name not in self.classes:
      name = name.replace("\t", " ")
    return self.classes[name]

  def names(self) -> list[str]:
    """Return the names in sorted order."""
    return sorted(self.classes)

  def subclass(self, name: str, volume: float, tip_type: str) -> LiquidSubClass:
    """Select the first matching tip type and half-open volume range."""
    for sub in self.get(name).subclasses:
      if sub.tip_type == tip_type and sub.min_volume <= volume < sub.max_volume:
        return sub
    raise ValueError(f"liquid class {name!r} has no {tip_type} sub-class for {volume} uL")
