"""Compare the MCA96 trough definition with the EVOware configuration snapshot."""

from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan.deck_geometry import resolve_deck_geometry
from pylabrobot.legacy.liquid_handling.backends.tecan.evoware_config import parse_carrier_cfg
from pylabrobot.resources.tecan.plate_carriers import MP_3Pos
from pylabrobot.resources.tecan.plates import Trough_300ml_MCA96
from pylabrobot.resources.tecan.tecan_decks import EVO200Deck


def test_trough_matches_evoware_snapshot():
  cfg_path = (
    Path(__file__).parents[2]
    / "legacy/liquid_handling/backends/tecan/test_data/evoware/Carrier.cfg"
  )
  expected = parse_carrier_cfg(cfg_path.read_text(encoding="latin-1")).labware_def(
    "Trough 300ml MCA96"
  )
  deck = EVO200Deck()
  carrier = MP_3Pos("carrier")
  deck.assign_child_resource(carrier, rails=10)
  trough = Trough_300ml_MCA96("trough")
  carrier[0] = trough
  _, _, _, actual = resolve_deck_geometry(trough)

  assert (actual.columns, actual.rows, actual.positions) == (
    expected.columns,
    expected.rows,
    expected.positions,
  )
  actual_positions = (actual.x1, actual.y1, actual.x2, actual.y2)
  expected_positions = (expected.x1, expected.y1, expected.x2, expected.y2)
  assert all(abs(a - e) <= 1 for a, e in zip(actual_positions, expected_positions))
  assert (actual.z_start, actual.z_dispense, actual.z_max, actual.z_travel, actual.area) == (
    expected.z_start,
    expected.z_dispense,
    expected.z_max,
    expected.z_travel,
    expected.area,
  )
