"""Tests for the shaker of a CLARIOstar on firmware 2.x."""

import unittest

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.shaker import Shaker
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master import CommandId
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import commands


class BuildTests(unittest.TestCase):
  """The IdleMoveCommand fields: Voyager's CLARIOstar modes (orbital 3, double orbital 4, linear
  8), speed code rpm / 100 - 1, duration, pause times."""

  def test_patterns(self):
    """Orbital 300 rpm 10 s as Voyager sends it; the other patterns' modes."""
    self.assertEqual(Shaker.build_shake("orbital", 300, 10), bytes.fromhex("0302000a00000000"))
    self.assertEqual(Shaker.build_shake("double_orbital", 500, 5)[:2], bytes([4, 4]))
    self.assertEqual(Shaker.build_shake("linear", 200, 5), bytes.fromhex("0801000500000000"))

  def test_long_shakes_pause(self):
    """From 300 s Voyager pauses 1 s every 59 s."""
    self.assertEqual(Shaker.build_shake("orbital", 300, 600), bytes.fromhex("030202580001003b"))

  def test_invalid(self):
    """An unknown pattern, a speed not in 100 rpm steps, a duration of 0."""
    for pattern, speed, duration in (("round", 300, 5), ("orbital", 250, 5), ("orbital", 300, 0)):
      with self.subTest(pattern=pattern, speed=speed, duration=duration):
        with self.assertRaises(ValueError):
          Shaker.build_shake(pattern, speed, duration)  # type: ignore[arg-type]


class ShakeTests(unittest.IsolatedAsyncioTestCase):
  """Shaking on a set-up reader."""

  async def test_the_firmware_limits(self):
    """Above 700 rpm or 3600 s the tested reader's firmware refuses; nothing is sent."""
    device = await make_device()
    sent = len(commands(device.driver))
    with self.assertRaisesRegex(ValueError, "700 rpm"):
      await device.shaker.shake("orbital", 800, 5)
    with self.assertRaisesRegex(ValueError, "1-3600 s"):
      await device.shaker.shake("orbital", 300, 4000)
    self.assertEqual(len(commands(device.driver)), sent)

  async def test_shake(self):
    """The command goes out; the shaker waits until the reader is idle."""
    device = await make_device()
    reader = device.driver.io.respond  # type: ignore[attr-defined]
    reader.replace[bytes([CommandId.IDLE_MOVE]) + Shaker.build_shake("orbital", 300, 5)] = (
      reader.statuses[-1]
    )
    await device.shaker.shake("orbital", 300, 5)
    self.assertEqual(commands(device.driver)[-1], bytes.fromhex("270302000500000000"))


if __name__ == "__main__":
  unittest.main()
