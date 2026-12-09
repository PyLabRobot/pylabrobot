from dataclasses import dataclass
from typing import Any, Mapping, Optional

from pylabrobot.resources.resource import Resource


@dataclass(frozen=True)
class TipPositions:
  """Tip-position grid, with first and last centres in the labware frame (mm)."""

  columns: int
  rows: int
  x1: float
  y1: float
  x2: float
  y2: float
  count: Optional[int] = None
  """Addressable positions when not ``columns * rows`` (a chute takes all 8 tips at one spot)."""

  def __post_init__(self):
    if self.columns < 1 or self.rows < 1:
      raise ValueError("Tip-position grid dimensions must be positive")
    if self.count is not None and self.count < 1:
      raise ValueError("Tip-position count must be positive")


class TecanResource(Resource):
  """Base class for Tecan deck resources.

  Args:
    name: The name of the resource.
    size_x: The size of the resource in the x-direction.
    size_y: The size of the resource in the y-direction.
    size_z: The size of the resource in the z-direction.
    off_x: Offset in x-direction relative to rails
    off_y: Offset in y-direction relative to rails
    category: The category of the resource, e.g. `tips`, `plate_carrier`, etc.
  """

  def __init__(
    self,
    name: str,
    size_x: float,
    size_y: float,
    size_z: float,
    off_x: float = 0,
    off_y: float = 0,
    category: Optional[str] = None,
    model: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
  ):
    super().__init__(
      name=name,
      size_x=size_x,
      size_y=size_y,
      size_z=size_z,
      category=category,
      model=model,
      metadata=metadata,
    )

    self.off_x = off_x
    self.off_y = off_y
