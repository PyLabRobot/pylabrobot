import asyncio
import os
import struct
import unittest
from typing import Collection, Dict, List, Optional, Sequence, Tuple
from unittest.mock import AsyncMock, patch

from pylabrobot.biorad.cfx_opus.cfx_opus import CFXOpus, CFXOpusStartError
from pylabrobot.biorad.cfx_opus.link import (
  CFXOpusError,
  CFXOpusLinkError,
  CFXOpusRefusedError,
  crc16,
)
from pylabrobot.biorad.cfx_opus.protocol import CFXOpusProtocol, TemperatureStep
from pylabrobot.biorad.cfx_opus.status import parse_status

TEST_DATA = os.path.join(os.path.dirname(__file__), "test_data")
FOLDER = "D:\\Bio-Rad\\CFX_3G\\CurrentRun"
RUN_NAME = "20261114_181325_123BR45678_QPCR.zpcr"
RUN_INFO = (
  "<RunInfo>\r\n  <KeyValuePairs>\r\n    <Key>DataFile</Key>\r\n"
  f"    <Value>{RUN_NAME}</Value>\r\n  </KeyValuePairs>\r\n</RunInfo>"
).encode("ascii")


def status_xml(
  run_state: int = 0,
  step: int = 0,
  repeat: int = 0,
  errors: Sequence[str] = (),
  cycles: int = 3,
) -> str:
  """A STATUS? reply as a CFX Opus 96 sent it, with the given state."""
  error_list = "".join(f"<string>{error}</string>" for error in errors)
  return (
    '<?xml version="1.0" encoding="utf-16"?><DeviceStatus '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:xsd="http://www.w3.org/2001/XMLSchema">'
    "<StringStatus>24.9;17.1;0;1;IDLE;0;COMPLETE;32;0;30;1;0;0;0;0;0;25;1;0;0000</StringStatus>"
    f"<RunState>{run_state}</RunState><StepState>2</StepState><StepNumber>{step}</StepNumber>"
    f"<NumberOfSteps>4</NumberOfSteps><CurrentRepeat>{repeat}</CurrentRepeat>"
    f"<TotalRepeat>{cycles - 1}</TotalRepeat><StepTime>30</StepTime><StepRemainingTime>12</StepRemainingTime>"
    "<ElapsedTime>0</ElapsedTime><HoldTime>0</HoldTime><TotalRemainingTime>40</TotalRemainingTime>"
    "<SampleTemp>25</SampleTemp><LidTemp>17.1</LidTemp><BlockTemp>24.9</BlockTemp>"
    "<FaultCount>0</FaultCount><LidPosition>1</LidPosition><SmFaultCount>0</SmFaultCount>"
    f"<Errors>{error_list}</Errors></DeviceStatus>"
  )


def frame(function: int, data: bytes) -> bytes:
  """A reply to ``function`` carrying ``data``, framed as the instrument frames it."""
  body = bytes([0, function]) + data
  head = bytes([0x80 | len(body) >> 8, len(body) & 0xFF]) + body
  return head + crc16(head).to_bytes(2, "big")


def checksum(data: bytes) -> int:
  """The checksum the instrument gives for a download packet, computed apart from the driver."""
  high = low = 0
  for byte in data[0::2]:
    high ^= byte
  for byte in data[1::2]:
    low ^= byte
  return (high << 8) + low


class FakeOpus:
  """Answers a CFXOpus like the instrument: statuses and lid positions in turn, files by name."""

  def __init__(self) -> None:
    """An idle instrument with its lid closed, no run files and nothing going wrong."""
    self.requests: List[bytes] = []
    self.commands: List[str] = []
    self.statuses = [status_xml()]
    self.lid_positions = [3]
    self.files: Dict[str, bytes] = {}
    self.identity = 0x596
    self.cancel_accepted = 1
    self.packet_size = 32000
    self.corrupt_checksum = False
    self.silent_statuses = 0
    # Application commands that run, but whose reply is lost to a USB reset.
    self.dropped: List[str] = []
    # Let other tasks run between a request and its reply, as a real link does.
    self.yields = False
    self.setups = 0
    # The link status the instrument answers each (channel, function) with, in place of a reply.
    self.refused: Dict[Tuple[int, int], int] = {}
    # A port that cannot be opened, as while the cable is out.
    self.unplugged = False
    self._closed = False
    self._pending = b""
    self._download = b""
    self._packet = b""

  async def setup(self) -> None:
    """Open the port, counting the openings; raises OSError while unplugged."""
    if self.unplugged:
      raise OSError(2, "No such file or directory")
    self.setups += 1
    self._closed = False

  async def stop(self) -> None:
    """Close the port."""
    self._closed = True

  async def reset_input_buffer(self) -> None:
    """Drop the reply not yet read; raises RuntimeError on a closed port."""
    if self._closed:
      # As Serial does without an open port.
      raise RuntimeError("Call setup() first for device 'Bio-Rad CFX Opus'.")
    self._pending = b""

  async def read(self, size: int) -> bytes:
    """Up to ``size`` bytes of the pending reply, nothing once it is read."""
    if self.yields:
      future = asyncio.get_running_loop().create_future()
      asyncio.get_running_loop().call_soon(future.set_result, None)
      await future
    data, self._pending = self._pending[:size], self._pending[size:]
    return data

  def _next(self, queue: list):  # type: ignore[type-arg]
    """The next answer of ``queue``; its last one stays, to be given again."""
    return queue.pop(0) if len(queue) > 1 else queue[0]

  def _text_reply(self, text: str) -> bytes:
    """The reply to an application command, carrying ``text``."""
    return frame(0x02, struct.pack(">II", 0, len(text)) + text.encode("ascii"))

  def _application(self, command: str) -> bytes:
    """The reply to the application command ``command``, which is recorded."""
    self.commands.append(command)
    word, _, argument = command.partition(" ")
    if word == "STATUS?" and self.silent_statuses:
      self.silent_statuses -= 1
      return b""
    if word == "STATUS?":
      return self._text_reply("0@" + self._next(self.statuses))
    if word == "LISTALLCURRENTRUNFOLDERFILES":
      return self._text_reply("0@" + "".join(f"{n}*{len(d)}?" for n, d in self.files.items()))
    if word == "CURRENTRUNFOLDERPATH":
      return self._text_reply("0@" + FOLDER)
    if word == "GETFILE?":
      self._download = self.files[argument.rpartition("\\")[2]]
      packets = -(-len(self._download) // self.packet_size)
      return self._text_reply(f"0@{self.packet_size}?{packets}?{len(self._download)}")
    if word == "GETFILEPACKET":
      self._packet, self._download = (
        self._download[: self.packet_size],
        self._download[self.packet_size :],
      )
      return frame(0x02, struct.pack(">II", 0, len(self._packet)) + self._packet)
    if word == "GETFILEPACKETCRC":
      return self._text_reply(f"0@{checksum(self._packet) + self.corrupt_checksum}")
    if word == "OPUSVERSION?":
      return self._text_reply("0@1.3.102.920")
    if word == "REMOTERUN":
      return self._text_reply("0@OK")
    return self._text_reply("0@")

  def _answer(self, channel: int, function: int, arguments: bytes) -> bytes:
    """The reply to ``function`` on ``channel``: a refusal if one is set for it."""
    if (channel, function) in self.refused:
      refusal = bytes([2, self.refused[channel, function], 0xFF])
      return refusal + crc16(refusal).to_bytes(2, "big")
    if channel == 0 and function == 0x02:
      return self._application(arguments[12:].decode("ascii"))
    if channel == 0 and function == 0x03:
      return frame(function, self.identity.to_bytes(4, "big"))
    if channel == 2 and function == 0x04:
      return frame(function, (11).to_bytes(4, "big"))
    if channel == 2 and function == 0x46:
      return frame(function, self.cancel_accepted.to_bytes(2, "big"))
    if channel == 1 and function == 0x04:
      return frame(function, self._next(self.lid_positions).to_bytes(4, "big"))
    return frame(function, b"")

  async def write(self, request: bytes) -> None:
    """Take a request and make its reply pending; raises OSError, with no reply, for an
    application command set to be dropped."""
    self.requests.append(request)
    self._pending = self._answer(request[2], request[4], request[5:-2])
    if self.commands and self.commands[-1].partition(" ")[0] in self.dropped and request[4] == 0x02:
      self.dropped.remove(self.commands[-1].partition(" ")[0])
      self._pending = b""
      raise OSError(6, "Device not configured")


class CFXOpusTestCase(unittest.IsolatedAsyncioTestCase):
  """A CFXOpus talking to a FakeOpus, with waits that take no time."""

  async def asyncSetUp(self) -> None:
    patcher = patch("asyncio.sleep", new=AsyncMock())
    patcher.start()
    self.addCleanup(patcher.stop)
    self.fake = FakeOpus()
    self.opus = CFXOpus(port="fake")
    self.opus.io = self.fake  # type: ignore[assignment]

  def scanner_sets(self) -> List[int]:
    """Parameters of the lid commands sent."""
    return [struct.unpack(">H", r[5:7])[0] for r in self.fake.requests if r[2:5] == b"\x01\x00\x05"]

  def sent(self, channel: int, function: int) -> List[bytes]:
    """The arguments of each request sent for ``function`` on ``channel``."""
    return [r[5:-2] for r in self.fake.requests if (r[2], r[4]) == (channel, function)]


class TestSetup(CFXOpusTestCase):
  """Connecting, and telling a CFX Opus from another device."""

  async def test_setup(self) -> None:
    await self.opus.setup()
    self.assertEqual(self.opus._block, "96")

  async def test_wrong_device(self) -> None:
    self.fake.identity = 0x123
    with self.assertRaisesRegex(CFXOpusError, "not a CFX Opus"):
      await self.opus.setup()
    self.assertTrue(self.fake._closed)

  async def test_a_failed_setup_closes_the_port(self) -> None:
    self.fake.refused[2, 0x04] = 0x25
    with self.assertRaises(CFXOpusRefusedError):
      await self.opus.setup()
    self.assertTrue(self.fake._closed)


class TestPortLookup(unittest.IsolatedAsyncioTestCase):
  """Finding the instrument's port by its USB adapter, each time the port is opened."""

  SERIAL_NUMBER = "TEST ADAPTER 999"

  def find(
    self, vid_pid_pairs: Collection[Tuple[int, int]], serial_number: Optional[str] = None
  ) -> List[str]:
    """Stands in for `find_serial_ports`: the connected ports, noting what was asked for."""
    self.asked.append((list(vid_pid_pairs), serial_number))
    return list(self.connected)

  def link(self, port: Optional[str]) -> FakeOpus:
    """Stands in for the serial link to ``port``: the fake instrument, noting the port."""
    self.linked.append(port)
    return self.fake

  async def asyncSetUp(self) -> None:
    for target, replacement in (
      ("asyncio.sleep", AsyncMock()),
      ("pylabrobot.biorad.cfx_opus.cfx_opus.find_serial_ports", self.find),
      ("pylabrobot.biorad.cfx_opus.cfx_opus._link", self.link),
    ):
      patcher = patch(target, new=replacement)
      patcher.start()
      self.addCleanup(patcher.stop)
    self.fake = FakeOpus()
    # The ports of the adapters connected now that match what was asked for.
    self.connected = ["/dev/cu.usbserial-110"]
    self.asked: List[Tuple[List[Tuple[int, int]], Optional[str]]] = []
    self.linked: List[Optional[str]] = []

  async def test_the_port_is_found_by_the_adapters_usb_id_and_serial_number(self) -> None:
    opus = CFXOpus(usb_serial_number=self.SERIAL_NUMBER)
    await opus.setup()
    self.assertEqual(self.asked, [([(0x0403, 0x6014)], self.SERIAL_NUMBER)])
    self.assertEqual(self.linked[-1], "/dev/cu.usbserial-110")

  async def test_any_adapter_with_the_usb_id_is_taken_without_a_serial_number(self) -> None:
    await CFXOpus().setup()
    self.assertEqual(self.asked, [([(0x0403, 0x6014)], None)])

  async def test_the_port_is_looked_up_again_after_the_cable_moved(self) -> None:
    opus = CFXOpus(usb_serial_number=self.SERIAL_NUMBER)
    await opus.setup()
    # Another USB socket: the port has another name there.
    self.connected = ["/dev/cu.usbserial-230"]
    self.fake.dropped = ["STATUS?"]
    self.assertEqual((await opus.request_status()).run_state, "idle")
    self.assertEqual(self.linked[-1], "/dev/cu.usbserial-230")
    self.assertEqual(self.fake.setups, 2)

  async def test_an_instrument_that_is_not_connected_is_reported(self) -> None:
    self.connected = []
    opus = CFXOpus(usb_serial_number=self.SERIAL_NUMBER)
    with self.assertRaisesRegex(
      CFXOpusError, f"no CFX Opus is connected.*0403:6014 with serial number '{self.SERIAL_NUMBER}'"
    ):
      await opus.setup()
    self.assertEqual(self.fake.setups, 0)

  async def test_an_unplugged_instrument_is_a_link_failure_until_it_is_back(self) -> None:
    opus = CFXOpus(usb_serial_number=self.SERIAL_NUMBER)
    await opus.setup()
    self.connected = []
    self.fake.dropped = ["STATUS?"]
    with self.assertRaisesRegex(CFXOpusLinkError, "did not reopen: no CFX Opus is connected"):
      await opus.request_status()
    self.connected = ["/dev/cu.usbserial-230"]
    self.assertEqual((await opus.request_status()).run_state, "idle")
    self.assertEqual(self.linked[-1], "/dev/cu.usbserial-230")

  async def test_two_adapters_that_match_are_not_guessed_between(self) -> None:
    self.connected = ["/dev/cu.usbserial-110", "/dev/cu.usbserial-230"]
    with self.assertRaisesRegex(
      CFXOpusError, "more than one.*/dev/cu.usbserial-110, /dev/cu.usbserial-230"
    ):
      await CFXOpus().setup()
    self.assertEqual(self.fake.setups, 0)

  async def test_a_given_port_is_not_looked_up(self) -> None:
    opus = CFXOpus(port="/dev/cu.usbserial-110")
    await opus.setup()
    self.fake.dropped = ["STATUS?"]
    await opus.request_status()
    self.assertEqual((self.asked, self.linked), ([], ["/dev/cu.usbserial-110"]))

  async def test_a_port_and_a_serial_number_together_are_refused(self) -> None:
    with self.assertRaisesRegex(ValueError, "not both"):
      CFXOpus(port="/dev/cu.usbserial-110", usb_serial_number=self.SERIAL_NUMBER)


class TestStatus(CFXOpusTestCase):
  """Reading the status, and what a failed, refused or malformed reply leads to."""

  async def test_status(self) -> None:
    self.fake.statuses = [status_xml(run_state=1, step=2, repeat=1, errors=["Error 71 - bad"])]
    status = await self.opus.request_status()
    self.assertEqual((status.run_state, status.step_state), ("running", "dwell"))
    progress = status.progress
    self.assertEqual((progress.step, progress.cycle, progress.cycles), (2, 2, 3))
    self.assertEqual((status.temperatures.block, status.lid_position), (24.9, "closed"))
    self.assertEqual(status.errors, ("Error 71 - bad",))
    self.assertTrue(status.is_active)

  async def test_dropped_link_reconnects_and_asks_again(self) -> None:
    self.fake.dropped = ["STATUS?"]
    self.assertEqual((await self.opus.request_status()).run_state, "idle")
    self.assertEqual(self.fake.setups, 1)
    self.assertEqual(self.fake.commands, ["STATUS?", "STATUS?"])

  async def test_missed_reply_is_asked_again(self) -> None:
    self.fake.silent_statuses = 1
    self.opus.reply_timeout = 0.01
    self.assertEqual((await self.opus.request_status()).run_state, "idle")

  async def test_a_refusal_is_the_instruments_answer_not_a_broken_link(self) -> None:
    self.fake.refused[0, 0x02] = 0x2C
    with self.assertRaisesRegex(CFXOpusRefusedError, "0x2C: call not allowed") as raised:
      await self.opus.request_status()
    self.assertNotIsInstance(raised.exception, CFXOpusLinkError)
    # Neither reconnected nor asked again.
    self.assertEqual((self.fake.setups, len(self.fake.requests)), (0, 1))

  async def test_a_port_that_does_not_reopen_is_a_link_failure_until_it_does(self) -> None:
    self.fake.dropped = ["STATUS?"]
    self.fake.unplugged = True
    with self.assertRaisesRegex(CFXOpusLinkError, "did not reopen"):
      await self.opus.request_status()
    self.fake.unplugged = False
    self.assertEqual((await self.opus.request_status()).run_state, "idle")

  async def test_a_status_without_a_field_is_refused(self) -> None:
    for field in ("RunState", "LidPosition", "Errors", "BlockTemp"):
      whole = status_xml(run_state=1)
      start, end = whole.index(f"<{field}>"), whole.index(f"</{field}>") + len(f"</{field}>")
      self.fake.statuses = [whole[:start] + whole[end:]]
      with self.assertRaisesRegex(CFXOpusError, f"the status has no {field}"):
        await self.opus.request_status()

  async def test_a_status_that_is_not_the_document_is_refused(self) -> None:
    self.fake.statuses = ["<DeviceStatus><RunState>idle</RunState><Errors /></DeviceStatus>"]
    with self.assertRaisesRegex(CFXOpusError, "RunState is not a number"):
      await self.opus.request_status()
    self.fake.statuses = ["not a status"]
    with self.assertRaisesRegex(CFXOpusError, "not well-formed XML"):
      await self.opus.request_status()


class TestLid(CFXOpusTestCase):
  """Opening and closing the lid."""

  async def test_open_lid(self) -> None:
    self.fake.lid_positions = [3, 2, 1]
    await self.opus.open_lid()
    self.assertEqual(self.scanner_sets(), [0x71])

  async def test_lid_already_open(self) -> None:
    self.fake.lid_positions = [1]
    await self.opus.open_lid()
    self.assertEqual(self.scanner_sets(), [])

  async def test_lid_closed_after_a_run(self) -> None:
    self.fake.lid_positions = [7]
    await self.opus.close_lid()
    self.assertEqual(self.scanner_sets(), [])

  async def test_lid_timeout_stops_the_lid(self) -> None:
    self.fake.lid_positions = [3, 2]
    with self.assertRaisesRegex(CFXOpusError, "lid open"):
      await self.opus.open_lid(timeout=0)
    self.assertEqual(self.scanner_sets(), [0x71, 0x66])

  async def test_lid_refused_during_a_run(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    with self.assertRaisesRegex(CFXOpusError, "run state running"):
      await self.opus.open_lid()
    self.assertEqual(self.scanner_sets(), [])


class TestFaults(CFXOpusTestCase):
  """Clearing the faults of the two boards."""

  def cleared(self) -> List[Tuple[int, int, bytes]]:
    """The fault-clearing requests sent, as channel, function and arguments, in order."""
    return [
      (r[2], r[4], r[5:-2])
      for r in self.fake.requests
      if (r[2], r[4]) in ((1, 0x05), (1, 0x21), (2, 0x05))
    ]

  async def test_clear_faults_clears_both_boards_and_the_abort_state(self) -> None:
    aborted = status_xml(run_state=8, errors=["Error 22 - Hardware error aborted run"])
    self.fake.statuses = [aborted, aborted, status_xml()]
    await self.opus.clear_faults()
    self.assertEqual(
      self.cleared(),
      [
        (2, 0x05, bytes.fromhex("006900000000")),
        (2, 0x05, bytes.fromhex("005400000000")),
        (1, 0x21, b""),
        (1, 0x05, bytes.fromhex("001F00000000")),
      ],
    )
    # Returned only once the status showed the instrument idle without errors.
    self.assertEqual(self.fake.statuses, [status_xml()])

  async def test_clear_faults_sends_nothing_to_an_instrument_without_faults(self) -> None:
    self.fake.statuses = [status_xml(run_state=4)]
    await self.opus.clear_faults()
    self.assertEqual(self.cleared(), [])

  async def test_clear_faults_refused_during_a_run(self) -> None:
    self.fake.statuses = [status_xml(run_state=2, errors=["Error 31 - Lid heating failure"])]
    with self.assertRaisesRegex(CFXOpusError, "a protocol runs"):
      await self.opus.clear_faults()
    self.assertEqual(self.cleared(), [])

  async def test_clear_faults_reports_what_the_instrument_still_shows(self) -> None:
    self.fake.statuses = [status_xml(errors=["Error 31 - Lid heating failure"])]
    with self.assertRaisesRegex(
      CFXOpusError, "still reports run state idle.*Error 31.*touchscreen"
    ):
      await self.opus.clear_faults(timeout=0)
    self.assertEqual(len(self.cleared()), 4)


PROTOCOL = CFXOpusProtocol([TemperatureStep(25, 30)], volume=0, lid_temperature=None)


class TestProtocol(CFXOpusTestCase):
  """Starting a protocol, following it and changing it while it runs."""

  async def test_start_waits_past_the_previous_run_complete(self) -> None:
    complete, running = status_xml(run_state=4), status_xml(run_state=1)
    self.fake.statuses = [complete, complete, complete, running]
    await self.opus.start_protocol(PROTOCOL)
    self.assertEqual(self.fake.statuses, [running])

  async def test_start(self) -> None:
    self.fake.statuses = [status_xml(), status_xml(run_state=1)]
    await self.opus.start_protocol(PROTOCOL, name="LINKTEST")
    self.assertIn(
      'REMOTERUN "A","False","False","LINKTEST","","","True","BLOCK"'
      "@METHOD BLOCK;HOTLID 0,30;VOLUME 0;TEMP 25.0,30;END",
      self.fake.commands,
    )

  async def test_protocol_not_started(self) -> None:
    self.fake.statuses = [status_xml(), status_xml(errors=["Error 80 - illegal VOLUME"])]
    with self.assertRaisesRegex(CFXOpusStartError, "did not start.*Error 80"):
      await self.opus.start_protocol(PROTOCOL, start_timeout=0)

  async def test_start_refused_with_errors(self) -> None:
    self.fake.statuses = [status_xml(errors=["Error 80 - fault"])]
    with self.assertRaisesRegex(CFXOpusError, "cannot start") as raised:
      await self.opus.start_protocol(PROTOCOL)
    # Nothing was sent, so nothing has changed on the instrument.
    self.assertNotIsInstance(raised.exception, CFXOpusStartError)
    self.assertFalse(any(c.startswith("REMOTERUN") for c in self.fake.commands))

  async def test_a_run_that_stops_without_an_ended_file_is_not_waited_for_forever(self) -> None:
    self.fake.files = {"begun": b"", "Read00001.Plateread": b""}
    self.fake.statuses = [status_xml(run_state=1), status_xml(run_state=7)]
    with self.assertRaisesRegex(CFXOpusError, "run state cancel.*no 'ended' file"):
      await self.opus.wait_for_protocol(end_timeout=0)

  async def test_run_returns_plate_reads(self) -> None:
    with open(os.path.join(TEST_DATA, "all_channels.Plateread"), "rb") as file:
      self.fake.files = {"begun": b"", "Read00001.Plateread": file.read(), "ended": b""}
    self.fake.statuses = [status_xml(), status_xml(run_state=1), status_xml(run_state=4)]
    reads = await self.opus.run_protocol(PROTOCOL)
    self.assertEqual([read.channels for read in reads], [(1, 2, 3, 4, 5, 6)])

  async def test_errors_during_a_run(self) -> None:
    self.fake.statuses = [status_xml(run_state=1, errors=["Error 75 - lid"])]
    with self.assertRaisesRegex(CFXOpusError, "Error 75"):
      await self.opus.wait_for_protocol()

  async def test_pause_is_idempotent(self) -> None:
    self.fake.statuses = [status_xml(run_state=2)]
    await self.opus.pause_protocol()
    self.assertNotIn("PAUSE", self.fake.commands)

  async def test_pause_that_ran_is_not_sent_again_after_a_drop(self) -> None:
    self.fake.statuses = [status_xml(run_state=1), status_xml(run_state=2)]
    self.fake.dropped = ["PAUSE"]
    await self.opus.pause_protocol()
    self.assertEqual(self.fake.commands.count("PAUSE"), 1)

  async def test_start_confirmed_after_a_dropped_reply(self) -> None:
    self.fake.statuses = [status_xml(), status_xml(run_state=1)]
    self.fake.dropped = ["REMOTERUN"]
    await self.opus.start_protocol(PROTOCOL)
    self.assertEqual(sum(c.startswith("REMOTERUN") for c in self.fake.commands), 1)

  async def test_pause_without_a_run(self) -> None:
    with self.assertRaisesRegex(CFXOpusError, "no protocol runs"):
      await self.opus.pause_protocol()

  async def test_cancel(self) -> None:
    self.fake.statuses = [status_xml(run_state=1), status_xml()]
    self.assertTrue(await self.opus.cancel_protocol())
    self.assertEqual(len(self.sent(2, 0x46)), 1)

  async def test_cancel_with_nothing_running_sends_nothing(self) -> None:
    self.fake.statuses = [status_xml(run_state=4)]
    self.assertFalse(await self.opus.cancel_protocol())
    self.assertEqual(self.sent(2, 0x46), [])

  async def test_cancel_refused(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    self.fake.cancel_accepted = 0
    with self.assertRaisesRegex(CFXOpusError, "refused"):
      await self.opus.cancel_protocol()

  async def test_cancel_answered_with_a_link_status_is_not_sent_again(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    self.fake.refused[2, 0x46] = 0x2C
    with self.assertRaisesRegex(CFXOpusRefusedError, "0x2C"):
      await self.opus.cancel_protocol()
    self.assertEqual((len(self.sent(2, 0x46)), self.fake.setups), (1, 0))

  async def test_a_change_is_not_sent_again_while_the_status_cannot_be_read(self) -> None:
    running = parse_status(status_xml(run_state=1))
    self.fake.dropped = ["PAUSE"]
    with patch.object(
      self.opus, "request_status", AsyncMock(side_effect=[running, CFXOpusLinkError("no reply")])
    ):
      with self.assertRaisesRegex(CFXOpusLinkError, "no reply"):
        await self.opus.pause_protocol()
    self.assertEqual(self.fake.commands.count("PAUSE"), 1)

  async def test_skip_step(self) -> None:
    definition = "METHOD BLOCK;HOTLID 0,30;VOLUME 0;TEMP 25.0,30;GOTO 1,2;END"
    self.fake.files = {"ProtocolRunDefinition.txt": definition.encode()}
    self.fake.statuses = [
      status_xml(run_state=1, step=3, repeat=1),
      status_xml(run_state=1, step=1),
    ]
    await self.opus.skip_step(step=3, cycle=2)
    self.assertIn(f"SKIPSTEP 3*2*{definition}", self.fake.commands)

  async def test_skip_a_step_already_passed(self) -> None:
    self.fake.statuses = [status_xml(run_state=1, step=3, repeat=1)]
    await self.opus.skip_step(step=3, cycle=1)
    self.assertFalse(any(c.startswith("SKIPSTEP") for c in self.fake.commands))

  async def test_set_cycles_before_the_status_shows_it(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    await self.opus.set_cycles(5)
    await self.opus.set_cycles(5)
    await self.opus.set_cycles(6)
    self.assertEqual(
      [c for c in self.fake.commands if c.startswith("ADDCYCLES")], ["ADDCYCLES 2", "ADDCYCLES 1"]
    )
    with self.assertRaisesRegex(CFXOpusError, "already runs 6"):
      await self.opus.set_cycles(4)

  async def test_set_cycles_in_a_later_cycle_of_the_same_length(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    await self.opus.set_cycles(5)
    self.fake.statuses = [status_xml(run_state=1, cycles=5)]
    await self.opus.request_status()
    self.fake.statuses = [status_xml(run_state=1)]
    await self.opus.set_cycles(5)
    self.assertEqual(self.fake.commands.count("ADDCYCLES 2"), 2)

  async def test_set_cycles_dropped_is_reported(self) -> None:
    self.fake.statuses = [status_xml(run_state=1)]
    self.fake.dropped = ["ADDCYCLES"]
    with self.assertRaisesRegex(CFXOpusLinkError, "may have been added"):
      await self.opus.set_cycles(5)


class TestFiles(CFXOpusTestCase):
  """Downloading the files of the current run."""

  async def test_download_in_packets(self) -> None:
    self.fake.files = {"runlog.xml": bytes(range(256)) * 3}
    self.fake.packet_size = 300
    self.assertEqual(await self.opus.download_run_file("runlog.xml"), bytes(range(256)) * 3)

  async def test_checksum_mismatch(self) -> None:
    self.fake.files = {"runlog.xml": b"abc"}
    self.fake.corrupt_checksum = True
    with self.assertRaisesRegex(CFXOpusError, "checksum"):
      await self.opus.download_run_file("runlog.xml")

  async def test_downloads_at_once_keep_their_own_bytes(self) -> None:
    self.fake.files = {"a.txt": b"a" * 900, "b.txt": b"b" * 900}
    self.fake.packet_size = 100
    self.fake.yields = True
    a, b = await asyncio.gather(
      self.opus.download_run_file("a.txt"), self.opus.download_run_file("b.txt")
    )
    self.assertEqual((a, b), (b"a" * 900, b"b" * 900))

  async def test_file_names_stay_in_the_run_folder(self) -> None:
    with self.assertRaises(ValueError):
      await self.opus.download_run_file("..\\Logs\\x.txt")

  async def test_the_run_folder_names_the_run_it_is_of(self) -> None:
    self.fake.files = {"begun": b"", "RunInfo.xml": RUN_INFO}
    self.assertEqual(await self.opus.request_run_identity(), RUN_NAME)
    self.assertEqual(self.fake.commands[2], f"GETFILE? {FOLDER}\\RunInfo.xml")

  async def test_run_information_the_folder_does_not_list_is_not_asked_for(self) -> None:
    self.fake.files = {"begun": b""}
    self.assertIsNone(await self.opus.request_run_identity())
    self.assertEqual(self.fake.commands, ["LISTALLCURRENTRUNFOLDERFILES"])

  async def test_run_information_that_names_no_run_is_an_error(self) -> None:
    self.fake.files = {"RunInfo.xml": b"<RunInfo></RunInfo>"}
    with self.assertRaisesRegex(CFXOpusError, "has 0 DataFile rows"):
      await self.opus.request_run_identity()


class TestTouchscreenLock(CFXOpusTestCase):
  """Locking the touchscreen, and keeping a lock alive until it is undone."""

  async def test_unconfirmed_touchscreen_is_left_alone(self) -> None:
    try:
      with self.assertRaises(ValueError):
        await self.opus.lock_touchscreen()
    finally:
      await self.opus.stop()
    self.assertEqual(self.fake.commands, [])

  async def test_refused_lock_does_not_unlock_on_stop(self) -> None:
    self.fake.refused[0, 0x02] = 0x2C
    with self.assertRaises(CFXOpusRefusedError):
      await self.opus.lock_touchscreen(confirmed_unlocked=True)
    del self.fake.refused[0, 0x02]
    await self.opus.stop()
    self.assertNotIn("FRONTENDLOCKED OFF", self.fake.commands)

  async def test_a_lock_whose_reply_is_lost_is_kept_alive_and_can_be_undone(self) -> None:
    self.fake.dropped = ["FRONTENDLOCKED"]
    with self.assertRaises(CFXOpusLinkError):
      await self.opus.lock_touchscreen(confirmed_unlocked=True)
    self.assertIsNotNone(self.opus._keep_alive)
    await self.opus.unlock_touchscreen()
    self.assertIn("FRONTENDLOCKED OFF", self.fake.commands)
    self.assertIsNone(self.opus._keep_alive)

  async def test_refused_retry_preserves_cleanup_after_lost_reply(self) -> None:
    self.fake.dropped = ["FRONTENDLOCKED"]
    with self.assertRaises(CFXOpusLinkError):
      await self.opus.lock_touchscreen(confirmed_unlocked=True)
    self.fake.refused[0, 0x02] = 0x2C
    with self.assertRaises(CFXOpusRefusedError):
      await self.opus.lock_touchscreen()
    del self.fake.refused[0, 0x02]
    await self.opus.stop()
    self.assertIn("FRONTENDLOCKED OFF", self.fake.commands)

  async def test_a_lock_that_failed_is_asked_again_until_confirmed(self) -> None:
    self.fake.dropped = ["FRONTENDLOCKED"]
    with self.assertRaises(CFXOpusLinkError):
      await self.opus.lock_touchscreen(confirmed_unlocked=True)
    keep_alive = self.opus._keep_alive
    await self.opus.lock_touchscreen()
    await self.opus.lock_touchscreen()
    # Once lost, then confirmed; the confirmed lock is not asked for again.
    self.assertEqual(self.fake.commands.count("FRONTENDLOCKED ON"), 2)
    self.assertIs(self.opus._keep_alive, keep_alive)
    await self.opus.stop()

  async def test_a_refused_lock_is_asked_again(self) -> None:
    self.fake.refused[0, 0x02] = 0x2C
    with self.assertRaises(CFXOpusRefusedError):
      await self.opus.lock_touchscreen(confirmed_unlocked=True)
    del self.fake.refused[0, 0x02]
    await self.opus.lock_touchscreen(confirmed_unlocked=True)
    self.assertEqual(self.fake.commands, ["FRONTENDLOCKED ON"])
    await self.opus.stop()

  async def test_a_failed_unlock_keeps_the_lock_alive_to_retry(self) -> None:
    await self.opus.lock_touchscreen(confirmed_unlocked=True)
    self.fake.dropped = ["FRONTENDLOCKED", "FRONTENDLOCKED"]
    with self.assertRaises(CFXOpusLinkError):
      await self.opus.unlock_touchscreen()
    self.assertIsNotNone(self.opus._keep_alive)
    await self.opus.unlock_touchscreen()
    self.assertIsNone(self.opus._keep_alive)
    self.assertEqual(self.fake.commands.count("FRONTENDLOCKED OFF"), 3)

  async def test_lock_and_stop(self) -> None:
    await self.opus.lock_touchscreen(confirmed_unlocked=True)
    await self.opus.lock_touchscreen(confirmed_unlocked=True)
    await self.opus.stop()
    self.assertEqual(
      [c for c in self.fake.commands if c.startswith("FRONTENDLOCKED")],
      ["FRONTENDLOCKED ON", "FRONTENDLOCKED OFF"],
    )
