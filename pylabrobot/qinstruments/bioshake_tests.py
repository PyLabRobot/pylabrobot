import asyncio
import unittest
from unittest.mock import AsyncMock, call, patch

from pylabrobot.io.serial import Serial
from pylabrobot.qinstruments.bioshake import BioShake5000Elm, BioShakeQ1


class TestBioShakeReset(unittest.TestCase):
  def test_reset_completes_when_q1_initialization_succeeds(self) -> None:
    bioshake = BioShakeQ1(name="test_q1", port="test-port")
    transport = AsyncMock(spec=Serial)
    bioshake.io = transport
    transport.readline.side_effect = [
      b"ok\r\n",
      b"[ Beginning initialization... ]\r\n",
      b"Initialization successfully completed.\r\n",
    ]

    asyncio.run(bioshake.reset())

    transport.write.assert_awaited_once_with(b"resetDevice\r")
    self.assertEqual(transport.readline.await_count, 3)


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

  @patch("pylabrobot.qinstruments.bioshake.asyncio.sleep", new_callable=AsyncMock)
  async def test_clamp_shake_stop_and_release(self, _sleep) -> None:
    exchanges = [
      (b"getElmState\r", b"3\r\n"),
      (b"getShakeState\r", b"3\r\n"),
      (b"setElmLockPos\r", b"ok\r\n"),
      (b"getElmState\r", b"1\r\n"),
      (b"getShakeMinRpm\r", b"200.000000\r\n"),
      (b"getShakeMaxRpm\r", b"5000.000000\r\n"),
      (b"getShakeAccelerationMin\r", b"1\r\n"),
      (b"getShakeAccelerationMax\r", b"30\r\n"),
      (b"setShakeTargetSpeed400\r", b"ok\r\n"),
      (b"setShakeAcceleration1\r", b"ok\r\n"),
      (b"shakeOn\r", b"ok\r\n"),
      (b"getShakeState\r", b"0\r\n"),
      (b"getShakeAccelerationMin\r", b"1\r\n"),
      (b"getShakeAccelerationMax\r", b"30\r\n"),
      (b"setShakeAcceleration1\r", b"ok\r\n"),
      (b"shakeOff\r", b"ok\r\n"),
      (b"getShakeState\r", b"2\r\n"),
      (b"getShakeState\r", b"7\r\n"),
      (b"getShakeState\r", b"3\r\n"),
      (b"getElmState\r", b"1\r\n"),
      (b"getShakeState\r", b"3\r\n"),
      (b"setElmUnlockPos\r", b"ok\r\n"),
      (b"getElmState\r", b"3\r\n"),
    ]
    self.serial.readline.side_effect = [reply for _, reply in exchanges]

    await self.bioshake.lock_plate()
    await self.bioshake.shake(speed=400, duration=1)
    await self.bioshake.unlock_plate()

    self.assertEqual(self.serial.write.await_args_list, [call(command) for command, _ in exchanges])
    self.assertEqual(self.serial.temporary_timeout.call_args_list[2], call(4))
    self.assertEqual(self.serial.temporary_timeout.call_args_list[15], call(9))
    self.assertEqual(self.serial.temporary_timeout.call_args_list[21], call(4))

  async def test_unlock_is_blocked_while_braking(self) -> None:
    self.serial.readline.side_effect = [b"1\r\n", b"2\r\n"]

    with self.assertRaisesRegex(RuntimeError, "at home"):
      await self.bioshake.unlock_plate()

    self.assertEqual(
      self.serial.write.await_args_list, [call(b"getElmState\r"), call(b"getShakeState\r")]
    )

  async def test_repeated_unlock_at_home_sends_no_motion(self) -> None:
    self.serial.readline.side_effect = [b"3\r\n", b"3\r\n"]
    await self.bioshake.unlock_plate()
    self.assertEqual(
      self.serial.write.await_args_list, [call(b"getElmState\r"), call(b"getShakeState\r")]
    )

  async def test_missing_elm_acknowledgement_aborts(self) -> None:
    self.serial.readline.side_effect = [b"3\r\n", b"3\r\n", b""]
    with self.assertRaisesRegex(RuntimeError, "Timed out waiting for response to 'setElmLockPos'"):
      await self.bioshake.lock_plate()
    self.assertEqual(self.serial.write.await_args_list[-1], call(b"setElmLockPos\r"))

  async def test_stop_acknowledgement_without_home_times_out(self) -> None:
    self.serial.readline.side_effect = [b"ok\r\n", b"2\r\n"]
    with self.assertRaisesRegex(TimeoutError, "did not report home"):
      await self.bioshake._move_to_home("shakeOff", timeout=0)

  async def test_setup_failure_closes_serial_connection(self) -> None:
    self.serial.readline.side_effect = OSError("serial connection lost")
    with self.assertRaisesRegex(OSError, "serial connection lost"):
      await self.bioshake.setup()
    self.serial.stop.assert_awaited_once()
