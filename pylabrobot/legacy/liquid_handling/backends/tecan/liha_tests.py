"""LiHa command plans vs. EVOware run logs (golden tests, offline).

Geometry comes from the instrument's EVOware configuration (``test_data/evoware``);
expected commands come from ``test_data/liha_logs`` (C5 traffic extracted from
``AuditTrail/log/EVO_*.LOG``).
"""

import json
import unittest
from pathlib import Path

from pylabrobot.legacy.liquid_handling.backends.tecan import evoware_config, liha

DATA = Path(__file__).parent / "test_data"

# The instrument's wash station: carrier "DiTi Waste 3 Trough + Wash" at grid 1
# (flushLiHa.esc: Wash(255,1,1,1,0,...) = waste grid 1 site 1, cleaner grid 1 site 0), and its DiTi
# waste chute (DropDITI(255,1,6,...) in every LiHa script on the instrument = grid 1, site index 6).
WASH_WASTE = liha.LihaSite(1, 1, "DiTi Waste 3 Trough + Wash", "Wash Station Waste")
DITI_WASTE = liha.LihaSite(1, 6, "DiTi Waste 3 Trough + Wash", "Washstation 2Grid DiTi Waste")


def geometry():
  return liha.LihaGeometry(evoware_config.load(DATA / "evoware"), z_range=2100)


class LihaMachineTests(unittest.TestCase):
  def test_dilutor_sizes_and_volume_validation(self):
    for size in (25, 50, 100, 250, 500, 1000, 2500, 5000):
      with self.subTest(size=size):
        m = liha.LihaMachine(8, -500, size, 3000, 900)
        self.assertEqual(m.steps_per_ul * size, 3000)
        m.validate_volume(size)
        for volume in (0, -1, size + 1, float("nan"), float("inf")):
          with self.assertRaises(ValueError):
            m.validate_volume(volume)
        m.validate_speed(liha.DILUTOR_SIZES[size].max_speed)
        with self.assertRaises(ValueError):
          m.validate_speed(liha.DILUTOR_SIZES[size].max_speed + 1)
        with self.assertRaises(ValueError):
          m.validate_speed(liha.DILUTOR_SIZES[size].max_breakoff_speed + 1, breakoff=True)

  def test_500ul_dilutor_refuses_1000ul_volume_and_speed(self):
    m = liha.LihaMachine(8, -500, 500, 3000, 900)
    self.assertEqual(m.steps_per_ul, 6)
    with self.assertRaises(ValueError):
      m.validate_volume(600)
    with self.assertRaises(ValueError):
      m.validate_speed(600)  # fine for 1000 uL (max 833), too fast for 500 uL (max 417)

  def test_unsupported_size(self):
    with self.assertRaises(ValueError):
      liha.LihaMachine(8, -500, 750, 3000, 900).validate_volume(10)

  def test_backend_explicit_size(self):
    from pylabrobot.legacy.liquid_handling.backends.tecan.EVO_backend import EVOBackend
    from pylabrobot.resources import EVO200Deck

    backend = EVOBackend(liha_dilutor_volume=500)
    backend._num_channels = 8
    backend._z_range = 2100
    backend.set_deck(EVO200Deck())
    self.assertEqual(backend._liha_geometry().machine.steps_per_ul, 6)

  def test_from_evoware_inf(self):
    m = geometry().machine
    self.assertEqual(
      (m.tip_count, m.tip_offset, m.dilutor_volume, m.diluter_steps, m.wash_max_speed),
      (8, -500, 1000, 3000, 900),
    )
    self.assertEqual(m.steps_per_ul, 3)
    self.assertEqual(liha.plunger_speed(m, 900), 5400)
    self.assertEqual(liha.plunger_speed(m, 70), 420)


class LihaGeometryTests(unittest.TestCase):
  def test_wash_waste_position(self):
    geo = geometry()
    self.assertEqual(geo.xy(WASH_WASTE), liha.Position(-18, 748, 90))
    self.assertEqual(geo.z(WASH_WASTE, "z_travel"), 690)

  def test_bad_site(self):
    geo = geometry()
    with self.assertRaises(ValueError):
      geo.xy(liha.LihaSite(1, 8, WASH_WASTE.carrier, WASH_WASTE.labware))
    with self.assertRaises(KeyError):
      geo.xy(liha.LihaSite(1, 1, "no such carrier", WASH_WASTE.labware))


class LihaWashTests(unittest.TestCase):
  def test_matches_evoware_flush(self):
    fixture = json.loads((DATA / "liha_logs" / "wash_12ml_8ml_grid1.json").read_text())
    expected = liha.normalize_log([cmd for cmd, *_ in fixture["pairs"]])
    got = liha.plan_strings(liha.plan_wash(geometry(), WASH_WASTE))
    self.assertEqual(got, expected)

  def test_delay_is_a_host_wait_before_the_air_gap(self):
    plan = liha.plan_wash(geometry(), WASH_WASTE, waste_delay_ms=50)
    names = [c for c, _ in plan.commands]
    self.assertEqual(plan.commands[names.index("WAIT")], ("WAIT", [50]))
    self.assertEqual(names[names.index("WAIT") + 1 :], ["SHZ", "SEP", "PPR", "RTS"])

  def test_volume_must_be_whole_strokes(self):
    with self.assertRaises(ValueError):
      liha.plan_wash(geometry(), WASH_WASTE, waste_volume_ml=12.5)
    with self.assertRaises(ValueError):
      liha.plan_wash(geometry(), WASH_WASTE, waste_volume_ml=0)
    plan = liha.plan_wash(geometry(), WASH_WASTE, waste_volume_ml=3)
    self.assertEqual(sum(1 for c, p in plan.commands if c == "PPR" and p[0] == 3000), 3)

  def test_channel_subset(self):
    plan = liha.plan_wash(geometry(), WASH_WASTE, waste_volume_ml=1, channels=[0, 7])
    ppr = next(p for c, p in plan.commands if c == "PPR")
    self.assertEqual(ppr, [3000, None, None, None, None, None, None, 3000])
    self.assertEqual(liha.format_command("PPR", ppr), "PPR3000,,,,,,,3000")
    with self.assertRaises(ValueError):
      liha.plan_wash(geometry(), WASH_WASTE, channels=[8])


if __name__ == "__main__":
  unittest.main()
