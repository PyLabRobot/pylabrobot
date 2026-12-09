import unittest

from pylabrobot.resources.tecan.plates import TecanPlate
from pylabrobot.resources.tecan.tecan_resource import TipPositions
from pylabrobot.resources.tecan.tip_racks import TecanTipRack
from pylabrobot.resources.tecan.trash import TecanTrash


class TecanGeometryAttributesTests(unittest.TestCase):
  def test_plate_optional_geometry(self):
    default = TecanPlate("plate", 10, 10, 10, 1, 2, 3, 4, ordered_items={})
    self.assertIsNone(default.z_travel)
    self.assertIsNone(default.tip_positions)
    positions = TipPositions(columns=12, rows=8, x1=1, y1=2, x2=3, y2=4)
    plate = TecanPlate(
      "plate", 10, 10, 10, 1, 2, 3, 4, ordered_items={}, z_travel=0, tip_positions=positions
    )
    self.assertEqual(plate.z_travel, 0)
    self.assertEqual(plate.tip_positions, positions)

  def test_rack_optional_travel(self):
    default = TecanTipRack("rack", 10, 10, 10, 1, 2, 3, 4, ordered_items={})
    self.assertIsNone(default.z_travel)
    rack = TecanTipRack("rack", 10, 10, 10, 1, 2, 3, 4, ordered_items={}, z_travel=0)
    self.assertEqual(rack.z_travel, 0)

  def test_trash_optional_geometry(self):
    default = TecanTrash("trash", 10, 10, 10)
    for value in (
      default.z_start,
      default.z_dispense,
      default.z_max,
      default.z_travel,
      default.area,
      default.tip_positions,
    ):
      self.assertIsNone(value)
    positions = TipPositions(columns=1, rows=8, x1=1, y1=2, x2=3, y2=4)
    trash = TecanTrash(
      "trash",
      10,
      10,
      10,
      z_start=0,
      z_dispense=2,
      z_max=3,
      z_travel=4,
      area=5,
      tip_positions=positions,
    )
    self.assertEqual(
      (trash.z_start, trash.z_dispense, trash.z_max, trash.z_travel, trash.area), (0, 2, 3, 4, 5)
    )
    self.assertEqual(trash.tip_positions, positions)

  def test_tip_position_grid_dimensions_must_be_positive(self):
    for columns, rows in ((0, 1), (1, 0), (-1, 1)):
      with self.subTest(columns=columns, rows=rows):
        with self.assertRaises(ValueError):
          TipPositions(columns=columns, rows=rows, x1=0, y1=0, x2=1, y2=1)
