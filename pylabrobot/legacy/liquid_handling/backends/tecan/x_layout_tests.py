import unittest

from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import EVOBackend
from pylabrobot.legacy.liquid_handling.backends.tecan.x_layout import (
  EVO_ARMS,
  EVO_SEPARATIONS,
  evo_planner,
  installed_layout,
)


class InstalledLayoutTests(unittest.TestCase):
  def test_all_arms(self):
    specs, separations = installed_layout(["liha", "mca", "roma"])
    self.assertEqual(specs, EVO_ARMS)
    self.assertEqual(separations, EVO_SEPARATIONS)

  def test_neighbours_keep_their_separation(self):
    specs, separations = installed_layout(["mca", "roma"])
    self.assertEqual([s.name for s in specs], ["mca", "roma"])
    self.assertEqual(separations, (2440,))
    specs, separations = installed_layout(["liha", "mca"])
    self.assertEqual(separations, (2200,))

  def test_single_arm_has_no_separation(self):
    specs, separations = installed_layout(["mca"])
    self.assertEqual([s.name for s in specs], ["mca"])
    self.assertEqual(separations, ())
    self.assertEqual(
      [a.name for a in evo_planner(specs=specs, separations=separations).arms], ["mca"]
    )

  def test_unmeasured_pair_is_refused(self):
    with self.assertRaisesRegex(ValueError, "liha.*roma"):
      installed_layout(["liha", "roma"])

  def test_unknown_arm_is_refused(self):
    with self.assertRaises(ValueError):
      installed_layout(["mca", "pnp"])


class BackendCoordinatorLayoutTests(unittest.TestCase):
  def test_arms_known_to_be_absent_are_left_out(self):
    backend = EVOBackend()
    backend._liha_connected, backend._mca_connected, backend._roma_connected = False, True, True
    names = [arm.name for arm in backend.x_coordinator().planner.arms]
    self.assertEqual(names, ["mca", "roma"])

  def test_before_setup_all_arms_are_planned(self):
    names = [arm.name for arm in EVOBackend().x_coordinator().planner.arms]
    self.assertEqual(names, ["liha", "mca", "roma"])


if __name__ == "__main__":
  unittest.main()
