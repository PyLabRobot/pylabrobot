"""Geometry records in firmware units (0.1 mm unless otherwise noted)."""

from dataclasses import dataclass
from typing import Optional, Protocol, Tuple


@dataclass(frozen=True)
class EvowareSite:
  x: int
  y: int
  z: int
  width: int
  depth: int


@dataclass(frozen=True)
class EvowareCarrier:
  name: str
  id: Optional[int]
  x: int
  y: int
  z: int
  sites: Tuple[EvowareSite, ...]


@dataclass(frozen=True)
class EvowareLabware:
  name: str
  columns: int
  rows: int
  x1: int
  y1: int
  x2: int
  y2: int
  z_max: int
  z_start: int
  z_dispense: int
  z_travel: Optional[int]
  """None when the labware defines no travel height."""
  area: float
  tip_volume: int
  tip_length: int
  positions: int = 0
  """Number of addressable positions for labware with a separate tip-position grid."""


@dataclass(frozen=True)
class ArmOffsets:
  x: int
  y: int
  z: int


@dataclass(frozen=True)
class Placement:
  """Where a labware is on the worktable, as EVOware describes it."""

  grid: int
  site_number: int  # EVOware numbering (1 = rear)
  carrier: EvowareCarrier
  site: EvowareSite
  labware: EvowareLabware


class GeometrySource(Protocol):
  """Look up carrier and labware geometry and arm offsets by name."""

  def carrier(self, name: str) -> EvowareCarrier: ...

  def labware_def(self, name: str) -> EvowareLabware: ...

  def has_labware(self, name: str) -> bool: ...

  def arm_offsets(self, name: str) -> ArmOffsets: ...
