"""Liquid classes of the EVO's syringe LiHa: Tecan's own for free dispensing.

Each holds for a liquid, a kind of tip and a range of volumes.
"""

from dataclasses import dataclass
from typing import Dict, Tuple

from pylabrobot.resources.liquid import Liquid
from pylabrobot.resources.tecan.tip_creators import TipType


@dataclass(frozen=True)
class LiHaLiquidClass:
  """How a syringe LiHa draws and dispenses a liquid. Volumes are in uL, flow rates in uL/s."""

  volume_range: Tuple[float, float]
  """The volumes it holds for: from the first, up to but not including the second."""
  correction_factor: float
  """How far the plungers move for a volume: the volume times this, plus `correction_offset`."""
  correction_offset: float
  aspiration_flow_rate: float
  aspiration_settling_time: float
  """How long the channels stay in the liquid after drawing, in seconds."""
  system_air_volume: float
  """Air that stays between the system liquid and whatever is drawn."""
  leading_air_volume: float
  """Air drawn before the liquid and pushed out after it."""
  leading_air_flow_rate: float
  """How fast the air before the liquid is drawn, the system air included."""
  trailing_air_volume: float
  """Air drawn after the liquid, so that nothing drips."""
  trailing_air_flow_rate: float
  dispense_flow_rate: float
  breakoff_flow_rate: float
  """How fast the plungers move at the end of a dispense, to cut the last drop off."""
  dispense_settling_time: float = 0.0
  """How long the channels stay after dispensing, in seconds."""
  immersion_depth: float = 2.0
  """How far below the surface the channels draw, in mm."""
  detection_sensitivity: int = 1
  """The firmware's setting for how well the liquid conducts: 1 for water, 2 for DMSO and ethanol."""
  retract_speed: float = 20.0
  """How fast the channels leave the liquid, in mm/s."""
  touch_liquid: bool = False
  """Whether to dispense just above the surface, found by detection, instead of from above."""

  def compute_corrected_volume(self, volume: float) -> float:
    """How far a plunger has to move to deliver a volume, in uL.

    Raises:
      ValueError: If the class does not hold for the volume.
    """
    lowest, highest = self.volume_range
    if not lowest <= volume < highest:
      raise ValueError(f"the liquid class is for {lowest} to {highest} uL, not {volume}")
    return volume * self.correction_factor + self.correction_offset


# The arguments are the fields of `LiHaLiquidClass`, in order.
# fmt: off
LIHA_LIQUID_CLASSES: Dict[Tuple[Liquid, TipType], Tuple[LiHaLiquidClass, ...]] = {
  (Liquid.DMSO, TipType.STANDARD): (
    LiHaLiquidClass((3.0, 15.01), 1.063, 0.1, 20.0, 0.2, 10.0, 10.0, 50.0, 5.0, 5.0, 600.0, 150.0, detection_sensitivity=2),
    LiHaLiquidClass((15.01, 200.01), 1.1, -0.3, 100.0, 0.2, 20.0, 0.0, 50.0, 10.0, 5.0, 600.0, 150.0, detection_sensitivity=2),
    LiHaLiquidClass((200.01, 1000.01), 1.002, 19.3, 150.0, 0.3, 20.0, 0.0, 50.0, 10.0, 5.0, 600.0, 150.0, detection_sensitivity=2),
  ),
  (Liquid.DMSO, TipType.DITI): (
    LiHaLiquidClass((3.0, 15.01), 1.026, 0.1, 20.0, 0.2, 20.0, 5.0, 50.0, 10.0, 5.0, 600.0, 400.0, detection_sensitivity=2),
    LiHaLiquidClass((15.01, 200.01), 1.007, 0.8, 100.0, 0.2, 20.0, 20.0, 50.0, 10.0, 5.0, 600.0, 400.0, detection_sensitivity=2),
    LiHaLiquidClass((200.01, 1000.01), 1.004, 3.9, 150.0, 0.4, 20.0, 20.0, 50.0, 10.0, 5.0, 600.0, 400.0, detection_sensitivity=2),
  ),
  (Liquid.DMSO, TipType.STDLOWVOL): (
    LiHaLiquidClass((0.5, 3.01), 1.311, 0.0, 10.0, 0.2, 5.0, 0.0, 50.0, 0.25, 5.0, 10.0, 10.0, dispense_settling_time=0.4, immersion_depth=1.0, detection_sensitivity=2),
    LiHaLiquidClass((3.01, 15.01), 1.215, 1.5, 10.0, 0.4, 2.0, 7.0, 50.0, 5.0, 5.0, 110.0, 110.0, immersion_depth=1.0, detection_sensitivity=2),
    LiHaLiquidClass((15.01, 300.01), 1.122, 2.4, 45.0, 0.5, 10.0, 0.0, 50.0, 5.0, 5.0, 110.0, 110.0, dispense_settling_time=0.1, immersion_depth=1.0, detection_sensitivity=2),
  ),
  (Liquid.ETHANOL, TipType.STANDARD): (
    LiHaLiquidClass((3.0, 1000.01), 1.063, 3.4, 100.0, 0.2, 20.0, 0.0, 70.0, 10.0, 70.0, 600.0, 150.0, detection_sensitivity=2),
  ),
  (Liquid.ETHANOL, TipType.DITI): (
    LiHaLiquidClass((3.0, 1000.01), 1.09, 4.3, 100.0, 0.2, 20.0, 20.0, 70.0, 10.0, 70.0, 600.0, 400.0, detection_sensitivity=2),
  ),
  (Liquid.ETHANOL, TipType.STDLOWVOL): (
    LiHaLiquidClass((0.5, 3.01), 1.279, 0.2, 10.0, 0.2, 5.0, 0.0, 10.0, 0.25, 10.0, 10.0, 10.0, dispense_settling_time=0.4, immersion_depth=1.0, detection_sensitivity=2, retract_speed=10.0),
    LiHaLiquidClass((3.01, 15.01), 1.199, 1.3, 10.0, 0.4, 2.0, 7.0, 10.0, 5.0, 10.0, 110.0, 110.0, immersion_depth=1.0, detection_sensitivity=2),
    LiHaLiquidClass((15.01, 300.01), 1.079, 2.8, 45.0, 0.5, 10.0, 0.0, 10.0, 5.0, 10.0, 110.0, 110.0, dispense_settling_time=0.1, immersion_depth=1.0, detection_sensitivity=2),
  ),
  (Liquid.SERUM, TipType.STANDARD): (
    LiHaLiquidClass((3.0, 15.01), 1.074, 0.3, 20.0, 0.2, 10.0, 20.0, 20.0, 10.0, 20.0, 600.0, 150.0),
    LiHaLiquidClass((15.01, 300.01), 1.06, 0.43, 100.0, 0.2, 20.0, 0.0, 70.0, 10.0, 70.0, 600.0, 150.0),
    LiHaLiquidClass((300.01, 1000.01), 1.007, 16.63, 100.0, 0.2, 20.0, 0.0, 70.0, 10.0, 70.0, 600.0, 150.0),
  ),
  (Liquid.SERUM, TipType.DITI): (
    LiHaLiquidClass((3.0, 15.01), 1.138, 1.0, 20.0, 0.2, 20.0, 5.0, 20.0, 10.0, 20.0, 600.0, 400.0),
    LiHaLiquidClass((15.01, 200.01), 1.059, 2.09, 100.0, 0.2, 20.0, 20.0, 70.0, 10.0, 70.0, 600.0, 400.0),
    LiHaLiquidClass((200.01, 1000.01), 1.046, 8.55, 100.0, 0.4, 20.0, 20.0, 70.0, 10.0, 70.0, 600.0, 400.0),
  ),
  (Liquid.WATER, TipType.STANDARD): (
    LiHaLiquidClass((3.0, 15.01), 1.045, 0.2, 20.0, 0.2, 10.0, 10.0, 20.0, 5.0, 20.0, 600.0, 150.0),
    LiHaLiquidClass((15.01, 500.01), 1.042, -0.04, 150.0, 0.2, 20.0, 0.0, 70.0, 10.0, 70.0, 600.0, 150.0),
    LiHaLiquidClass((500.01, 1000.01), 1.0, 20.26, 150.0, 0.2, 20.0, 0.0, 70.0, 10.0, 70.0, 600.0, 150.0),
  ),
  (Liquid.WATER, TipType.DITI): (
    LiHaLiquidClass((3.0, 15.01), 1.042, 1.1, 20.0, 0.2, 20.0, 5.0, 20.0, 10.0, 20.0, 600.0, 400.0),
    LiHaLiquidClass((15.01, 200.01), 1.034, 0.9, 100.0, 0.2, 20.0, 5.0, 70.0, 10.0, 70.0, 600.0, 400.0),
    LiHaLiquidClass((200.01, 1000.01), 1.031, 6.12, 150.0, 0.3, 20.0, 10.0, 70.0, 10.0, 70.0, 600.0, 400.0),
  ),
  (Liquid.WATER, TipType.STDLOWVOL): (
    LiHaLiquidClass((0.5, 3.01), 1.1, 0.15, 10.0, 0.2, 5.0, 0.0, 10.0, 0.25, 10.0, 10.0, 10.0, dispense_settling_time=0.4, immersion_depth=1.0),
    LiHaLiquidClass((3.01, 15.01), 1.045, 0.2, 10.0, 0.4, 2.0, 7.0, 10.0, 5.0, 10.0, 110.0, 110.0, immersion_depth=1.0),
    LiHaLiquidClass((15.01, 300.01), 1.06, 0.5, 45.0, 0.5, 10.0, 0.0, 10.0, 5.0, 10.0, 110.0, 110.0, dispense_settling_time=0.1, immersion_depth=1.0),
  ),
  (Liquid.WATER, TipType.DITILOWVOL): (
    LiHaLiquidClass((1.0, 3.01), 1.0, 0.25, 10.0, 0.5, 5.0, 0.0, 10.0, 0.25, 10.0, 10.0, 10.0, dispense_settling_time=0.1, immersion_depth=1.0),
    LiHaLiquidClass((3.01, 15.01), 1.03, 0.25, 10.0, 0.5, 10.0, 10.0, 10.0, 3.0, 10.0, 240.0, 110.0, dispense_settling_time=0.2, immersion_depth=1.0),
  ),
}
# fmt: on
"""Tecan's classes for free dispensing, by liquid and kind of tip."""


def get_liha_liquid_class(liquid: Liquid, tip_type: TipType, volume: float) -> LiHaLiquidClass:
  """Tecan's class for dispensing a volume of a liquid freely.

  Raises:
    ValueError: If there is none.
  """
  for liquid_class in LIHA_LIQUID_CLASSES.get((liquid, tip_type), ()):
    if liquid_class.volume_range[0] <= volume < liquid_class.volume_range[1]:
      return liquid_class
  raise ValueError(f"there is no class for {volume} uL of {liquid.name} with {tip_type.name} tips")
