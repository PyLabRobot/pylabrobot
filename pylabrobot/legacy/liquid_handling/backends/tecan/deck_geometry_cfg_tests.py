"""Offline comparisons between PLR deck geometry and an EVOware Carrier.cfg snapshot."""

from pathlib import Path
from unittest.mock import patch

import pytest  # type: ignore[import-not-found]

from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.plates import DeepWell_96_Well
from pylabrobot.resources.tecan.tecan_decks import EVO200Deck
from pylabrobot.resources.tecan.tecan_resource import TipPositions
from pylabrobot.resources.tecan.tip_carriers import MCA96_Carrier_4_pos
from pylabrobot.resources.tecan.tip_creators import TecanTip
from pylabrobot.resources.tecan.tip_racks import (
  DiTi_50ul_MCA96,
  DiTi_200ul_MCA96,
  DiTi_1000ul_LiHa,
)
from pylabrobot.resources.tecan.wash import DiTi_Waste_3_Trough_Wash

DATA = Path(__file__).parent / "test_data"


@pytest.fixture(scope="module")
def cfg():
  """Carrier.cfg of an instrument whose labware was adjusted on the instrument."""
  return parse_carrier_cfg((DATA / "evoware/Carrier.cfg").read_text(encoding="latin-1"))


@pytest.fixture(scope="module")
def factory_cfg():
  """Carrier.cfg with Tecan's factory labware values."""
  return parse_carrier_cfg((DATA / "evoware_factory/Carrier.cfg").read_text(encoding="latin-1"))


def assert_positions(actual, expected):
  """Well positions agree to 0.1 mm (PLR sizes are floats, EVOware's are integers)."""
  got = (actual.x1, actual.y1, actual.x2, actual.y2)
  want = (expected.x1, expected.y1, expected.x2, expected.y2)
  assert all(abs(g - w) <= 1 for g, w in zip(got, want)), (got, want)


def tip_with_diameter(**kwargs):
  kwargs["diameter"] = 1.0
  return TecanTip(**kwargs)


def rack_on_carrier(factory):
  deck = EVO200Deck()
  carrier = MCA96_Carrier_4_pos("carrier")
  deck.assign_child_resource(carrier, rails=10)
  with patch("pylabrobot.resources.tecan.tip_creators.TecanTip", side_effect=tip_with_diameter):
    rack = factory("rack")
    carrier[0] = rack
    return resolve(rack)[3]


def resolve(resource):
  """Resolve using the resource-only API, without loading EVOware configuration."""
  from pylabrobot.legacy.liquid_handling.backends.tecan.deck_geometry import resolve_deck_geometry

  return resolve_deck_geometry(resource)


@pytest.mark.parametrize("plr_site,evoware_site", [(0, 2), (1, 1), (2, 0)])
def test_deepwell_grid_site_and_carrier(cfg, plr_site, evoware_site):
  deck = EVO200Deck()
  carrier = MP_3Pos("carrier")
  deck.assign_child_resource(carrier, rails=21)
  plate = DeepWell_96_Well("plate")
  carrier[plr_site] = plate
  grid, site, actual, _ = resolve(plate)
  expected = cfg.carrier("MP 3Pos")
  assert (grid, site) == (21, evoware_site)
  assert (actual.x, actual.y, actual.z) == (expected.x, expected.y, expected.z)
  assert actual.sites == expected.sites


def test_deepwell_well_centers_and_shape(cfg):
  deck = EVO200Deck()
  carrier = MP_3Pos("carrier")
  deck.assign_child_resource(carrier, rails=21)
  plate = DeepWell_96_Well("plate")
  carrier[0] = plate
  _, _, _, actual = resolve(plate)
  expected = cfg.labware_def("96 Well DeepWell")
  assert (actual.columns, actual.rows) == (expected.columns, expected.rows)
  assert_positions(actual, expected)
  assert actual.area == expected.area


@pytest.mark.xfail(
  strict=True, reason="DeepWell PLR z settings differ from this Carrier.cfg snapshot"
)
def test_deepwell_z_settings_match_snapshot(cfg):
  plate = DeepWell_96_Well("plate")
  expected = cfg.labware_def("96 Well DeepWell")
  assert (plate.z_start, plate.z_dispense, plate.z_max) == (
    expected.z_start,
    expected.z_dispense,
    expected.z_max,
  )


@pytest.mark.parametrize(
  "factory,name",
  [
    (MCA96_Carrier_4_pos, "MCA96 Carrier 4 pos"),
    (DiTi_Waste_3_Trough_Wash, "DiTi Waste 3 Trough + Wash"),
  ],
)
def test_carrier_records(cfg, factory, name):
  deck = EVO200Deck()
  carrier = factory("carrier")
  deck.assign_child_resource(carrier, rails=10)
  plate = DeepWell_96_Well("plate")
  carrier[0] = plate
  _, _, actual, _ = resolve(plate)
  expected = cfg.carrier(name)
  assert (actual.x, actual.y, actual.z) == (expected.x, expected.y, expected.z)
  assert actual.sites == expected.sites[: len(actual.sites)]


@pytest.mark.parametrize(
  "factory,name",
  [
    (DiTi_1000ul_LiHa, "DiTi 1000ul LiHa"),
    (DiTi_200ul_MCA96, "DiTi 200ul MCA96"),
    (DiTi_50ul_MCA96, "DiTi 50ul MCA96"),
  ],
)
def test_tip_lengths_and_shape(cfg, factory, name):
  actual = rack_on_carrier(factory)
  expected = cfg.labware_def(name)
  assert (actual.columns, actual.rows, actual.tip_length, actual.tip_volume) == (
    expected.columns,
    expected.rows,
    expected.tip_length,
    expected.tip_volume,
  )


def test_tip_position_grid(cfg):
  from pylabrobot.resources.tecan.plates import Trough_300ml_MCA96

  deck = EVO200Deck()
  carrier = MP_3Pos("carrier")
  deck.assign_child_resource(carrier, rails=10)
  trough = Trough_300ml_MCA96("trough")
  carrier[0] = trough
  trough.tip_positions = TipPositions(12, 8, 12.8, 75.5, 116.3, 8.0)
  _, _, _, actual = resolve(trough)
  expected = cfg.labware_def("Trough 300ml MCA96")
  assert (actual.columns, actual.rows, actual.positions) == (1, 8, 96)
  assert_positions(actual, expected)


@pytest.mark.parametrize(
  "factory,name",
  [
    pytest.param(
      DiTi_1000ul_LiHa,
      "DiTi 1000ul LiHa",
    ),
    pytest.param(
      DiTi_200ul_MCA96,
      "DiTi 200ul MCA96",
    ),
    pytest.param(
      DiTi_50ul_MCA96,
      "DiTi 50ul MCA96",
    ),
  ],
)
def test_tip_rack_positions_match_factory(factory_cfg, factory, name):
  actual = rack_on_carrier(factory)
  expected = factory_cfg.labware_def(name)
  assert_positions(actual, expected)
