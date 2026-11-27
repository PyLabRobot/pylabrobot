import json
import re
import unittest

from pylabrobot.resources import Coordinate, Deck
from pylabrobot.resources.tecan.plate_carriers import TecanPlateCarrier
from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tecan_decks import TecanDeck
from pylabrobot.resources.tecan.tip_carriers import TecanTipCarrier
from pylabrobot.resources.tecan.tip_creators import TecanTip, TipType
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tecan.trash import TecanTrash, Trash_Container
from pylabrobot.resources.carrier import PlateHolder, ResourceHolder, create_homogeneous_resources
from pylabrobot.resources.tip_rack import TipSpot
from pylabrobot.resources.utils import create_ordered_items_2d
from pylabrobot.resources.well import Well


def _tip(name: str) -> TecanTip:
  return TecanTip(
    name=name,
    diameter=7.9,
    has_filter=True,
    size_z=-5.0,
    maximal_volume=210.0,
    tip_type=TipType.DITI,
  )


def _deck() -> TecanDeck:
  deck = TecanDeck(num_rails=30, size_x=940, size_y=780, size_z=765)
  deck.assign_child_resource(Trash_Container(name="trash"), rails=2)

  plate_carrier = TecanPlateCarrier(
    name="plate_carrier",
    size_x=149.0,
    size_y=380.0,
    size_z=6.9,
    off_x=11.0,
    off_y=51.0,
    roma_x=1835,
    roma_y=388,
    roma_z_safe=946,
    roma_z_end=2475,
    sites=create_homogeneous_resources(
      klass=PlateHolder,
      locations=[Coordinate(10.0, 99.5, 6.9)],
      resource_size_x=127.0,
      resource_size_y=85.5,
      name_prefix="plate_carrier",
      pedestal_size_z=0,
    ),
  )
  deck.assign_child_resource(plate_carrier, rails=7)
  plate_carrier[0] = TecanPlate(
    name="plate",
    size_x=127.0,
    size_y=85.5,
    size_z=40.0,
    z_start=1670.0,
    z_dispense=1690.0,
    z_max=2060.0,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      Well,
      num_items_x=12,
      num_items_y=8,
      dx=10.0,
      dy=7.0,
      dz=1.0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=8.0,
      size_y=8.0,
      size_z=38.0,
      name_prefix="plate",
    ),
  )

  tip_carrier = TecanTipCarrier(
    name="tip_carrier",
    size_x=149.0,
    size_y=380.0,
    size_z=4.5,
    off_x=11.0,
    off_y=51.0,
    sites=create_homogeneous_resources(
      klass=ResourceHolder,
      locations=[Coordinate(10.0, 3.5, 4.5)],
      resource_size_x=128.0,
      resource_size_y=86.0,
      name_prefix="tip_carrier",
    ),
  )
  deck.assign_child_resource(tip_carrier, rails=15)
  tip_carrier[0] = TecanTipRack(
    name="tip_rack",
    size_x=128.2,
    size_y=86.8,
    size_z=30.0,
    z_start=1360.0,
    z_dispense=1360.0,
    z_max=1660.0,
    area=33.2,
    ordered_items=create_ordered_items_2d(
      TipSpot,
      num_items_x=12,
      num_items_y=8,
      dx=10.1,
      dy=7.4,
      dz=-5.0,
      item_dx=9.0,
      item_dy=9.0,
      size_x=9.0,
      size_y=9.0,
      make_tip=_tip,
      name_prefix="tip_rack",
    ),
  )
  return deck


def _json(deck: Deck) -> str:
  """The deck's JSON, without the counter each `serialize` call appends to prototype tip names."""
  return re.sub(r'#\d+"', '#"', json.dumps(deck.serialize()))


class TecanDeckSerializationTests(unittest.TestCase):
  """A Tecan deck saved to JSON loads back with its Tecan-specific attributes."""

  def setUp(self) -> None:
    self.deck = _deck()
    self.loaded = Deck.deserialize(json.loads(json.dumps(self.deck.serialize())))

  def test_round_trip_is_equal(self):
    self.assertIsInstance(self.loaded, TecanDeck)
    self.assertEqual(_json(self.loaded), _json(self.deck))

  def test_wash_station_is_not_duplicated(self):
    names = [c.name for c in self.loaded.children]
    self.assertEqual(names.count("wash_station"), 1)

  def test_carrier_offsets_and_roma_positions_survive(self):
    carrier = self.loaded.get_resource("plate_carrier")
    assert isinstance(carrier, TecanPlateCarrier)
    self.assertEqual((carrier.off_x, carrier.off_y), (11.0, 51.0))
    self.assertEqual(
      (carrier.roma_x, carrier.roma_y, carrier.roma_z_safe, carrier.roma_z_end),
      (1835, 388, 946, 2475),
    )
    tip_carrier = self.loaded.get_resource("tip_carrier")
    assert isinstance(tip_carrier, TecanTipCarrier)
    self.assertEqual((tip_carrier.off_x, tip_carrier.off_y), (11.0, 51.0))

  def test_z_heights_survive(self):
    plate = self.loaded.get_resource("plate")
    assert isinstance(plate, TecanPlate)
    self.assertEqual(
      (plate.z_start, plate.z_dispense, plate.z_max, plate.area), (1670, 1690, 2060, 33.2)
    )
    rack = self.loaded.get_resource("tip_rack")
    assert isinstance(rack, TecanTipRack)
    self.assertEqual(
      (rack.z_start, rack.z_dispense, rack.z_max, rack.area), (1360, 1360, 1660, 33.2)
    )

  def test_trash_survives(self):
    self.assertIsInstance(self.loaded.get_trash_area(), TecanTrash)

  def test_tips_keep_their_tecan_type(self):
    rack = self.loaded.get_resource("tip_rack")
    assert isinstance(rack, TecanTipRack)
    tip = rack.get_item("A1").get_tip()
    assert isinstance(tip, TecanTip)
    self.assertEqual(tip.tip_type, TipType.DITI)
    self.assertEqual(tip.get_size_z(), -5.0)

  def test_positions_survive(self):
    for name in ("trash", "plate_carrier", "tip_carrier", "plate", "tip_rack"):
      with self.subTest(resource=name):
        self.assertEqual(
          self.loaded.get_resource(name).get_location_wrt(self.loaded),
          self.deck.get_resource(name).get_location_wrt(self.deck),
        )
    loaded_rack = self.loaded.get_resource("tip_rack")
    rack = self.deck.get_resource("tip_rack")
    assert isinstance(loaded_rack, TecanTipRack) and isinstance(rack, TecanTipRack)
    self.assertEqual(
      loaded_rack.get_item("A1").get_location_wrt(self.loaded),
      rack.get_item("A1").get_location_wrt(self.deck),
    )


if __name__ == "__main__":
  unittest.main()
