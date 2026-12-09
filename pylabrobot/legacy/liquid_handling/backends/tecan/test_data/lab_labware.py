"""Tecan labware generated from Carrier.cfg; footprint dimensions are approximations."""

from pylabrobot.resources import Well, create_ordered_items_2d
from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tecan_resource import TipPositions
from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tecan.trash import TecanTrash
from pylabrobot.resources.tip_rack import TipSpot


def DiTi_200ul_MCA96(name: str) -> TecanTipRack:
  """Create DiTi 200ul MCA96."""
  return TecanTipRack(
    name=name,
    model="DiTi 200ul MCA96",
    size_x=130.2,
    size_y=85.5,
    size_z=19.4,
    z_max=1645,
    z_start=1451,
    z_dispense=1441,
    z_travel=1290,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      name_prefix=name,
      num_items_x=12,
      num_items_y=8,
      dx=11.1,
      dy=5.700000000000003,
      dz=0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=9.0,
      size_y=9.0,
      make_tip=lambda name: TecanTip(
        name=name,
        model="DiTi_200ul_MCA96_tip",
        diameter=9.0,
        has_filter=False,
        size_z=43.1,
        maximal_volume=220,
        tip_type=TipType.DITI,
      ),
    ),
  )


def DiTi_50ul_MCA96(name: str) -> TecanTipRack:
  """Create DiTi 50ul MCA96."""
  return TecanTipRack(
    name=name,
    model="DiTi 50ul MCA96",
    size_x=128.8,
    size_y=85.5,
    size_z=19.4,
    z_max=1650,
    z_start=1456,
    z_dispense=1446,
    z_travel=1295,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      name_prefix=name,
      num_items_x=12,
      num_items_y=8,
      dx=10.4,
      dy=4.7571428571428545,
      dz=0,
      item_dx=9.0,
      item_dy=9.085714285714285,
      size_x=9.0,
      size_y=9.085714285714285,
      make_tip=lambda name: TecanTip(
        name=name,
        model="DiTi_50ul_MCA96_tip",
        diameter=9.0,
        has_filter=False,
        size_z=29.6,
        maximal_volume=60,
        tip_type=TipType.DITI,
      ),
    ),
  )


def _96_Well_DeepWell(name: str) -> TecanPlate:
  """Create 96 Well DeepWell."""
  return TecanPlate(
    name=name,
    model="96 Well DeepWell",
    size_x=127.8,
    size_y=85.5,
    size_z=39.0,
    z_max=2040,
    z_start=1650,
    z_dispense=1670,
    z_travel=1570,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      Well,
      name_prefix=name,
      num_items_x=12,
      num_items_y=8,
      dx=9.9,
      dy=6.799999999999997,
      dz=0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=9.0,
      size_y=9.0,
      size_z=39.0,
      cross_section_type="rectangle",
    ),
  )


def Wash_Station_Waste(name: str) -> TecanTrash:
  """Create Wash Station Waste."""
  return TecanTrash(
    name=name,
    model="Wash Station Waste",
    size_x=21.4,
    size_y=92,
    size_z=18.0,
    z_max=1290,
    z_start=1110,
    z_dispense=1290,
    z_travel=970,
    area=50.3,
    tip_positions=TipPositions(1, 8, 10.7, 78.7, 10.7, 15.700000000000003, count=1),
  )


def Wash_Station_Cleaner_shallow(name: str) -> TecanTrash:
  """Create Wash Station Cleaner shallow."""
  return TecanTrash(
    name=name,
    model="Wash Station Cleaner shallow",
    size_x=21.4,
    size_y=71,
    size_z=24.0,
    z_max=1373,
    z_start=1133,
    z_dispense=1163,
    z_travel=993,
    area=50.3,
    tip_positions=TipPositions(1, 8, 10.7, 65.7, 10.7, 2.5999999999999943, count=1),
  )


def Washstation_2Grid_DiTi_Waste(name: str) -> TecanTrash:
  """Create Washstation 2Grid DiTi Waste."""
  return TecanTrash(
    name=name,
    model="Washstation 2Grid DiTi Waste",
    size_x=50.2,
    size_y=93,
    size_z=0.0,
    z_max=-390,
    z_start=-390,
    z_dispense=-390,
    z_travel=-440,
    area=912.0,
    tip_positions=TipPositions(1, 8, 25.1, 40.0, 25.1, 40.0, count=8),
  )


def Trough_300ml_MCA96(name: str) -> TecanPlate:
  """Create Trough 300ml MCA96."""
  return TecanPlate(
    name=name,
    model="Trough 300ml MCA96",
    size_x=129.1,
    size_y=85.5,
    size_z=24.3,
    z_max=2034,
    z_start=1791,
    z_dispense=1857,
    z_travel=1640,
    area=9760.0,
    tip_positions=TipPositions(12, 8, 12.8, 75.6, 116.3, 8.099999999999994, count=96),
    ordered_items=create_ordered_items_2d(
      Well,
      name_prefix=name,
      num_items_x=1,
      num_items_y=1,
      dx=0,
      dy=0,
      dz=0,
      item_dx=0,
      item_dy=0,
      size_x=129.1,
      size_y=85.5,
      size_z=24.3,
      cross_section_type="rectangle",
    ),
  )


def DiTi_1000ul_LiHa(name: str) -> TecanTipRack:
  """Create DiTi 1000ul LiHa."""
  return TecanTipRack(
    name=name,
    model="DiTi 1000ul LiHa",
    size_x=123.4,
    size_y=88.5,
    size_z=21.0,
    z_max=1087,
    z_start=877,
    z_dispense=865,
    z_travel=807,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      name_prefix=name,
      num_items_x=12,
      num_items_y=8,
      dx=7.699999999999999,
      dy=7.799999999999997,
      dz=0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=9.0,
      size_y=9.0,
      make_tip=lambda name: TecanTip(
        name=name,
        model="DiTi_1000ul_LiHa_tip",
        diameter=9.0,
        has_filter=False,
        size_z=32.6,
        maximal_volume=1100,
        tip_type=TipType.DITI,
      ),
    ),
  )
