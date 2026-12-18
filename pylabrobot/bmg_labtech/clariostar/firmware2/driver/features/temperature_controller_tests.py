"""Tests for the temperature controller of a CLARIOstar on firmware 2.x, against the tested
reader's replies."""

import unittest

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import (
  INCUBATOR_MONITOR,
  INCUBATOR_OFF,
  INCUBATOR_ON_37,
  ScriptedReader,
  commands,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses_tests import (
  STATUS_MONITORING,
)

# Heating to 37.0 C: the bottom at 36.9, the top at 37.1; both reached.
STATUS_HEATING = bytes.fromhex("0105002600000500000000000007017101738000ee0000")


class TemperatureTests(unittest.IsolatedAsyncioTestCase):
  """Monitoring, heating and switching off."""

  async def test_measuring_starts_the_sensors(self):
    """The sensors are off after INIT: monitoring is started, as the tested reader was, and the
    reading comes once they report: bottom 20.6, top 21.7 C."""
    device = await make_device()
    controller = device.temperature_controller
    self.assertAlmostEqual(await controller.measure_temperature(), 21.15, delta=0.05)
    self.assertEqual(commands(device.driver)[-1], INCUBATOR_MONITOR)
    self.assertIn(await controller.measure_temperature("bottom"), (20.5, 20.6))  # as recorded
    self.assertEqual(await controller.measure_temperature("top"), 21.7)
    self.assertEqual(await controller.measure_humidity(), 23.8)
    self.assertEqual(commands(device.driver).count(INCUBATOR_MONITOR), 1)

  async def test_heating(self):
    """Heat to 37 C, wait for it, stop heating (monitoring on), switch off."""
    device = await make_device()
    reader = device.driver.io.respond  # type: ignore[attr-defined]
    assert isinstance(reader, ScriptedReader)
    reader.replace.update(
      {
        INCUBATOR_ON_37: STATUS_HEATING,
        INCUBATOR_MONITOR: STATUS_MONITORING,
        INCUBATOR_OFF: STATUS_MONITORING,
      }
    )
    controller = device.temperature_controller
    await controller.start_temperature_control(37.0)
    reader.statuses, reader.position = [STATUS_HEATING], 0
    self.assertEqual(await controller.wait_for_temperature(timeout=1), 37.0)
    status = await device.driver.request_status()
    self.assertTrue(status.heating)
    await controller.stop_temperature_control()
    await controller.stop_monitoring()
    self.assertEqual(
      commands(device.driver)[-3:], [INCUBATOR_ON_37, INCUBATOR_MONITOR, INCUBATOR_OFF]
    )
    self.assertIsNone(controller.target_temperature)

  async def test_the_firmware_range(self):
    """The tested reader's firmware takes 25-45 C; nothing is sent outside it."""
    device = await make_device()
    with self.assertRaisesRegex(ValueError, "25.0-45.0"):
      await device.temperature_controller.start_temperature_control(50.0)

  async def test_waiting_needs_a_target(self):
    """Without a target there is nothing to wait for."""
    device = await make_device()
    with self.assertRaises(RuntimeError):
      await device.temperature_controller.wait_for_temperature()


if __name__ == "__main__":
  unittest.main()
