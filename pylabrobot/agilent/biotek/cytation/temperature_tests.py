"""Offline tests of the two Cytation 5 heater field layouts."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pylabrobot.agilent.biotek.cytation import Cytation5


class TestCytationTemperature(unittest.IsolatedAsyncioTestCase):
  """Heater targets can be reduced without requiring active cooling."""

  async def test_heating_range_and_passive_cooling(self):
    with patch("pylabrobot.agilent.biotek._reader.FTDI"):
      reader = Cytation5("reader", use_cam=False)
    with (
      patch.object(reader, "query_capability", new_callable=AsyncMock) as capability,
      patch.object(reader, "send_command", new_callable=AsyncMock) as command,
    ):
      capability.side_effect = lambda code: b"0" * 17 if code == 2126 else b"1402" + b"0" * 13
      await reader.set_temperature(37)
      command.assert_awaited_with("g", "370", timeout=40)
      await reader.set_temperature(25)
      command.assert_awaited_with("g", "250", timeout=40)
      await reader.set_temperature(65)
      command.assert_awaited_with("g", "650", timeout=40)
      await reader.set_temperature(30, gradient=2)
      command.assert_awaited_with("g", "302", timeout=40)
      await reader.stop_heating_or_cooling()
      command.assert_awaited_with("g", "000", timeout=40)
    self.assertTrue(reader.supports_heating)
    self.assertFalse(reader.supports_active_cooling)

  async def test_invalid_targets_do_not_send_commands(self):
    with patch("pylabrobot.agilent.biotek._reader.FTDI"):
      reader = Cytation5("reader", use_cam=False)
    with patch.object(reader, "send_command", new_callable=AsyncMock) as command:
      for target in (True, -1, 0, 65.01, float("nan"), float("inf")):
        with self.assertRaises(ValueError):
          await reader.set_temperature(target)
      command.assert_not_awaited()

  async def test_extended_temperature_fields(self):
    with patch("pylabrobot.agilent.biotek._reader.FTDI"):
      reader = Cytation5("reader", use_cam=False)
    with (
      patch.object(reader, "query_capability", new_callable=AsyncMock) as capability,
      patch.object(reader, "send_command", new_callable=AsyncMock) as command,
    ):
      capability.side_effect = lambda code: (
        b"1" + b"0" * 16 if code == 2126 else b"1402" + b"0" * 13
      )
      await reader.set_temperature(30.5, gradient=1.2)
      command.assert_awaited_with("g", "30512", timeout=40)

  async def test_fractional_target_rejected_by_integer_firmware(self):
    with patch("pylabrobot.agilent.biotek._reader.FTDI"):
      reader = Cytation5("reader", use_cam=False)
    reader.io = MagicMock()
    reader.io.stop = AsyncMock()
    with (
      patch.object(reader, "query_capability", new_callable=AsyncMock, return_value=b"0" * 17),
      patch.object(reader, "send_command", new_callable=AsyncMock) as command,
    ):
      with self.assertRaisesRegex(ValueError, "steps of 1.0"):
        await reader.set_temperature(30.5)
      command.assert_not_awaited()

  async def test_gradient_limits_and_missing_capability(self) -> None:
    with patch("pylabrobot.agilent.biotek._reader.FTDI"):
      reader = Cytation5("reader", use_cam=False)
    reader.io = MagicMock()
    reader.io.stop = AsyncMock()
    with (
      patch.object(reader, "query_capability", new_callable=AsyncMock) as capability,
      patch.object(reader, "send_command", new_callable=AsyncMock) as command,
    ):
      for descriptor, gradient in ((b"00", 1), (b"12", 3), (b"1?", 0), (b"10", 4)):
        with self.subTest(descriptor=descriptor, gradient=gradient):
          capability.side_effect = [b"0" * 17, descriptor + b"0" * 15]
          with self.assertRaises(ValueError):
            await reader.set_temperature(30, gradient=gradient)
      command.assert_not_awaited()
      capability.side_effect = [b"0" * 17, b"0" * 17]
      await reader.stop_heating_or_cooling()
      command.assert_awaited_once_with("g", "00", timeout=40)
