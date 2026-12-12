"""Cytomat backend tests; every serial exchange is scripted."""

import asyncio
import unittest
import warnings
from collections import deque
from typing import List, Tuple
from unittest.mock import AsyncMock, patch

from pylabrobot.legacy.storage.cytomat.constants import (
  C10ErrorRegister,
  C10WarningRegister,
  CytomatType,
  ErrorRegister,
  WarningRegister,
)
from pylabrobot.legacy.storage.cytomat.cytomat import HAS_SERIAL, CytomatBackend, CytomatChatterbox
from pylabrobot.legacy.storage.cytomat.errors import (
  CytomatBusyError,
  CytomatCommandUnknownError,
  CytomatIncorrectParameterError,
  CytomatProcessTimeoutError,
  CytomatTransferStationOccupiedError,
  CytomatUnauthorizedAccessError,
)
from pylabrobot.legacy.storage.cytomat.racks import (
  cytomat_c10_rack_17mm_28,
  cytomat_c10_rack_18mm_26,
  cytomat_c10_rack_23mm_21,
  cytomat_c10_rack_33mm_15,
  cytomat_c10_rack_50mm_10,
  cytomat_c10_rack_69mm_7,
  cytomat_c2_tower_shaker_23mm_16,
  cytomat_rack_23mm_21,
)
from pylabrobot.legacy.storage.cytomat.schemas import C10SensorStates, SensorStates
from pylabrobot.legacy.storage.incubator import Incubator, NoFreeSiteError
from pylabrobot.resources import Coordinate, Plate, PlateCarrier, Well


def plate_with_height(name: str, height: float) -> Plate:
  """A skirted plate with a well datum for the frontend's holder placement."""
  return Plate(
    name,
    size_x=127.76,
    size_y=85.48,
    size_z=height,
    ordered_items={"A1": Well("well", 6, 6, 10).at(Coordinate(z=1))},
  )


class ScriptedSerial:
  """Require the exact outgoing frames and deliver replies in requested chunks."""

  def __init__(self, exchanges: List[Tuple[bytes, bytes]]):
    self.exchanges = deque(exchanges)
    self.pending = b""
    self.port = "mock-c10"

  async def write(self, data: bytes) -> None:
    """Reject unexpected commands, including implicit resets and retries."""
    if self.pending:
      raise AssertionError(f"Unread response before next command: {self.pending!r}")
    expected, self.pending = self.exchanges.popleft()
    if data != expected:
      raise AssertionError(f"Expected {expected!r}, got {data!r}")

  async def read(self, size: int) -> bytes:
    """Return at most the requested number of bytes, or empty on timeout."""
    data, self.pending = self.pending[:size], self.pending[size:]
    return data


@unittest.skipUnless(HAS_SERIAL, "requires the serial extra")
class CytomatTests(unittest.IsolatedAsyncioTestCase):
  """Exercise public operations against Thermo's documented frames."""

  def transport(self, exchanges: List[Tuple[bytes, bytes]]) -> ScriptedSerial:
    """Require every scripted exchange to be consumed by the end of the test."""
    transport = ScriptedSerial(exchanges)
    self.addCleanup(self.assertEqual, transport.exchanges, deque())
    self.addCleanup(lambda: self.assertEqual(transport.pending, b""))
    return transport

  def backend(self, exchanges: List[Tuple[bytes, bytes]]) -> CytomatBackend:
    """Construct the C10 model without a real transport."""
    with patch(
      "pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=self.transport(exchanges)
    ):
      return CytomatBackend(model=CytomatType.C10, port="mock-c10")

  async def test_c2c_425_temperature_setpoint(self) -> None:
    """Thermo 50069763 section 4.7 supports ll:it on the C425."""
    transport = self.transport([(b"ll:it 11.4\r", b"ok 80\r")])
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(CytomatType.C2C_425, "mock")
    await backend.set_temperature(11.4)
    for invalid in (3.9, 25.1, float("nan"), float("inf")):
      with self.assertRaises(ValueError):
        await backend.set_temperature(invalid)
    with self.assertRaises(NotImplementedError):
      await backend.set_humidity(50)

  async def test_c2c_425_rejection_is_not_retried_or_reset(self):
    """A C425 rejection is raised once, without a reset."""
    transport = self.transport([(b"ch:ox\r", b"er 02\r")])
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(CytomatType.C2C_425, "mock")

    with self.assertRaises(CytomatCommandUnknownError):
      await backend.send_command("ch", "ox", "")

  async def test_incubator_state_reports_alarms_apart_from_plate_handler(self):
    """The incubator state registers decode from their checksummed reply."""
    backend = self.backend(
      [(b"?:2000:00::c2\r", b"!:2000:21:00002000;0002;0000;0000;0000;0000:e4\r")]
    )
    states = await backend.get_incubator_state()
    self.assertEqual(
      states, dict(system=0x2000, temperature=2, co2=0, o2=0, humidity=0, reference_temperature=0)
    )

  async def test_incubator_bad_checksum_is_not_reported_as_healthy(self):
    """A reply with a wrong checksum raises and requires a reconnect."""
    backend = self.backend(
      [(b"?:2000:00::c2\r", b"!:2000:21:00002000;0002;0000;0000;0000;0000:00\r")]
    )
    with self.assertRaisesRegex(ValueError, "Invalid Cytomat incubator response"):
      await backend.get_incubator_state()
    with self.assertRaisesRegex(RuntimeError, "reconnect"):
      await backend.get_incubator_state()

  async def test_c10_setup_initializes_once(self):
    """Setup connects and waits for ll:in once; the ready bit clears after it is read."""
    transport = self.transport([(b"ll:in\r", b"ok 01\r"), (b"ch:bs\r", b"bs 82\r")])
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(model=CytomatType.C10, port="mock-c10")
    transport.setup = AsyncMock()  # type: ignore[attr-defined]
    await backend.setup()
    transport.setup.assert_awaited_once()  # type: ignore[attr-defined]

  async def test_c10_chatterbox_setup_and_motion_complete(self):
    """The C10 simulator reports ready without touching serial hardware."""
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=self.transport([])):
      backend = CytomatChatterbox(model=CytomatType.C10, port="mock-c10")
    await asyncio.wait_for(backend.setup(), timeout=1)
    status = await asyncio.wait_for(backend.action_wait_to_transfer(), timeout=1)
    self.assertTrue(status.ready_bit_set)
    self.assertFalse(status.busy_bit_set)

  async def test_barcode_addresses_follow_model_width(self):
    """C10 accepts four-digit ranges; older models retain three-digit ranges."""
    for model, first, last, terminator in (
      (CytomatType.C10, "0001", "0021", b"\r"),
      (CytomatType.C5C, "001", "021", b"\r\n"),
    ):
      with self.subTest(model=model):
        transport = self.transport(
          [
            (f"mv:sn {first} {last}".encode() + terminator, b"ok 02" + terminator),
          ]
        )
        with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
          backend = CytomatBackend(model=model, port="mock")
        self.assertTrue((await backend.action_read_barcode(first, last)).ready_bit_set)
        for a, b in ((first + "0", last), (first, last + "0")):
          with self.assertRaises(ValueError):
            await backend.action_read_barcode(a, b)

  async def test_model_identity_survives_serialization(self):
    """Deserialization retains the existing backend type and the C10 model."""
    backend = self.backend([])
    serialized = backend.serialize()
    self.assertEqual(serialized["type"], "CytomatBackend")
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=self.transport([])):
      restored = CytomatBackend.deserialize(serialized)
    self.assertIsInstance(restored, CytomatBackend)
    self.assertEqual(restored.model, CytomatType.C10)

  async def test_mixed_rack_store_and_retrieve(self):
    """Addresses cross rack boundaries using each rack's actual capacity."""
    backend = self.backend(
      [
        (b"mv:ts 0022\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 0031\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
      ]
    )
    racks = [cytomat_c10_rack_23mm_21("first"), cytomat_c10_rack_50mm_10("second")]
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    self.assertEqual(backend.model, CytomatType.C10)
    self.assertEqual(backend.serialize()["model"], "C10")
    self.assertEqual(backend._site_to_firmware_string(racks[0].sites[0]), "0001")
    self.assertEqual(backend._site_to_firmware_string(racks[0].sites[20]), "0021")
    stored = await backend.action_transfer_to_storage(racks[1].sites[0])
    self.assertFalse(stored.transfer_station_occupied)
    retrieved = await backend.action_storage_to_transfer(racks[1].sites[9])
    self.assertTrue(retrieved.transfer_station_occupied)
    self.assertTrue(retrieved.ready_bit_set)

  async def test_c425_lin_uses_documented_pss_frames(self):
    """50132654E: one-based absolute slots, Celsius targets and explicit recovery."""
    transport = self.transport(
      [
        (b"mv:ts 0022\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 0022\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
        (b"ll:it 04.0\r", b"ok 82\r"),
        (b"ch:it\r", b"it +04.0 +05.2\r"),
        (b"ch:ts\r", b"ts 00020004\r"),
        (b"rs:be\r", b"ok 82\r"),
        (b"ll:in\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(CytomatType.C2C_425_LIN, "mock-lin")
    racks = [cytomat_c10_rack_23mm_21("first"), cytomat_c10_rack_23mm_21("second")]
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    await backend.action_transfer_to_storage(racks[1].sites[0])
    await backend.action_storage_to_transfer(racks[1].sites[0])
    await backend.set_temperature(4)
    climate = await backend.get_incubation_query("it")
    self.assertEqual((climate.nominal_value, climate.actual_value), (4, 5.2))
    sensors = await backend.get_sensor_register()
    assert isinstance(sensors, C10SensorStates)
    self.assertTrue(sensors.TRANSFER_POSITION_2)
    self.assertTrue(sensors.SHOVEL_RETRACTED)
    await backend.reset_error_register()
    await backend.initialize()
    for value in [3.9, 25.1, float("nan")]:
      with self.assertRaises(ValueError):
        await backend.set_temperature(value)
    self.assertEqual(backend.serialize()["model"], "C2C_425_LIN")

  async def test_c425_lin_preserves_faults_without_replaying_transfers(self):
    """A rejected motion is surfaced once; resetting remains an explicit action."""
    transport = self.transport([(b"mv:ts 0001\r", b"er 01\r")])
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(CytomatType.C2C_425_LIN, "mock-lin")
    rack = cytomat_c10_rack_23mm_21("rack")
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([rack])
    with self.assertRaises(CytomatBusyError):
      await backend.action_transfer_to_storage(rack.sites[0])

  def c450(self, exchanges: List[Tuple[bytes, bytes]]) -> CytomatBackend:
    """Construct the C450-LiN model without a real transport."""
    with patch(
      "pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=self.transport(exchanges)
    ):
      return CytomatBackend(CytomatType.C2C_450_LIN, "mock-450")

  async def test_c450_lin_numbers_both_stackers_from_the_tower_shaker(self):
    """50132654E: four-digit absolute slots across a 2-LiN's two stackers, and no third."""
    backend = self.c450(
      [
        (b"mv:ts 0016\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 0017\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
      ]
    )
    racks = [cytomat_c2_tower_shaker_23mm_16("tower"), cytomat_c10_rack_23mm_21("stacker")]
    self.assertEqual(len(racks[0].sites), 16)
    self.assertEqual(racks[0].sites[0].get_size_z(), 18)
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    await backend.action_transfer_to_storage(racks[0].sites[15])
    await backend.action_storage_to_transfer(racks[1].sites[0])
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([*racks, cytomat_c10_rack_23mm_21("third")])
    with self.assertRaisesRegex(ValueError, "one to 2 configured racks"):
      await backend.action_transfer_to_storage(racks[0].sites[0])

  async def test_c450_lin_initialize_also_initializes_an_installed_tower_shaker(self):
    """ll:in alone leaves the tower shaker uninitialized; one without towers skips ll:vi."""
    for installed, shaker in [
      (b"0001", [(b"ll:vi\r", b"ok 01\r"), (b"ch:bs\r", b"bs 02\r")]),
      (b"0000", []),
    ]:
      with self.subTest(installed=installed):
        backend = self.c450(
          [
            (b"ll:in\r", b"ok 01\r"),
            (b"ch:bs\r", b"bs 02\r"),
            (b"ch:pb 01\r", b"pb " + installed + b"\r"),
            *shaker,
          ]
        )
        await backend.initialize()

  async def test_c450_lin_tower_shaker_frequency_start_status_and_stop(self):
    """Frequency goes to the active towers only; start and stop wait for completion."""
    backend = self.c450(
      [
        (b"ch:pb 30\r", b"pb 0001\r"),
        (b"ch:pb 31\r", b"pb 0000\r"),
        (b"se:pb 20 0600\r", b"ok 02\r"),
        (b"ll:va\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"ch:as\r", b"as 1\r"),
        (b"ch:pb 20\r", b"pb 0600\r"),
        (b"ll:vd\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"ch:as\r", b"as 0\r"),
        (b"ll:va\r", b"er 64\r"),
      ]
    )
    await backend.start_shaking(600)
    self.assertEqual(await backend.get_shaking(), [1])
    self.assertEqual(await backend.get_shaking_frequency(1), 600)
    await backend.stop_shaking()
    self.assertEqual(await backend.get_shaking(), [])
    # Without a frequency the configured one is kept; a rejection is raised, not retried.
    with self.assertRaisesRegex(Exception, "TOWER_SHAKER_NOT_INITIALIZED"):
      await backend.start_shaking()
    for frequency in (0, 10000):
      with self.assertRaises(ValueError):
        await backend.set_shaking_frequency(frequency)

  async def test_ten_racks_and_foreign_site(self):
    """The last standard slot is 0210; an unconfigured holder cannot be addressed."""
    backend = self.backend([])
    racks = [cytomat_c10_rack_23mm_21(f"rack-{i}") for i in range(10)]
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    self.assertEqual(backend._site_to_firmware_string(racks[-1].sites[20]), "0210")
    with self.assertRaises(ValueError):
      backend._site_to_firmware_string(cytomat_rack_23mm_21("foreign").sites[0])

  async def test_frontend_tracks_transfers_and_rejects_tall_plates(self):
    """C10 racks work with Incubator custody tracking and enforce handling clearance."""
    backend = self.backend(
      [
        (b"mv:ts 0001\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 0001\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
      ]
    )
    rack = cytomat_c10_rack_23mm_21("rack")
    incubator = Incubator(
      backend=backend,
      name="c10",
      size_x=600,
      size_y=730,
      size_z=915.4,
      racks=[rack],
      loading_tray_location=Coordinate.zero(),
    )
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([rack])
    plate = plate_with_height("plate", 18)
    incubator.loading_tray.assign_child_resource(plate)
    await incubator.take_in_plate(rack.sites[0])
    self.assertIs(plate.parent, rack.sites[0])
    self.assertIsNone(incubator.loading_tray.resource)
    self.assertIs(await incubator.fetch_plate_to_loading_tray("plate"), plate)
    self.assertIs(plate.parent, incubator.loading_tray)
    plate.unassign()
    tall = plate_with_height("too-tall", 19)
    incubator.loading_tray.assign_child_resource(tall)
    with self.assertRaises(NoFreeSiteError):
      await incubator.take_in_plate("smallest")
    self.assertEqual(rack.sites[20].get_size_z(), 18)

  async def test_failed_transfer_keeps_frontend_location(self):
    """A firmware refusal must not assign the tray's plate to an internal rack."""
    backend = self.backend([(b"mv:ts 0001\r", b"er 28\r")])
    rack = cytomat_c10_rack_23mm_21("rack")
    incubator = Incubator(
      backend=backend,
      name="c10",
      size_x=600,
      size_y=730,
      size_z=915.4,
      racks=[rack],
      loading_tray_location=Coordinate.zero(),
    )
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([rack])
    plate = plate_with_height("plate", 18)
    incubator.loading_tray.assign_child_resource(plate)
    with self.assertRaisesRegex(Exception, "STACKER_POSITION_OCCUPIED"):
      await incubator.take_in_plate(rack.sites[0])
    self.assertIs(plate.parent, incubator.loading_tray)
    self.assertIsNone(rack.sites[0].resource)

  async def test_climate_targets_and_readback(self):
    """Setters send targets; readings distinguish nominal and measured values."""
    backend = self.backend(
      [
        (b"ll:it 37.0\r", b"ok 02\r"),
        (b"ll:ic 05.0\r", b"ok 02\r"),
        (b"ll:ih 95.0\r", b"ok 02\r"),
        (b"ll:io 21.0\r", b"ok 02\r"),
        (b"ch:it\r", b"it +37.0 +34.1\r"),
        (b"ch:ic\r", b"ic +05.0 +04.8\r"),
      ]
    )
    await backend.set_temperature(37)
    await backend.set_co2(5)
    await backend.set_humidity(95)
    await backend.set_o2(21)
    self.assertEqual(await backend.get_temperature(), 34.1)
    co2 = await backend.get_co2()
    self.assertEqual((co2.nominal_value, co2.actual_value), (5, 4.8))

  async def test_invalid_climate_targets_never_send(self):
    """NaN, infinity and impossible percentages fail before serial I/O."""
    backend = self.backend([])
    for value in (float("nan"), float("inf"), -float("inf")):
      with self.subTest(value=value), self.assertRaises(ValueError):
        await backend.set_temperature(value)
    for setter in (backend.set_co2, backend.set_o2, backend.set_humidity):
      for value in (-0.1, 100.1, float("nan")):
        with self.subTest(setter=setter, value=value), self.assertRaises(ValueError):
          await setter(value)

  async def test_sensor_register_uses_hex_and_c10_bit_positions(self):
    """Hex letters and high transfer-sensor bits decode with the C10 bit positions."""
    backend = self.backend([(b"ch:ts\r", b"ts 00cc218c\r")])
    sensors = await backend.get_sensor_register()
    self.assertIsInstance(sensors, C10SensorStates)
    assert isinstance(sensors, C10SensorStates)
    self.assertTrue(sensors.SHOVEL_RETRACTED)
    self.assertTrue(sensors.TURNTABLE_INITIALIZED)
    self.assertTrue(sensors.SHOVEL_OCCUPIED)
    self.assertTrue(sensors.GATE_CLOSED)
    self.assertTrue(sensors.TRANSFER_1_PLATE_1)
    self.assertTrue(sensors.TRANSFER_1_PLATE_2)
    self.assertTrue(sensors.TRANSFER_1_INITIALIZED)
    self.assertTrue(sensors.TRANSFER_2_INITIALIZED)
    self.assertFalse(sensors.GATE_OPENED)
    self.assertFalse(sensors.TRANSFER_2_PLATE_1)

  async def test_faulted_transfer_preserves_register(self):
    """Acknowledged motion can fail; propagate the fault without resetting or retrying."""
    backend = self.backend(
      [
        (b"mv:wt\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 01\r"),
        (b"ch:bs\r", b"bs 08\r"),
        (b"ch:be\r", b"be 13\r"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.asyncio.sleep", new=AsyncMock()):
      with self.assertRaises(Exception) as raised:
        await backend.action_wait_to_transfer()
    self.assertIn("0x13", str(raised.exception))
    self.assertIn("STORAGE_POSITION_EMPTY", str(raised.exception))

  async def test_known_and_unknown_fault_registers(self):
    """Both documented faults and unknown firmware codes remain available to the caller."""
    backend = self.backend(
      [
        (b"ch:bw\r", b"bw 14\r"),
        (b"ch:be\r", b"be 52\r"),
        (b"ch:be\r", b"be FE\r"),
      ]
    )
    self.assertEqual(
      await backend.get_warning_register(), C10WarningRegister.STORAGE_POSITION_OCCUPIED
    )
    self.assertEqual(await backend.get_error_register(), C10ErrorRegister.LOAD_INVENTORY)
    with self.assertRaises(Exception) as raised:
      await backend.get_error_register()
    self.assertIn("Unknown error register value: FE", str(raised.exception))

  async def test_command_rejections_are_not_replayed(self):
    """Busy and C10-specific rejection codes produce no reset or second movement."""
    backend = self.backend(
      [
        (b"mv:wt\r", b"er 01\r"),
        (b"ll:ic 05.0\r", b"er 56\r"),
        (b"ll:ic 05.0\r", b"er 52\r"),
      ]
    )
    with self.assertRaises(CytomatBusyError):
      await backend.action_wait_to_transfer()
    with self.assertRaisesRegex(Exception, "NO_INCUBATOR"):
      await backend.set_co2(5)
    with self.assertRaisesRegex(Exception, "MOTOR_STATUS_READ"):
      await backend.set_co2(5)

  async def test_partial_response_cannot_complete_an_action(self):
    """An ACK missing its terminator is a failed exchange, never permission to continue."""
    backend = self.backend([(b"mv:wt\r", b"ok 02")])
    with self.assertRaisesRegex(TimeoutError, "Incomplete"):
      await backend.action_wait_to_transfer()

  async def test_late_acknowledgement_cannot_confirm_another_setter(self):
    """An incomplete exchange blocks all later writes, even when its ACK arrives late."""
    backend = self.backend([])
    with (
      patch.object(backend.io, "write", new=AsyncMock()) as write,
      patch.object(
        backend.io, "read", new=AsyncMock(side_effect=[b"", b"o", b"k", b" ", b"0", b"2", b"\r"])
      ) as read,
    ):
      with self.assertRaises(TimeoutError):
        await backend.set_temperature(37)
      with self.assertRaisesRegex(RuntimeError, "reconnect"):
        await backend.set_temperature(38)
      write.assert_awaited_once()
      read.assert_awaited_once()

  async def test_interrupted_exchange_requires_successful_reconnect(self):
    """Write failures and cancellation poison the transport until it is reopened, without homing."""
    for operation, error in (
      ("write", OSError("write failed")),
      ("read", asyncio.CancelledError()),
    ):
      with self.subTest(operation=operation):
        transport = AsyncMock()
        with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
          backend = CytomatBackend(model=CytomatType.C10, port="mock-c10")
        if operation == "write":
          transport.write.side_effect = error
        else:
          transport.read.side_effect = error
        with self.assertRaises(type(error)):
          await backend.set_temperature(37)
        with self.assertRaisesRegex(RuntimeError, "reconnect"):
          await backend.set_temperature(38)
        transport.write.assert_awaited_once()

        transport.setup.side_effect = OSError("reconnect failed")
        with self.assertRaisesRegex(OSError, "reconnect failed"):
          await backend.connect()
        transport.stop.assert_awaited_once()
        with self.assertRaisesRegex(RuntimeError, "reconnect"):
          await backend.set_temperature(38)

        transport.setup.side_effect = None
        await backend.connect()
        self.assertEqual(transport.stop.await_count, 2)
        transport.write.assert_awaited_once()  # Connecting sends no initialize or retry.
        transport.write.side_effect = None
        transport.read.side_effect = [b"o", b"k", b" ", b"0", b"2", b"\r"]
        await backend.set_temperature(38)
        self.assertEqual(transport.write.await_count, 2)

  async def test_busy_action_times_out(self):
    """A controller that remains busy never reports a successful transfer."""
    backend = self.backend(
      [
        (b"mv:wt\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 01\r"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.asyncio.sleep", new=AsyncMock()):
      with self.assertRaises(TimeoutError):
        await backend.send_action("mv", "wt", "", timeout=0)

  async def test_existing_model_framing_and_addressing(self):
    """C5C retains its three-digit slots and CRLF commands."""
    transport = self.transport(
      [
        (b"mv:st 001\r\n", b"ok 01\r\n"),
        (b"ch:bs\r\n", b"bs 82\r\n"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(model="C5C", port="mock-c5")
    rack = cytomat_rack_23mm_21("rack")
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([rack])
    await backend.action_storage_to_transfer(rack.sites[0])
    with self.assertRaises(NotImplementedError):
      await backend.set_temperature(37)

  async def test_idle_without_ready_is_not_completion(self):
    """Clearing busy alone does not prove that an accepted command completed."""
    backend = self.backend(
      [
        (b"mv:wt\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 00\r"),
      ]
    )
    with self.assertRaises(TimeoutError):
      await backend.send_action("mv", "wt", "", timeout=0)

  async def test_malformed_acknowledgement_is_not_accepted(self):
    """Reject a missing status byte instead of treating a malformed reply as success."""
    backend = self.backend([(b"ll:it 37.0\r", b"ok\r")])
    with self.assertRaisesRegex(ValueError, "acknowledgement"):
      await backend.set_temperature(37)

  async def test_matching_rejections_use_existing_exception_types(self):
    """C10 callers can keep catching the established semantic exceptions."""
    for code, error in (
      ("04", CytomatIncorrectParameterError),
      ("32", CytomatTransferStationOccupiedError),
      ("48", CytomatUnauthorizedAccessError),
    ):
      with self.subTest(code=code):
        backend = self.backend([(b"mv:wt\r", f"er {code}\r".encode())])
        with self.assertRaises(error):
          await backend.action_wait_to_transfer()

  async def test_unsupported_features_do_not_send_commands(self):
    """Unsupported operations fail before sending incompatible commands."""
    backend = self.backend([])
    for operation, args in (
      (backend.get_action_register, ()),
      (backend.get_swap_register, ()),
      (backend.init_shakers, ()),
      (backend.start_shaking, (10,)),
      (backend.stop_shaking, ()),
      (backend.set_shaking_frequency, (10,)),
      (backend.get_installed_shakers, ()),
      (backend.get_active_shakers, ()),
      (backend.get_shaking_frequency, (1,)),
      (backend.get_shaking, ()),
    ):
      with self.subTest(operation=operation.__name__), self.assertRaises(NotImplementedError):
        await operation(*args)

  async def test_existing_models_keep_their_wire_format(self):
    """Existing models address three-digit locations; only the C425 ends commands with CR."""
    for model in (
      CytomatType.C6000,
      CytomatType.C6002,
      CytomatType.C2C_425,
      CytomatType.C2C_450_SHAKE,
      CytomatType.C5C,
    ):
      with self.subTest(model=model):
        terminator = b"\r" if model == CytomatType.C2C_425 else b"\r\n"
        slot = b"001"
        transport = self.transport(
          [
            (b"mv:st " + slot + terminator, b"ok 01" + terminator),
            (b"ch:bs" + terminator, b"bs 00" + terminator),
          ]
        )
        with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
          backend = CytomatBackend(model=model, port="mock")
        rack = cytomat_rack_23mm_21("rack")
        with warnings.catch_warnings():
          warnings.simplefilter("ignore", UserWarning)
          await backend.set_racks([rack])
        await backend.action_storage_to_transfer(rack.sites[0])

  async def test_c2c_425_two_racks_use_absolute_three_digit_locations(self) -> None:
    """Thermo 50069763 section 4.2 numbers both stackers consecutively from 001."""
    transport = self.transport(
      [
        (b"mv:ts 001\r", b"ok 81\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 001\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
        (b"mv:ts 008\r", b"ok 81\r"),
        (b"ch:bs\r", b"bs 02\r"),
        (b"mv:st 008\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 82\r"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(CytomatType.C2C_425, "mock")
    racks = [cytomat_c10_rack_69mm_7(f"rack{i}") for i in range(2)]
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    self.assertEqual(
      [backend._site_to_firmware_string(site) for rack in racks for site in rack.sites.values()],
      [f"{slot:03}" for slot in range(1, 15)],
    )
    for rack in racks:
      site = next(iter(rack.sites.values()))
      await backend.action_transfer_to_storage(site)
      await backend.action_storage_to_transfer(site)

  async def test_raw_commands_remain_available(self):
    """Unsupported high-level decoding does not prevent explicit protocol access."""
    backend = self.backend([(b"ch:ba\r", b"ba 00\r")])
    self.assertEqual(await backend.send_command("ch", "ba", ""), "00")

  async def test_shared_hardware_fault_uses_existing_exception(self):
    """A C10 process timeout retains the established exception without resetting it."""
    backend = self.backend(
      [
        (b"mv:wt\r", b"ok 01\r"),
        (b"ch:bs\r", b"bs 08\r"),
        (b"ch:be\r", b"be 05\r"),
      ]
    )
    with self.assertRaises(CytomatProcessTimeoutError):
      await backend.action_wait_to_transfer()

  async def test_existing_registers_and_error_reset_are_unchanged(self):
    """The existing register types and reset-on-rejection behavior remain intact."""
    transport = self.transport(
      [
        (b"ch:bw\r\n", b"bw 05\r\n"),
        (b"ch:be\r\n", b"be 05\r\n"),
        (b"ch:ts\r\n", b"ts 0\r\n"),
        (b"mv:wt\r\n", b"er 04\r\n"),
        (b"rs:be\r\n", b"ok 00\r\n"),
      ]
    )
    with patch("pylabrobot.legacy.storage.cytomat.cytomat.Serial", return_value=transport):
      backend = CytomatBackend(model=CytomatType.C5C, port="mock")
    self.assertIs(await backend.get_warning_register(), WarningRegister.PROCESS_TIMEOUT)
    self.assertIs(await backend.get_error_register(), ErrorRegister.PROCESS_TIMEOUT)
    self.assertIsInstance(await backend.get_sensor_register(), SensorStates)
    with self.assertRaises(CytomatIncorrectParameterError):
      await backend.action_wait_to_transfer()

  async def test_c10_rejects_racks_without_clearance_without_replacing_racks(self):
    """Reject unsafe configuration before changing the current rack list or sending I/O."""
    backend = self.backend([])
    valid = cytomat_c10_rack_23mm_21("valid")
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([valid])
    for top_only in (False, True):
      rack = cytomat_rack_23mm_21("existing")
      if top_only:
        data = rack.serialize()
        for site in data["children"][:-1]:
          site["size_z"] = 18
        rack = PlateCarrier.deserialize(data)
      with self.subTest(top_only=top_only), self.assertRaisesRegex(ValueError, "at most 18 mm"):
        await backend.set_racks([rack])
      self.assertEqual(backend.racks, [valid])

  async def test_c10_accepts_custom_rack_with_handling_clearance(self):
    """Compatibility depends on geometry, not a factory or model name."""
    backend = self.backend([])
    rack = cytomat_c10_rack_23mm_21("custom")
    rack.model = "custom-rack"
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks([rack])
    self.assertEqual(backend.racks, [rack])

  async def test_mixed_racks_preserve_absolute_slot_addresses(self):
    """The first P23 starts after the fourteen P69 slots, not after standard rack slots."""
    backend = self.backend([])
    racks = [cytomat_c10_rack_69mm_7(f"tall-{i}") for i in range(2)]
    racks += [cytomat_c10_rack_23mm_21(f"standard-{i}") for i in range(8)]
    with warnings.catch_warnings():
      warnings.simplefilter("ignore", UserWarning)
      await backend.set_racks(racks)
    self.assertEqual(backend._site_to_firmware_string(racks[0].sites[6]), "0007")
    self.assertEqual(backend._site_to_firmware_string(racks[1].sites[0]), "0008")
    self.assertEqual(backend._site_to_firmware_string(racks[2].sites[0]), "0015")
    self.assertEqual(backend._site_to_firmware_string(racks[9].sites[20]), "0182")

  async def test_c10_rack_capacities_pitch_and_clearance(self):
    """Named rack factories preserve pitch while allowing 5 mm handling clearance."""
    for factory, pitch, count in (
      (cytomat_c10_rack_17mm_28, 17, 28),
      (cytomat_c10_rack_18mm_26, 18, 26),
      (cytomat_c10_rack_23mm_21, 23, 21),
      (cytomat_c10_rack_33mm_15, 33, 15),
      (cytomat_c10_rack_50mm_10, 50, 10),
      (cytomat_c10_rack_69mm_7, 69, 7),
    ):
      with self.subTest(factory=factory.__name__):
        rack = factory("rack")
        with warnings.catch_warnings():
          warnings.simplefilter("ignore", UserWarning)
          await self.backend([]).set_racks([rack])
        self.assertEqual(rack.capacity, count)
        self.assertTrue(all(site.get_size_z() == pitch - 5 for site in rack.sites.values()))
        first, second = rack.sites[0].location, rack.sites[1].location
        assert first is not None and second is not None
        self.assertAlmostEqual(second.z - first.z, pitch)
    self.assertEqual(cytomat_rack_23mm_21("existing").sites[20].get_size_z(), 50)
