"""Offline checks of wash geometry against EVOware records."""

from pathlib import Path

import pytest  # type: ignore[import-not-found]

from pylabrobot.legacy.liquid_handling.backends.tecan.deck_geometry import resolve_deck_geometry
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg
from pylabrobot.resources.tecan.tecan_decks import EVO200Deck
from pylabrobot.resources.tecan.wash import (
  DiTi_Waste_3_Trough_Wash,
  Wash_Station,
  Wash_Station_Cleaner_deep,
  Wash_Station_Cleaner_shallow,
  Wash_Station_Waste,
  Washstation_2Grid_DiTi_Waste,
)

DATA = Path(__file__).parents[2] / "legacy/liquid_handling/backends/tecan/test_data"


@pytest.mark.parametrize(
  "factory,site,name",
  [
    (Wash_Station_Cleaner_deep, 0, "Wash Station Cleaner deep"),
    (Wash_Station_Waste, 1, "Wash Station Waste"),
    (Wash_Station_Cleaner_shallow, 2, "Wash Station Cleaner shallow"),
  ],
)
def test_wash_labware_matches_factory(factory, site, name):
  cfg = parse_carrier_cfg((DATA / "evoware_factory/Carrier.cfg").read_text(encoding="latin-1"))
  deck = EVO200Deck()
  carrier = Wash_Station("carrier")
  deck.assign_child_resource(carrier, rails=10)
  resource = factory("wash")
  carrier[site] = resource
  actual = resolve_deck_geometry(resource)[3]
  expected = cfg.labware_def(name)
  assert (actual.x1, actual.y1, actual.x2, actual.y2) == (
    expected.x1,
    expected.y1,
    expected.x2,
    expected.y2,
  )
  assert (actual.z_max, actual.z_start, actual.z_dispense, actual.z_travel, actual.area) == (
    expected.z_max,
    expected.z_start,
    expected.z_dispense,
    expected.z_travel,
    expected.area,
  )
  assert (actual.columns, actual.rows) == (expected.columns, expected.rows)


def test_chute_matches_selected_factory_snapshot():
  cfg = parse_carrier_cfg((DATA / "evoware_factory/Carrier.cfg").read_text(encoding="latin-1"))
  deck = EVO200Deck()
  carrier = DiTi_Waste_3_Trough_Wash("carrier")
  deck.assign_child_resource(carrier, rails=10)
  resource = Washstation_2Grid_DiTi_Waste("chute")
  assert resource.z_max is None
  assert resource.z_travel is None
  expected = cfg.labware_def("Washstation 2Grid DiTi Waste")
  resource.z_max = expected.z_max
  resource.z_start = expected.z_start
  resource.z_dispense = expected.z_dispense
  resource.z_travel = expected.z_travel
  carrier[0] = resource
  actual = resolve_deck_geometry(resource)[3]
  expected = cfg.labware_def("Washstation 2Grid DiTi Waste")
  assert (actual.x1, actual.y1, actual.x2, actual.y2) == (
    expected.x1,
    expected.y1,
    expected.x2,
    expected.y2,
  )
  assert (actual.z_max, actual.z_start, actual.z_dispense, actual.z_travel, actual.area) == (
    expected.z_max,
    expected.z_start,
    expected.z_dispense,
    expected.z_travel,
    expected.area,
  )
  assert (actual.columns, actual.rows) == (expected.columns, expected.rows)


def test_chute_position_count_matches_factory():
  cfg = parse_carrier_cfg((DATA / "evoware_factory/Carrier.cfg").read_text(encoding="latin-1"))
  deck = EVO200Deck()
  carrier = DiTi_Waste_3_Trough_Wash("carrier")
  deck.assign_child_resource(carrier, rails=10)
  resource = Washstation_2Grid_DiTi_Waste("chute")
  resource.z_max = resource.z_start = resource.z_dispense = 860
  resource.z_travel = 810
  carrier[0] = resource
  assert (
    resolve_deck_geometry(resource)[3].positions
    == cfg.labware_def("Washstation 2Grid DiTi Waste").positions
  )
