import asyncio
import unittest
from unittest.mock import AsyncMock, call, patch

from pylabrobot.events import EventBus, PLREvent, use_event_bus
from pylabrobot.io.serial import Serial
from pylabrobot.qinstruments.bioshake import HAS_SERIAL, BioShake5000Elm, BioShakeQ1
from pylabrobot.resources.corning.plates import cor_96_wellplate_360uL_Fb


@unittest.skipUnless(HAS_SERIAL, "pyserial is not installed")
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


@unittest.skipUnless(HAS_SERIAL, "pyserial is not installed")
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

    self.bioshake.assign_child_resource(cor_96_wellplate_360uL_Fb(name="test_plate"))
    events: list[PLREvent] = []
    bus = EventBus()
    bus.subscribe(events.append)
    with use_event_bus(bus):
      await self.bioshake.lock_plate()
      await self.bioshake.shake(400, 1)
      await self.bioshake.unlock_plate()

    self.assertEqual(self.serial.write.await_args_list, [call(command) for command, _ in exchanges])
    self.assertEqual(self.serial.temporary_timeout.call_args_list[2], call(4))
    self.assertEqual(self.serial.temporary_timeout.call_args_list[15], call(9))
    self.assertEqual(self.serial.temporary_timeout.call_args_list[21], call(4))
    self.assertEqual(
      [event.name for event in events],
      [
        "shaker.lock_plate.started",
        "shaker.lock_plate.completed",
        "shaker.shake.started",
        "shaker.shake.completed",
        "shaker.unlock_plate.started",
        "shaker.unlock_plate.completed",
      ],
    )
    for started, completed in zip(events[::2], events[1::2]):
      self.assertEqual(started.context["operation_id"], completed.context["operation_id"])
      self.assertEqual(started.data, completed.data)
      self.assertEqual(started.data["device"]["name"], "test_bioshake")
      self.assertEqual([r["name"] for r in started.data["resources"]], ["test_plate"])
    self.assertEqual(len({event.context["operation_id"] for event in events}), 3)
    self.assertEqual(set(events[0].data), {"device", "resources"})
    self.assertEqual(set(events[4].data), {"device", "resources"})
    started = events[2]
    self.assertEqual(set(started.data), {"device", "resources", "speed_rpm", "duration"})
    self.assertEqual(started.data["speed_rpm"], 400)
    self.assertEqual(started.data["duration"], 1)

  async def test_continuous_shake_and_explicit_stop_emit_separate_operations(self) -> None:
    self.serial.readline.side_effect = [
      b"200\r\n",
      b"5000\r\n",
      b"1\r\n",
      b"30\r\n",
      b"ok\r\n",
      b"ok\r\n",
      b"ok\r\n",
      b"398.5\r\n",
      b"0\r\n",
      b"1\r\n",
      b"30\r\n",
      b"ok\r\n",
      b"ok\r\n",
      b"3\r\n",
    ]
    events: list[PLREvent] = []
    bus = EventBus()
    bus.subscribe(events.append)
    with use_event_bus(bus):
      await self.bioshake.start_shaking(speed=400, acceleration=2)
      self.assertEqual(await self.bioshake.request_current_speed_rpm(), 398.5)
      await self.bioshake.stop_shaking(deceleration=3)

    self.assertEqual(
      [e.name for e in events],
      [
        "shaker.shake.started",
        "shaker.shake.completed",
        "shaker.stop_shaking.started",
        "shaker.stop_shaking.completed",
      ],
    )
    start, running, stop, stopped = events
    self.assertEqual(start.context["operation_id"], running.context["operation_id"])
    self.assertEqual(stop.context["operation_id"], stopped.context["operation_id"])
    self.assertNotEqual(start.context["operation_id"], stop.context["operation_id"])
    self.assertEqual(set(start.data), {"device", "speed_rpm"})
    self.assertEqual(start.data["speed_rpm"], 400)
    self.assertEqual(set(stop.data), {"device"})
    self.assertIn(call(b"setShakeAcceleration2\r"), self.serial.write.await_args_list)
    self.assertIn(call(b"setShakeAcceleration3\r"), self.serial.write.await_args_list)

  async def test_shake_firmware_failure_emits_correlated_failed_event(self) -> None:
    self.serial.readline.side_effect = [
      b"200\r\n",
      b"5000\r\n",
      b"1\r\n",
      b"30\r\n",
      b"ok\r\n",
      b"ok\r\n",
      b"e\r\n",
    ]
    events: list[PLREvent] = []
    bus = EventBus()
    bus.subscribe(events.append)
    with use_event_bus(bus), self.assertRaisesRegex(RuntimeError, "Device returned error.*shakeOn"):
      await self.bioshake.shake(speed=400, duration=1)

    self.assertEqual([e.name for e in events], ["shaker.shake.started", "shaker.shake.failed"])
    started, failed = events
    self.assertEqual(started.context["operation_id"], failed.context["operation_id"])
    self.assertEqual(failed.data["error_type"], "RuntimeError")
    self.assertEqual(self.serial.write.await_args_list[-1], call(b"shakeOn\r"))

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
    events: list[PLREvent] = []
    bus = EventBus()
    bus.subscribe(events.append)
    with (
      use_event_bus(bus),
      self.assertRaisesRegex(RuntimeError, "Timed out waiting for response to 'setElmLockPos'"),
    ):
      await self.bioshake.lock_plate()
    self.assertEqual(self.serial.write.await_args_list[-1], call(b"setElmLockPos\r"))
    self.assertEqual(
      [event.name for event in events], ["shaker.lock_plate.started", "shaker.lock_plate.failed"]
    )
    self.assertEqual(events[0].context["operation_id"], events[1].context["operation_id"])

  @patch("pylabrobot.qinstruments.bioshake.asyncio.sleep", new_callable=AsyncMock)
  async def test_explicit_home_completes_after_position_is_confirmed(self, _sleep) -> None:
    self.serial.readline.side_effect = [b"2\r\n", b"ok\r\n", b"2\r\n", b"3\r\n"]
    events: list[PLREvent] = []
    read_counts: list[int] = []

    def observe(event: PLREvent) -> None:
      events.append(event)
      read_counts.append(self.serial.readline.await_count)

    bus = EventBus()
    bus.subscribe(observe)
    with use_event_bus(bus):
      await self.bioshake.home()

    self.assertEqual(
      [event.name for event in events], ["shaker.home.started", "shaker.home.completed"]
    )
    self.assertEqual(events[0].context["operation_id"], events[1].context["operation_id"])
    self.assertEqual(read_counts, [0, 4])
    self.assertEqual(set(events[1].data), {"device"})
    self.assertEqual(self.serial.write.await_args_list[1], call(b"shakeGoHome\r"))

  @patch("pylabrobot.qinstruments.bioshake.asyncio.sleep", new_callable=AsyncMock)
  async def test_setup_homes_as_part_of_setup(self, _sleep) -> None:
    self.serial.readline.side_effect = [
      b"Initialization complete\r\n",
      b"2\r\n",
      b"ok\r\n",
      b"3\r\n",
    ]
    events: list[PLREvent] = []
    bus = EventBus()
    bus.subscribe(events.append)
    with use_event_bus(bus):
      await self.bioshake.setup()

    self.assertIn(call(b"shakeGoHome\r"), self.serial.write.await_args_list)
    self.assertEqual(events, [])

  async def test_stop_acknowledgement_without_home_times_out(self) -> None:
    self.serial.readline.side_effect = [b"ok\r\n", b"2\r\n"]
    with self.assertRaisesRegex(TimeoutError, "did not report home"):
      await self.bioshake._move_to_home("shakeOff", timeout=0)

  async def test_setup_failure_closes_serial_connection(self) -> None:
    self.serial.readline.side_effect = OSError("serial connection lost")
    with self.assertRaisesRegex(OSError, "serial connection lost"):
      await self.bioshake.setup()
    self.serial.stop.assert_awaited_once()
