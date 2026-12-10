"""Compare Tecan tip rack definitions with the factory Carrier.cfg snapshot."""

from pathlib import Path
from unittest.mock import patch

import pytest  # type: ignore[import-not-found]

from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg
from pylabrobot.resources.tecan import tip_racks
from pylabrobot.resources.tecan.tip_creators import TecanTip
from tools.make_resources.tc.generate_labware import site_depths

DATA = (
  Path(__file__).parents[2]
  / "legacy/liquid_handling/backends/tecan/test_data/evoware_factory/Carrier.cfg"
)
TEXT = DATA.read_text(encoding="latin-1")
RECORDS = parse_carrier_cfg(TEXT).labware
DEPTHS = site_depths(TEXT)

FACTORIES = [
  (tip_racks.DiTi_100ul_Te_MO, "DiTi 100ul Te-MO"),
  (tip_racks.DiTi_50ul_Te_MO, "DiTi 50ul Te-MO"),
  (tip_racks.DiTi_100ul_Filter_Te_MO, "DiTi 100ul Filter Te-MO"),
  (tip_racks.DiTi_200ul_Filter_Te_MO, "DiTi 200ul Filter Te-MO"),
  (tip_racks.Adapter_96_DiTi_MCA384, "Adapter 96 DiTi MCA384"),
  (tip_racks.Adapter_DiTi_Combo_MCA384, "Adapter DiTi Combo MCA384"),
  (tip_racks.Adapter_DiTi_MCA384, "Adapter DiTi MCA384"),
  (tip_racks.DiTi_100ul_Filter_MCA96, "DiTi 100ul Filter MCA96"),
  (tip_racks.DiTi_100ul_MCA96, "DiTi 100ul MCA96"),
  (tip_racks.DiTi_200ul_Filter_MCA96, "DiTi 200ul Filter MCA96"),
  (tip_racks.Base_Nested_DiTi_MCA96, "Base Nested DiTi MCA96"),
  (tip_racks.DiTi_100ul_Nested_MCA96, "DiTi 100ul Nested MCA96"),
  (tip_racks.DiTi_100ul_SBS_MCA96, "DiTi 100ul SBS MCA96"),
  (tip_racks.DiTi_200ul_SBS_MCA96, "DiTi 200ul SBS MCA96"),
  (tip_racks.DiTi_50ul_SBS_MCA96, "DiTi 50ul SBS MCA96"),
  (tip_racks.DiTi_50ul_Nested_MCA96, "DiTi 50ul Nested MCA96"),
  (tip_racks.Adapter_96_DiTi_1to1_MCA384, "Adapter 96 DiTi 1to1 MCA384"),
  (tip_racks.DiTi_200ul_Nested_MCA96, "DiTi 200ul Nested MCA96"),
  (tip_racks.DiTi_200ul_w_b_filter_MCA96, "DiTi 200ul w-b filter MCA96"),
  (tip_racks.DiTi_200ul_wide_bore_MCA96, "DiTi 200ul wide-bore MCA96"),
  (tip_racks.Adapter_96_DiTi_4to1_MCA384, "Adapter 96 DiTi 4to1 MCA384"),
  (tip_racks.DiTi_500ul_Filter_SBS_MCA96, "DiTi 500ul Filter SBS MCA96"),
  (tip_racks.DiTi_500ul_SBS_MCA96, "DiTi 500ul SBS MCA96"),
  (tip_racks.DiTi_1000ul_SBS_LiHa, "DiTi 1000ul SBS LiHa"),
  (tip_racks.DiTi_5000ul_LiHa, "DiTi 5000ul LiHa"),
  (tip_racks.DiTi_5000ul_Filter_LiHa, "DiTi 5000ul Filter LiHa"),
  (tip_racks.DiTi_125ul_Filter_MCA384, "DiTi 125ul Filter MCA384"),
  (tip_racks.DiTi_125ul_MCA384, "DiTi 125ul MCA384"),
  (tip_racks.DiTi_15ul_Filter_MCA384, "DiTi 15ul Filter MCA384"),
  (tip_racks.DiTi_15ul_MCA384, "DiTi 15ul MCA384"),
  (tip_racks.DiTi_50ul_Filter_MCA384, "DiTi 50ul Filter MCA384"),
  (tip_racks.DiTi_50ul_MCA384, "DiTi 50ul MCA384"),
  (tip_racks.DiTi_1000ul_Filter_LiHa, "DiTi 1000ul Filter LiHa"),
  (tip_racks.DiTi_10ul_Filter_LiHa, "DiTi 10ul Filter LiHa"),
  (tip_racks.DiTi_10ul_LiHa, "DiTi 10ul LiHa"),
  (tip_racks.DiTi_200ul_Filter_LiHa, "DiTi 200ul Filter LiHa"),
  (tip_racks.DiTi_50ul_Filter_LiHa, "DiTi 50ul Filter LiHa"),
  (tip_racks.DiTi_50ul_LiHa, "DiTi 50ul LiHa"),
]


def tip_with_diameter(**kwargs):
  kwargs["diameter"] = 1.0
  return TecanTip(**kwargs)


@pytest.mark.parametrize("factory,cfg_name", FACTORIES)
def test_tip_rack_factory_geometry(factory, cfg_name):
  record = RECORDS[cfg_name]
  with patch("pylabrobot.resources.tecan.tip_creators.TecanTip", side_effect=tip_with_diameter):
    rack = factory("rack")
  first = rack.get_item("A1")
  last = rack.get_item(f"{chr(64 + record.rows)}{record.columns}")
  a = first.location + first.center()
  b = last.location + last.center()
  depth = DEPTHS[cfg_name]
  assert rack.num_items == record.columns * record.rows
  assert rack.get_size_x() == pytest.approx((record.x1 + record.x2) / 10)
  assert rack.get_size_z() == pytest.approx(max((record.z_max - record.z_start) / 10, 0))
  assert rack.get_size_y() == pytest.approx(depth)
  assert (a.x, depth - a.y, b.x, depth - b.y) == pytest.approx(
    (record.x1 / 10, record.y1 / 10, record.x2 / 10, record.y2 / 10)
  )
  assert (rack.z_start, rack.z_dispense, rack.z_max, rack.z_travel, rack.area) == (
    record.z_start,
    record.z_dispense,
    record.z_max,
    record.z_travel,
    record.area,
  )
