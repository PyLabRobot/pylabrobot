"""Tests for absorbance on a CLARIOstar on firmware 2.x.  The recorded read is replayed in
``master_tests``; these check the arguments and the spectrum's RUN."""

import unittest
from typing import List
from unittest import mock

from pylabrobot.bmg_labtech.clariostar.firmware2.device_tests import make_device
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.measurement import (
  MeasurementSettings,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master_tests import commands


class ArgumentTests(unittest.IsolatedAsyncioTestCase):
  """What a read refuses before anything is sent."""

  async def test_wavelengths(self):
    """1-8 wavelengths of 220-1000 nm; a spectrum's step dividing its range."""
    device = await make_device()
    sent = len(commands(device.driver))
    for wavelengths in ([], [200], [450] * 9, [1100]):
      with self.subTest(wavelengths=wavelengths):
        with self.assertRaises(ValueError):
          await device.absorbance.measure(wavelengths)
    with self.assertRaises(ValueError):
      await device.absorbance.measure_spectrum(400, 410, 3)
    with self.assertRaises(ValueError):
      MeasurementSettings(settling_time=2.0)
    self.assertEqual(len(commands(device.driver)), sent)

  async def test_reading_order_reaches_the_run(self):
    """Column by column from the bottom right, one direction: the reading-mode bits."""
    device = await make_device()
    sent: List[bytes] = []

    async def run_measurement(parameters: bytes, *, timeout: float):
      sent.append(parameters)
      raise RuntimeError("stop here")

    settings = MeasurementSettings(
      corner="bottom_right", reading_direction="column_major", bidirectional=False
    )
    with mock.patch.object(device.driver, "run_measurement", run_measurement):
      with self.assertRaisesRegex(RuntimeError, "stop here"):
        await device.absorbance.measure([450], measurement_settings=settings)
    self.assertEqual(sent[0][66], 0x02 | 0x08 | 0x20 | 0x40 | 0x80)

  async def test_spectrum_run(self):
    """A spectrum is a RUN with no discrete wavelengths: start, stop and step in 0.1 nm."""
    device = await make_device()
    sent: List[bytes] = []

    async def run_absorbance_spectrum(parameters: bytes, *, timeout: float):
      sent.append(parameters)
      raise RuntimeError("stop here")

    with mock.patch.object(device.driver, "run_absorbance_spectrum", run_absorbance_spectrum):
      with self.assertRaisesRegex(RuntimeError, "stop here"):
        await device.absorbance.measure_spectrum(300, 700, 2)
    self.assertEqual(sent[0][104:111], bytes.fromhex("000bb81b580014"))


if __name__ == "__main__":
  unittest.main()
