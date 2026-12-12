"""Tests for the CLARIOstar firmware 2.x driver: its commands against the bytes BMG's Voyager code
builds for the reader, and its command flows against the replies of a CLARIOstar Plus on firmware
2.11 (``responses_tests``), through a fake USB link."""

import json
import os
import statistics
import tempfile
import time
import unittest
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence
from unittest import mock

from pylabrobot.bmg_labtech.clariostar.firmware2.driver.configuration import read_configuration
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.errors import (
  CLARIOstarCommandRefusedError,
  CLARIOstarDeviceError,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.features.shaker import Shaker
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.framing import (
  DEVICE_ID,
  HOST_ACKNOWLEDGEMENT,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.master import (
  CLARIOstarFirmware2Driver,
  CommandId,
)
from pylabrobot.bmg_labtech.clariostar.firmware2.driver.responses_tests import (
  HARDWARE_INFO,
  INFO,
  READ,
  READER_SERIAL,
  RUN_ABSORBANCE,
  STATUS_MONITORING,
  STATUS_NOT_INITIALIZED,
)
from pylabrobot.bmg_labtech.protocol.framing import (
  USB_CONTINUATION,
  USB_FIRST,
  USB_SINGLE,
  usb_wrap_payload,
)
from pylabrobot.bmg_labtech.protocol.measurement import (
  LUMINESCENCE_NO_FILTER,
  MonochromatorSettings,
  PlateGeometry,
)
from pylabrobot.io.usb import USB
from pylabrobot.resources.thermo_fisher import Thermo_TS_Nunc_96_wellplate_300uL_Fb

RECORDING = os.path.join(
  os.path.dirname(__file__), "recordings", "clariostar_plus_2_11_temperature_controller.json"
)

# BMG's "NUNC 96" plate definition, from the USB stick that came with the reader.
NUNC_96 = PlateGeometry(
  length=127.70,
  width=85.60,
  first_x=14.30,
  first_y=11.30,
  last_x=113.40,
  last_y=74.30,
  columns=12,
  rows=8,
  well_size=6.20,
)

# RUN commands built by Voyager's own code (V2605, offline, for this reader's INIT reply), every
# well of NUNC 96: absorbance at 450 and 600 nm (the RUN the tested reader read with); a spectrum,
# 220-1000 nm in 1 nm steps; fluorescence intensity, excitation 485/14, emission 520/30, the
# automatic dichroic, gain 1000, 20 flashes, from the top at 8.5 mm and from below at 4.5 mm;
# luminescence without a filter, gain 3600, 1 s per well, at 11.0 mm and with no focal height.
RUN_ABSORBANCE_SPECTRUM = bytes.fromhex(
  "0431e221700596046a2c4c1d060c08026c0000ffffffffffffffffffffffff0000000000000000000000000000000000"
  "000000000000000000000000000000000000000242080000000000000000000000000000000000000000000000000000"
  "000000270f270f00190008982710000a232826ca000000640000000000000000000001000000010016000000"
)
RUN_FLUORESCENCE_TOP = bytes.fromhex(
  "0431e221700596046a2c4c1d060c08026c0000ffffffffffffffffffffffff0000000000000000000000000000000000"
  "000000000000000000000000000000000000000200080000000000000000000000000000000000000000000000000000"
  "000000270f270f001903520000010000070000000003e8133612ae137914e313bd000400030000000000000000000001"
  "000000010014000000"
)
RUN_FLUORESCENCE_BOTTOM = bytes.fromhex(
  "0431e221700596046a2c4c1d060c08026c0000ffffffffffffffffffffffff0000000000000000000000000000000000"
  "000000000000000000000000000000000000000240080000000000000000000000000000000000000000000000000000"
  "000000270f270f001901c20000010000070000000003e8133612ae137914e313bd000400030000000000000000000001"
  "000000010014000000"
)
RUN_LUMINESCENCE = bytes.fromhex(
  "0431e221700596046a2c4c1d060c08026c0000ffffffffffffffffffffffff0000000000000000000000000000000000"
  "000000000000000000000000000000000000000201080000000000000000000000000000000000000000000000000000"
  "000000270f270f0001044c0000010000070e100000000000010001000100060000000000000000000000000000010000"
  "00010064000000"
)
RUN_LUMINESCENCE_NO_FOCAL_HEIGHT = bytes.fromhex(
  "0431e221700596046a2c4c1d060c08026c0000ffffffffffffffffffffffff0000000000000000000000000000000000"
  "000000000000000000000000000000000000000201080000000000000000000000000000000000000000000000000000"
  "000000270f270f000100000000010000070e100000000000010001000100060000000000000000000000000000010000"
  "00010064000000"
)
# The fluorescence reads' monochromator, as BMG's filter software sets it for 485/14 and 520/30.
VOYAGER_MONOCHROMATOR = MonochromatorSettings(
  excitation_lower=478.2,
  excitation_upper=491.8,
  dichroic=498.5,
  emission_lower=505.3,
  emission_upper=534.7,
)

# Commands Voyager's reader bridge sends for its high-level operations (offline, BMG's code).
INIT = bytes.fromhex("0100001002")
DRAWER_OUT = bytes.fromhex("030100000000")
DRAWER_IN = bytes.fromhex("030000000000")
INCUBATOR_ON_37 = bytes.fromhex("0601017203")
INCUBATOR_MONITOR = bytes.fromhex("0602000003")
INCUBATOR_OFF = bytes.fromhex("0600000003")
SHAKE_ORBITAL_300_10 = bytes.fromhex("270302000a00000000")
SHAKE_ORBITAL_300_600 = bytes.fromhex("27030202580001003b")
STOP = bytes.fromhex("0b00")
EEPROM_READ = bytes.fromhex("0e0900000420")
FIRMWARE_LIMITS = bytes.fromhex("051e000000000000")
TIME_DATA = bytes.fromhex("0503000000000000")
WELL_LIST = bytes.fromhex("051d000000000000")
NEXT_DATA_BLOCK = bytes.fromhex("0502000000000000")

# A refusal of a RUN: quit code 45 (a chromatic parameter is invalid).
RUN_REFUSED = bytes.fromhex("011500260000052d000000000007000000000000000000")
# A ready status with a device error: code 1 (calibration), 2 (X motor microplate transport), as
# the tested reader reported with its transport locks still in.
STATUS_DEVICE_ERROR = bytes.fromhex("0145002000000501020000000007000000000000000000")


class FakeUSB(USB):
  """A CLARIOstar on a fake link: answers each command payload with ``respond(payload)``.

  Speaks the packet framing: acknowledges the first packet of a long command, and sends a long
  reply's continuations after the host's acknowledgement.  Subclasses ``USB`` so the driver takes
  it as one, without opening a device.
  """

  # No super().__init__(): there is no device to describe.
  def __init__(self, respond: Callable[[bytes], bytes]) -> None:
    """
    Args:
      respond: returns the reply payload to a command payload.
    """
    self.respond = respond
    self.commands: List[bytes] = []
    self.packets: List[bytes] = []
    self.write_times: List[float] = []
    self._to_host: Deque[bytes] = deque()
    self._continuations: List[bytes] = []
    self._receiving: Optional[bytearray] = None
    self._receiving_length = 0

  async def setup(self, empty_buffer: bool = True) -> None:
    """Do nothing: there is no device to open."""

  async def stop(self) -> None:
    """Do nothing: there is no device to close."""

  async def drain(self, *args, **kwargs) -> None:
    """Do nothing: there is no device buffer to empty."""

  def ctrl_transfer(self, *args, **kwargs) -> None:  # type: ignore[override]
    """Take a vendor request and do nothing."""

  def serialize(self) -> dict:
    """The link as a serialized USB, with the reader's serial number."""
    return {"serial_number": READER_SERIAL}

  def _receive(self, payload: bytes) -> None:
    """Record a whole command payload and queue its reply: the first packet at once, the
    continuations after the host's acknowledgement."""
    self.commands.append(payload)
    packets = usb_wrap_payload(self.respond(payload), header=DEVICE_ID)
    self._to_host.append(packets[0])
    self._continuations = packets[1:]

  async def write(self, data: bytes, timeout: Optional[float] = None) -> None:  # type: ignore[override]
    """Take one packet from the host: an acknowledgement releases the reply's continuations; a
    command's packets are reassembled (the first of a long command acknowledged) and the whole
    command answered."""
    assert len(data) <= 64, f"a {len(data)}-byte packet"
    self.packets.append(data)
    self.write_times.append(time.monotonic())
    if data == HOST_ACKNOWLEDGEMENT:
      self._to_host.extend(self._continuations)
      self._continuations = []
      return
    packet_type, value, chunk = data[2], int.from_bytes(data[3:7], "big"), data[7:]
    if packet_type == USB_SINGLE:
      self._receive(chunk[:value])
    elif packet_type == USB_FIRST:
      self._receiving, self._receiving_length = bytearray(chunk), value
      self._to_host.append(bytes([0x00, DEVICE_ID, 0x04, 0x01]))
    elif packet_type == USB_CONTINUATION:
      assert self._receiving is not None
      self._receiving.extend(chunk)
      if len(self._receiving) >= self._receiving_length:
        payload = bytes(self._receiving[: self._receiving_length])
        self._receiving = None
        self._receive(payload)

  async def read(self, timeout: Optional[float] = None, size: Optional[int] = None) -> bytes:  # type: ignore[override]
    """The next packet queued for the host."""
    return self._to_host.popleft()


class ScriptedReader:
  """Answers commands with a recorded session's replies (``responses_tests``).

  Each command but STATUS is answered with the reply recorded for the first unused entry of the
  same payload (a RUN, with ``any_run``, by its command id alone); STATUS is answered with the
  STATUS replies recorded after the last command answered, one per poll, the last repeated.
  Before any command it answers STATUS with ``before``.

  Attributes:
    answered: the command payloads answered from the sessions, in order.
  """

  def __init__(
    self,
    sessions: Sequence[List[Dict[str, Any]]],
    *,
    before: bytes = STATUS_NOT_INITIALIZED,
    any_run: bool = False,
    replace: Optional[Dict[bytes, bytes]] = None,
  ):
    """
    Args:
      sessions: the sessions to answer from, in order.
      before: the STATUS reply before any command.
      any_run: answer a RUN with the recorded RUN's reply whatever its fields.
      replace: replies to give for these command payloads instead of the recorded ones.
    """
    self.entries = [entry for session in sessions for entry in session if entry["command"]]
    self.used = [False] * len(self.entries)
    self.any_run = any_run
    self.replace = replace or {}
    self.statuses: List[bytes] = [before]
    self.position = 0
    self.answered: List[bytes] = []

  def _matches(self, entry: Dict[str, Any], payload: bytes) -> bool:
    """Whether ``entry`` records ``payload``."""
    command = bytes.fromhex(entry["command"])
    if self.any_run and payload[0] == CommandId.RUN:
      return command[0] == CommandId.RUN
    return command == payload

  def __call__(self, payload: bytes) -> bytes:
    """The reply to ``payload``."""
    if payload == bytes([CommandId.STATUS]):
      reply = self.statuses[min(self.position, len(self.statuses) - 1)]
      self.position += 1
      return reply
    if payload in self.replace:
      self.answered.append(payload)
      return self.replace[payload]
    for index, entry in enumerate(self.entries):
      if not self.used[index] and self._matches(entry, payload):
        self.used[index] = True
        self.answered.append(payload)
        last = self.statuses[min(self.position, len(self.statuses) - 1)]
        self.statuses = [bytes.fromhex(status) for status in entry["statuses"]] or [last]
        self.position = 0
        return bytes.fromhex(entry["reply"])
    raise AssertionError(f"the reader was not recorded answering {payload.hex()}")


def make_driver(
  respond: Callable[[bytes], bytes], declared_configuration_json: Optional[str] = None
) -> CLARIOstarFirmware2Driver:
  """A driver on a ``FakeUSB`` answering with ``respond``, polling and pacing without pauses."""
  driver = CLARIOstarFirmware2Driver(
    io=FakeUSB(respond), declared_configuration_json=declared_configuration_json
  )
  driver.default_poll_interval = 0
  driver.measurement_poll_interval = 0
  driver.packet_interval = 0
  return driver


def commands(driver: CLARIOstarFirmware2Driver) -> List[bytes]:
  """The command payloads ``driver`` sent through its ``FakeUSB``, in order, STATUS left out."""
  assert isinstance(driver.io, FakeUSB)
  return [c for c in driver.io.commands if c != bytes([CommandId.STATUS])]


async def set_up(**kwargs: Any) -> CLARIOstarFirmware2Driver:
  """A driver set up against the recorded ``info`` session, then answering from ``read``."""
  driver = make_driver(ScriptedReader([INFO, READ], **kwargs))
  await driver.setup()
  return driver


def find_drawer_out_status() -> bytes:
  """The status the tested reader reported with its drawer out (after the read)."""
  for entry in READ:
    if entry["command"] == DRAWER_OUT.hex():
      return bytes.fromhex(entry["statuses"][-1])
  raise KeyError("drawer out")


class LinkTests(unittest.TestCase):
  """The USB link the driver builds."""

  def test_no_zero_length_packets(self):
    """The reader leaves a long command followed by zero-length packets unanswered."""
    driver = CLARIOstarFirmware2Driver()
    self.assertFalse(driver.io.zero_length_packets)
    self.assertEqual((driver.io._id_vendor, driver.io._id_product), (0x0483, 0xA29A))


class PacketTests(unittest.IsolatedAsyncioTestCase):
  """Packets on the wire."""

  async def test_a_long_command_is_paced(self):
    """The RUN goes as a first packet, the reader's acknowledgement, then two continuations, each
    ``packet_interval`` after the one before."""
    reader = ScriptedReader([READ], any_run=True)
    reader.statuses = [STATUS_MONITORING]
    driver = make_driver(reader)
    driver.packet_interval = 0.015
    await driver.send_command(CommandId.RUN, RUN_ABSORBANCE[1:], retries=1, when_idle=False)
    assert isinstance(driver.io, FakeUSB)
    self.assertEqual([p[2] for p in driver.io.packets], [USB_FIRST, USB_CONTINUATION, 3])
    first, second, third = driver.io.write_times
    self.assertGreaterEqual(second - first, 0.014)
    self.assertGreaterEqual(third - second, 0.014)

  async def test_a_long_reply_is_acknowledged(self):
    """The host acknowledges the first packet of the 625-byte INIT reply, then reads the rest."""
    driver = make_driver(ScriptedReader([INFO]))
    await driver.initialize()
    assert isinstance(driver.io, FakeUSB)
    self.assertIn(HOST_ACKNOWLEDGEMENT, driver.io.packets)
    self.assertEqual(driver._hardware_info_reply, HARDWARE_INFO)


class CommandTests(unittest.TestCase):
  """The commands the driver builds, against the bytes BMG's code builds."""

  def setUp(self):
    self.driver = make_driver(lambda payload: b"")

  def test_absorbance(self):
    """The RUN the tested reader read with."""
    self.assertEqual(
      bytes([CommandId.RUN])
      + self.driver.build_absorbance_run(
        [450, 600], flashes=22, settling_time=0.5, geometry=NUNC_96
      ),
      RUN_ABSORBANCE,
    )

  def test_absorbance_spectrum(self):
    """220-1000 nm in 1 nm steps."""
    self.assertEqual(
      bytes([CommandId.RUN])
      + self.driver.build_absorbance_spectrum_run(
        220, 1000, 1, flashes=22, settling_time=0.5, geometry=NUNC_96
      ),
      RUN_ABSORBANCE_SPECTRUM,
    )

  def test_fluorescence_top_and_bottom(self):
    """From the top at 8.5 mm; from below (BottomMeas) at 4.5 mm."""
    for bottom_optic, focal_height, expected in (
      (False, 8.5, RUN_FLUORESCENCE_TOP),
      (True, 4.5, RUN_FLUORESCENCE_BOTTOM),
    ):
      with self.subTest(bottom_optic=bottom_optic):
        self.assertEqual(
          bytes([CommandId.RUN])
          + self.driver.build_fluorescence_run(
            [VOYAGER_MONOCHROMATOR],
            gains=[1000],
            focal_height=focal_height,
            flashes=20,
            settling_time=0.5,
            bottom_optic=bottom_optic,
            geometry=NUNC_96,
          ),
          expected,
        )

  def test_luminescence(self):
    """All the light through the luminescence lens, at 11.0 mm and at 0 (no focal height)."""
    for focal_height, expected in ((11.0, RUN_LUMINESCENCE), (0, RUN_LUMINESCENCE_NO_FOCAL_HEIGHT)):
      with self.subTest(focal_height=focal_height):
        self.assertEqual(
          bytes([CommandId.RUN])
          + self.driver.build_luminescence_run(
            [LUMINESCENCE_NO_FILTER],
            gains=[3600],
            integration_time=1.0,
            settling_time=0.02,
            focal_height=focal_height,
            geometry=NUNC_96,
          ),
          expected,
        )

  def test_incubator(self):
    """Heat to 37.0 C, monitor, off: both heating plates."""
    self.assertEqual(
      bytes([CommandId.INCUBATOR]) + self.driver.build_incubator(1, 37.0), INCUBATOR_ON_37
    )
    self.assertEqual(
      bytes([CommandId.INCUBATOR]) + self.driver.build_incubator(2, 0), INCUBATOR_MONITOR
    )
    self.assertEqual(
      bytes([CommandId.INCUBATOR]) + self.driver.build_incubator(0, 0), INCUBATOR_OFF
    )

  def test_shake(self):
    """Orbital at 300 rpm for 10 s; for 600 s with Voyager's pause of 1 s every 59 s."""
    self.assertEqual(
      bytes([CommandId.IDLE_MOVE]) + Shaker.build_shake("orbital", 300, 10), SHAKE_ORBITAL_300_10
    )
    self.assertEqual(
      bytes([CommandId.IDLE_MOVE]) + Shaker.build_shake("orbital", 300, 600), SHAKE_ORBITAL_300_600
    )


class EstimateTests(unittest.IsolatedAsyncioTestCase):
  """The run time estimate."""

  async def test_estimate_sets_calc_time_only(self):
    """A time estimate is the RUN with its CalcTimeOnly bit set."""
    reader = ScriptedReader([READ], any_run=True)
    reader.statuses = [STATUS_MONITORING]
    driver = make_driver(reader)
    self.assertEqual(await driver.estimate_run_time(RUN_ABSORBANCE[1:]), 95)
    (run,) = commands(driver)
    self.assertEqual(run[67], RUN_ABSORBANCE[67] | 0x01)
    self.assertEqual(run[:67] + run[68:], RUN_ABSORBANCE[:67] + RUN_ABSORBANCE[68:])


class SetupTests(unittest.IsolatedAsyncioTestCase):
  """Setup, replayed against the tested reader."""

  async def test_setup_reads_what_voyager_reads(self):
    """STATUS, INIT, then the EEPROM's low part and the firmware limits."""
    driver = await set_up()
    self.assertEqual(commands(driver), [INIT, EEPROM_READ, FIRMWARE_LIMITS])
    c = driver.configuration
    self.assertEqual((c.firmware_version, c.firmware_build, c.protocol_version), (2110, 1, 2))
    self.assertEqual(c.serial_number, READER_SERIAL)
    self.assertTrue(c.absorbance and c.fluorescence and c.luminescence and c.bottom_optic)
    self.assertFalse(c.alpha_screen)
    self.assertEqual(c.fixed_filters, {"excitation": {}, "dichroic": {}, "emission": {}})
    assert driver.firmware_limits is not None
    self.assertEqual(driver.firmware_limits.temperature_range, (25.0, 45.0))

  async def test_the_recording_is_what_the_driver_writes(self):
    """``save_configuration`` after setup writes the recording (the serial a placeholder)."""
    driver = await set_up()
    with tempfile.TemporaryDirectory() as directory:
      path = os.path.join(directory, "configuration.json")
      driver.save_configuration(path)
      self.assertEqual(read_configuration(path), read_configuration(RECORDING))

  async def test_setup_against_the_recording(self):
    """A declared configuration that matches is accepted; one that differs is refused."""
    driver = make_driver(ScriptedReader([INFO]), declared_configuration_json=RECORDING)
    await driver.setup()
    declared = read_configuration(RECORDING)
    declared["device"]["luminescence"] = False
    with tempfile.TemporaryDirectory() as directory:
      path = os.path.join(directory, "configuration.json")
      with open(path, "w", encoding="utf-8") as f:
        json.dump(declared, f)
      driver = make_driver(ScriptedReader([INFO]), declared_configuration_json=path)
      with self.assertRaisesRegex(RuntimeError, "luminescence"):
        await driver.setup()

  async def test_firmware_1_is_refused(self):
    """A reader on firmware 1.35 is pointed to the firmware 1.x driver."""
    reply = bytearray(HARDWARE_INFO)
    reply[9:11] = (1350).to_bytes(2, "big")
    driver = make_driver(ScriptedReader([INFO], replace={INIT: bytes(reply)}))
    with self.assertRaisesRegex(RuntimeError, "firmware 1.x take .*CLARIOstarPlus"):
      await driver.setup()

  async def test_firmware_before_2_101_build_6_is_refused(self):
    """2.x firmware older than ``OLDEST_FIRMWARE_2`` is refused."""
    reply = bytearray(HARDWARE_INFO)
    reply[9:11] = (2100).to_bytes(2, "big")
    driver = make_driver(ScriptedReader([INFO], replace={INIT: bytes(reply)}))
    with self.assertRaisesRegex(RuntimeError, "2101 build 6 or later"):
      await driver.setup()


class ReadTests(unittest.IsolatedAsyncioTestCase):
  """The absorbance read, replayed against the tested reader."""

  async def test_absorbance_read(self):
    """RUN, the well list, the data block once announced: the optical densities of the empty
    plate, as BMG's formula gives them."""
    driver = await set_up(any_run=True)
    plate = Thermo_TS_Nunc_96_wellplate_300uL_Fb("plate")
    results = await driver.absorbance.measure([450, 600], plate=plate)
    self.assertEqual(
      [c[:1] for c in commands(driver)[3:]],
      [bytes([CommandId.RUN]), WELL_LIST[:1], NEXT_DATA_BLOCK[:1]],
    )
    self.assertEqual(commands(driver)[4:], [WELL_LIST, NEXT_DATA_BLOCK])
    at_450, at_600 = results
    self.assertEqual((at_450.wavelength, at_600.wavelength), (450, 600))
    self.assertEqual(len(at_450.data), 96)
    self.assertAlmostEqual(at_450.data["A1"], 0.048, places=3)
    self.assertAlmostEqual(at_450.data["G9"], 0.069, places=3)
    self.assertAlmostEqual(statistics.mean(at_450.data.values()), 0.0522, places=4)
    self.assertAlmostEqual(statistics.mean(at_600.data.values()), 0.0469, places=4)
    self.assertIsNone(at_450.temperature)

  async def test_a_refused_run_raises_with_its_quit_codes(self):
    """The quit codes name the reason; the run is stopped."""
    driver = await set_up(any_run=True)
    assert isinstance(driver.io, FakeUSB)
    reader = driver.io.respond
    assert isinstance(reader, ScriptedReader)
    reader.replace[STOP] = STATUS_MONITORING

    def refuse(payload: bytes) -> bytes:
      return RUN_REFUSED if payload[0] == CommandId.RUN else reader(payload)

    driver.io.respond = refuse
    with self.assertRaises(CLARIOstarCommandRefusedError) as raised:
      await driver.absorbance.measure([450], plate=Thermo_TS_Nunc_96_wellplate_300uL_Fb("plate"))
    self.assertEqual(raised.exception.quit_codes[0], 45)
    self.assertEqual(commands(driver)[-1], STOP)

  async def test_the_drawer_must_be_in(self):
    """With the drawer out nothing is sent."""
    driver = await set_up(any_run=True)
    assert isinstance(driver.io, FakeUSB)
    reader = driver.io.respond
    assert isinstance(reader, ScriptedReader)
    reader.statuses = [find_drawer_out_status()]
    reader.position = 0
    with self.assertRaisesRegex(RuntimeError, "drawer is open"):
      await driver.absorbance.measure([450], plate=Thermo_TS_Nunc_96_wellplate_300uL_Fb("plate"))
    self.assertEqual(commands(driver), [INIT, EEPROM_READ, FIRMWARE_LIMITS])

  async def test_a_mode_the_reader_lacks_is_refused(self):
    """The EEPROM says which modes are enabled."""
    driver = await set_up(any_run=True)
    driver.configuration.absorbance = False
    with self.assertRaisesRegex(RuntimeError, "no absorbance"):
      await driver.absorbance.measure([450], plate=Thermo_TS_Nunc_96_wellplate_300uL_Fb("plate"))


class RunningTests(unittest.IsolatedAsyncioTestCase):
  """What the reader runs for the driver: one read, adjustment or shake at a time, stopped when it
  fails, and stopped at a connect when a killed program left it going."""

  async def test_a_second_read_or_shake_is_refused_while_one_runs(self):
    """Nothing is sent: a second RUN would wait for the first and stop it on timing out."""
    driver = await set_up(any_run=True)
    sent = len(commands(driver))
    driver._running = "a read"
    with self.assertRaisesRegex(RuntimeError, "already running a read"):
      await driver.absorbance.measure([450], plate=Thermo_TS_Nunc_96_wellplate_300uL_Fb("plate"))
    with self.assertRaisesRegex(RuntimeError, "already running a read"):
      await driver.shaker.shake("orbital", 300, 10)
    self.assertEqual(len(commands(driver)), sent)

  async def test_a_shake_that_times_out_is_stopped(self):
    driver = await set_up()
    assert isinstance(driver.io, FakeUSB)
    reader = driver.io.respond
    assert isinstance(reader, ScriptedReader)
    reader.replace[SHAKE_ORBITAL_300_10] = STATUS_MONITORING
    reader.replace[STOP] = STATUS_MONITORING
    wait = driver._wait_until_ready

    async def shaking(timeout: Optional[float], *args: Any, **kwargs: Any) -> Any:
      """The wait for the 10 s shake (70 s) times out; any other wait is the driver's."""
      if timeout == 70.0:
        raise TimeoutError("still shaking")
      return await wait(timeout, *args, **kwargs)

    with mock.patch.object(driver, "_wait_until_ready", side_effect=shaking):
      with self.assertRaises(TimeoutError):
        await driver.shaker.shake("orbital", 300, 10)
    self.assertEqual(commands(driver)[-2:], [SHAKE_ORBITAL_300_10, STOP])
    self.assertIsNone(driver._running)

  async def test_a_failed_gain_adjustment_is_stopped(self):
    driver = await set_up()
    assert isinstance(driver.io, FakeUSB)
    reader = driver.io.respond
    assert isinstance(reader, ScriptedReader)
    parameters = bytes(10)
    reader.replace[bytes([CommandId.GAIN_PLATE]) + parameters] = STATUS_MONITORING
    reader.replace[STOP] = STATUS_MONITORING
    with self.assertRaisesRegex(RuntimeError, "without its data"):
      await driver.adjust_gain_and_focus(parameters, timeout=5)
    self.assertEqual(commands(driver)[-1], STOP)
    self.assertIsNone(driver._running)

  async def test_initialize_stops_a_run_left_going_and_senses_the_drawer(self):
    """With a read running, STOP before INIT; the drawer is in after INIT, as the status says."""
    running = next(
      bytes.fromhex(status)
      for entry in READ
      for status in entry["statuses"]
      if CLARIOstarFirmware2Driver._parse_status(bytes.fromhex(status)).busy_command == "RUN"
    )
    reader = ScriptedReader([INFO, READ], before=running)

    def respond(payload: bytes) -> bytes:
      if payload == STOP:
        reader.statuses, reader.position = [STATUS_NOT_INITIALIZED], 0
        return STATUS_MONITORING
      return reader(payload)

    driver = make_driver(respond)
    driver.drawer.drawer_open = True
    await driver.initialize()
    self.assertEqual(commands(driver)[:2], [STOP, INIT])
    self.assertFalse(driver.drawer.drawer_open)
    idle = await set_up()
    self.assertNotIn(STOP, commands(idle))
    self.assertFalse(idle.drawer.drawer_open)


class StatusTests(unittest.IsolatedAsyncioTestCase):
  """Status replies."""

  async def test_temperatures(self):
    """Bottom and top sensors and the humidity."""
    status = CLARIOstarFirmware2Driver._parse_status(STATUS_MONITORING)
    self.assertEqual((status.temperature_bottom, status.temperature_top), (20.6, 21.7))
    self.assertEqual(status.humidity, 23.8)
    self.assertTrue(status.plate_detected)
    self.assertFalse(status.drawer_open)

  async def test_drawer_out(self):
    """The carrier-out flag after the read."""
    status = CLARIOstarFirmware2Driver._parse_status(find_drawer_out_status())
    self.assertTrue(status.drawer_open)
    self.assertFalse(status.busy)

  async def test_a_reader_not_initialized_reports_its_flags(self):
    """STATUS refused with quit code 201 is read as any other."""
    driver = make_driver(lambda payload: STATUS_NOT_INITIALIZED)
    status = await driver.request_status()
    self.assertFalse(status.busy)

  async def test_a_device_error_raises(self):
    """The error codes name the error."""
    driver = make_driver(lambda payload: STATUS_DEVICE_ERROR)
    with self.assertRaises(CLARIOstarDeviceError) as raised:
      await driver.request_status()
    self.assertEqual(raised.exception.error_codes[:2], (1, 2))


if __name__ == "__main__":
  unittest.main()
