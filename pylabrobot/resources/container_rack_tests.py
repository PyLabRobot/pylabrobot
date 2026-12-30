import json
import unittest

from pylabrobot.resources.container_rack import ContainerRack
from pylabrobot.resources.resource import Resource
from pylabrobot.resources.resource_holder import ResourceHolder
from pylabrobot.resources.tube import Tube
from pylabrobot.resources.tube_rack import TubeRack
from pylabrobot.resources.utils import create_ordered_items_2d


class RackSerializationTests(unittest.TestCase):
  def _rack(self, klass):
    return klass(
      name="rack",
      size_x=127.76,
      size_y=85.48,
      size_z=51.5,
      ordered_items=create_ordered_items_2d(
        klass=ResourceHolder,
        num_items_x=4,
        num_items_y=3,
        dx=2.4,
        dy=10.2,
        dz=4.8,
        item_dx=31.0,
        item_dy=20.0,
        size_x=16.7,
        size_y=16.7,
        size_z=0.0,
        name_prefix="rack",
      ),
    )

  def test_positional_model_and_category(self):
    for cls in (TubeRack, ContainerRack):
      items = create_ordered_items_2d(
        klass=ResourceHolder,
        num_items_x=1,
        num_items_y=1,
        dx=1,
        dy=1,
        dz=1,
        item_dx=10,
        item_dy=10,
        size_x=1,
        size_y=1,
        size_z=0,
        name_prefix="rack",
      )
      rack: ContainerRack = cls("rack", 100, 100, 50, items, "model", "custom")
      self.assertEqual((rack.model, rack.category), ("model", "custom"))

  def test_saved_rack_loads_with_its_positions_and_contents(self):
    for klass in (ContainerRack, TubeRack):
      with self.subTest(klass=klass.__name__):
        rack = self._rack(klass)
        rack["B2"] = Tube(name="tube", size_x=10, size_y=10, size_z=40, max_volume=5000)
        loaded = Resource.deserialize(json.loads(json.dumps(rack.serialize())))
        self.assertIsInstance(loaded, klass)
        assert isinstance(loaded, ContainerRack)
        self.assertEqual(loaded, rack)
        self.assertEqual(loaded.get_container("B2").name, "tube")

  def test_rack_without_positions_is_refused(self):
    with self.assertRaises(ValueError):
      ContainerRack(name="rack", size_x=1, size_y=1, size_z=1)
