"""Tests for the drawer of a CLARIOstar on firmware 2.x, against the tested reader's replies."""

import unittest

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import (
  DRAWER_IN,
  DRAWER_OUT,
  ScriptedReader,
  commands,
  find_drawer_out_status,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses_tests import STATUS_MONITORING


class DrawerTests(unittest.IsolatedAsyncioTestCase):
  """Opening and closing."""

  async def test_open_waits_for_the_carrier_out(self):
    """The move, then status polled until the drawer is out (busy, then ready, as recorded); the
    reader detects no plate with the drawer out."""
    device = await make_device()
    self.assertFalse(await device.drawer.sense_drawer_open())
    self.assertTrue(await device.drawer.sense_plate_present())
    await device.drawer.open()
    self.assertEqual(commands(device.driver)[-1], DRAWER_OUT)
    self.assertTrue(device.drawer.drawer_open)
    self.assertFalse(await device.drawer.sense_plate_present())

  async def test_close(self):
    """The move in, then status polled until the drawer is in."""
    device = await make_device()
    reader = device.driver.io.respond  # type: ignore[attr-defined]
    assert isinstance(reader, ScriptedReader)
    reader.statuses, reader.position = [find_drawer_out_status()], 0
    reader.replace[DRAWER_IN] = STATUS_MONITORING
    self.assertTrue(await device.drawer.sense_drawer_open())

    def respond(payload: bytes) -> bytes:
      reply = reader(payload)
      if payload == DRAWER_IN:
        reader.statuses, reader.position = [STATUS_MONITORING], 0
      return reply

    device.driver.io.respond = respond  # type: ignore[attr-defined]
    await device.drawer.close()
    self.assertEqual(commands(device.driver)[-1], DRAWER_IN)
    self.assertFalse(device.drawer.drawer_open)


if __name__ == "__main__":
  unittest.main()
