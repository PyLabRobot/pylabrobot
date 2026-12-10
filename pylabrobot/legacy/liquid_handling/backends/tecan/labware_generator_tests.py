"""Round-trip EVOware labware definitions through generated PLR resources."""

from dataclasses import replace
from pathlib import Path

import pytest  # type: ignore[import-not-found]

from pylabrobot.legacy.liquid_handling.backends.tecan.deck_geometry import resolve_deck_geometry
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg
from pylabrobot.resources.carrier import Carrier
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.tecan_decks import EVO200Deck
from pylabrobot.resources.tecan.tip_carriers import DiTi_3Pos, DiTi_SBS_4_Pos_MCA96
from pylabrobot.resources.tecan.trash import TecanTrash
from pylabrobot.resources.tecan.wash import DiTi_Waste_3_Trough_Wash

CFG = Path(__file__).parent / "test_data/evoware/Carrier.cfg"
LABWARE = [
  ("DiTi 200ul MCA96", "DiTi_200ul_MCA96"),
  ("DiTi 50ul MCA96", "DiTi_50ul_MCA96"),
  ("DiTi 1000ul LiHa", "DiTi_1000ul_LiHa"),
  ("96 Well DeepWell", "_96_Well_DeepWell"),
  ("Wash Station Waste", "Wash_Station_Waste"),
  ("Wash Station Cleaner shallow", "Wash_Station_Cleaner_shallow"),
  ("Washstation 2Grid DiTi Waste", "Washstation_2Grid_DiTi_Waste"),
  ("Trough 300ml MCA96", "Trough_300ml_MCA96"),
  ("Wash Station Cleaner deep", "Wash_Station_Cleaner_deep"),
]


@pytest.fixture(scope="module")
def generated():
  """Compile selected factory functions from an instrument configuration."""
  from tools.make_resources.tc.generate_labware import generate

  text = CFG.read_text(encoding="latin-1")
  namespace: dict = {}
  for name, _ in LABWARE:
    depth = (
      92
      if name == "Wash Station Waste"
      else 71
      if "Cleaner" in name
      else 93
      if "Waste" in name
      else 88.5
      if "LiHa" in name
      else 85.5
    )
    source = generate(text, names=[name], site_depth=depth)
    exec(compile(source, "<generated labware>", "exec"), namespace)  # noqa: S102
  return parse_carrier_cfg(text), namespace


@pytest.mark.parametrize("name,function_name", LABWARE)
def test_generated_labware_round_trip(generated, name, function_name):
  cfg, namespace = generated
  labware = namespace[function_name]("labware")
  deck = EVO200Deck()
  carrier: Carrier
  if "Waste" in name or "Cleaner" in name:
    carrier = DiTi_Waste_3_Trough_Wash("carrier")
    site_index = 5 if name == "Wash Station Waste" else 6 if "Cleaner" in name else 0
  elif "MCA96" in name:
    carrier = DiTi_SBS_4_Pos_MCA96("carrier")
    site_index = 0
  elif "LiHa" in name:
    carrier = DiTi_3Pos("carrier")
    site_index = 0
  else:
    carrier = MP_3Pos("carrier")
    site_index = 0
  grid = 5
  deck.assign_child_resource(carrier, rails=grid)
  site = carrier[site_index]
  site.assign_child_resource(labware)

  actual_grid, actual_site, _, actual = resolve_deck_geometry(labware)
  expected = cfg.labware_def(name)
  assert (actual_grid, actual_site) == (grid, len(carrier.sites) - 1 - site_index)
  for actual_pos, expected_pos in zip(
    (actual.x1, actual.y1, actual.x2, actual.y2),
    (expected.x1, expected.y1, expected.x2, expected.y2),
  ):
    assert abs(actual_pos - expected_pos) <= 1
  assert (
    replace(
      actual,
      name=expected.name,
      x1=expected.x1,
      y1=expected.y1,
      x2=expected.x2,
      y2=expected.y2,
    )
    == expected
  )


def test_generate_only_selected_names(generated):
  _, namespace = generated
  assert all(function_name in namespace for _, function_name in LABWARE)
  assert "DiTi_10ul_LiHa" not in namespace


def test_rejection_report_continues_after_unsupported_records():
  from tools.make_resources.tc.generate_labware import rejection_report

  text = (CFG.parent.parent / "evoware_factory/Carrier.cfg").read_text(encoding="latin-1")
  report = rejection_report(text, ["Systemliquid", "DiTi 1000ul LiHa", "not present"])
  assert set(report) == {"Systemliquid", "not present"}
  assert "No allowed site depth" in report["Systemliquid"]
  assert "not present" in report["not present"]


def test_site_depth_override_and_trash():
  from tools.make_resources.tc.generate_labware import generate

  source = generate(CFG.read_text(encoding="latin-1"), ["Wash Station Waste"], site_depth=71)
  namespace: dict = {}
  exec(compile(source, "<generated>", "exec"), namespace)  # noqa: S102
  waste = namespace["Wash_Station_Waste"]("waste")
  assert isinstance(waste, TecanTrash)
  assert waste.get_size_y() == 71
  assert waste.tip_positions is not None
  assert waste.tip_positions.count == 1
