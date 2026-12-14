import asyncio
import unittest
from unittest.mock import AsyncMock, call

from pylabrobot.io.serial import Serial
from pylabrobot.qinstruments.bioshake import BioShake, BioShake5000Elm


class TestBioShakeReset(unittest.TestCase):
  def test_reset_completes_when_q1_initialization_succeeds(self) -> None:
    bioshake = BioShake.__new__(BioShake)
    bioshake.io = AsyncMock()
    bioshake.io.readline = AsyncMock(return_value=b"Initialization successfully completed.\r\n")

    asyncio.run(bioshake.reset())

    bioshake.io.write.assert_awaited_once_with(b"resetDevice\r")


class TestBioShake5000Elm(unittest.IsolatedAsyncioTestCase):
  def setUp(self) -> None:
    self.bioshake = BioShake5000Elm(name="test_bioshake", port="test-port")
    self.serial = AsyncMock(spec=Serial)
    self.bioshake.io = self.serial

  async def test_read_only_status_and_limits(self) -> None:
    self.serial.readline.side_effect = [
      b"3\r\n",
      b"0.000000\r\n",
      b"3\r\n",
      b"200.000000\r\n",
      b"5000.000000\r\n",
      b"1\r\n",
      b"30\r\n",
    ]

    self.assertEqual(await self.bioshake.request_shake_state(), "home")
    self.assertEqual(await self.bioshake.request_current_speed_rpm(), 0)
    self.assertEqual(await self.bioshake.request_elm_state(), "unlocked")
    self.assertEqual(await self.bioshake.request_shake_speed_limits_rpm(), (200, 5000))
    self.assertEqual(await self.bioshake.request_shake_ramp_limits(), (1, 30))
    self.assertEqual(
      self.serial.write.await_args_list,
      [
        call(b"getShakeState\r"),
        call(b"getShakeActualSpeed\r"),
        call(b"getElmState\r"),
        call(b"getShakeMinRpm\r"),
        call(b"getShakeMaxRpm\r"),
        call(b"getShakeAccelerationMin\r"),
        call(b"getShakeAccelerationMax\r"),
      ],
    )

  async def test_unknown_shaker_state_does_not_report_home(self) -> None:
    self.serial.readline.return_value = b"91\r\n"
    with self.assertRaisesRegex(RuntimeError, "Unknown BioShake shaker state"):
      await self.bioshake.request_shake_state()
