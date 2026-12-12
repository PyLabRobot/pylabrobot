"""Offline protocol regressions; no reader connection is opened."""

import json
import unittest
from pathlib import Path
from typing import Optional, Tuple
from unittest.mock import AsyncMock, call, create_autospec, patch

import pytest

from pylabrobot.agilent.biotek.plate_reader_protocol import (
  encode_absorbance,
  encode_fluorescence,
  encode_luminescence,
  parse_assay_response,
  parse_response,
)
from pylabrobot.resources import Plate

TEST_DATA = Path(__file__).parent / "test_data"
PACKET_VECTORS = json.loads((TEST_DATA / "absorbance_packets.json").read_text())["vectors"]
LEGACY_CAPTURE = json.loads((TEST_DATA / "synergy_ht_identity.json").read_text())
TRF_CAPTURE = json.loads((TEST_DATA / "cytation5_trf_reference.json").read_text())
BOTTOM_CAPTURE = json.loads((TEST_DATA / "cytation5_bottom_trf_reference.json").read_text())
SUPPORTED = b"10000000000000000"
UNSUPPORTED = b"00000000000000000"
ASSAY_REPLY = b"0350000000000000010000000000490300000\x03"


@pytest.mark.parametrize("vector", PACKET_VECTORS)
def test_absorbance_packets(vector: dict) -> None:
  """Match independent serializer vectors across all four capability combinations."""
  assert (
    encode_absorbance(
      bounds=tuple(vector["bounds"]),
      wavelength=vector["wavelength"],
      extended_optics=vector["cap2064"],
      extra_read_field=vector["cap2056"],
    )
    == vector["packet"]
  )


@pytest.mark.parametrize("ticks", [10, 20, 50, 60, 1000, 3000])
def test_luminescence_integration_field(ticks: int) -> None:
  """Twenty-millisecond ticks occupy exactly four digits of the optical record."""
  packet = encode_luminescence((1, 3, 1, 3), ticks)
  optics = packet[37:-3]
  assert len(packet) == 88
  assert optics[:3] == "230"
  assert int(optics[3:7]) == ticks
  assert optics[7:14] == "0200200"
  assert optics[14:28] == "-001000-003000"
  assert packet[-3:] == f"{sum(packet[4:-3].encode()) % 256:03}"


def test_luminescence_checksum_hundreds_digit() -> None:
  """The three-digit checksum is computed, including its hundreds digit."""
  packet = encode_luminescence((8, 12, 8, 12), 50)
  assert packet[-3:] == "101"


@pytest.mark.parametrize(
  ("excitation", "emission", "checksum"),
  [(300, 400, "085"), (485, 528, "110")],
)
def test_fluorescence_checksum(excitation: int, emission: int, checksum: str) -> None:
  """The checksum's hundreds digit changes with the wavelengths and well bounds."""
  packet = encode_fluorescence((1, 1, 1, 1), excitation, emission)
  assert packet[:4] == "0084"
  assert len(packet) == 88
  assert packet[-3:] == checksum
  assert not packet.endswith("\x03")


@pytest.mark.parametrize("wavelength, bandwidth", [(500, 9), (620, 30), (700, 50)])
def test_monochromator_luminescence_layout(wavelength: int, bandwidth: int) -> None:
  """The monochromator path replaces broadband selection without enabling excitation."""
  packet = encode_luminescence(
    (1, 3, 1, 3),
    10,
    emission_wavelength=wavelength,
    emission_bandwidth=bandwidth,
    gain=150,
    dynamic_range="standard",
  )
  optics = packet[37:-3]
  assert len(packet) == 88
  assert optics[:14] == f"2500010020{bandwidth:03}0"
  assert optics[14:28] == f"-001000{wavelength:04}000"
  assert optics[28:] == "00000000000000001500"
  assert packet[-3:] == f"{sum(packet[4:-3].encode()) % 256:03}"


@pytest.mark.parametrize("gain", [0, 25, 150, 255])
def test_luminescence_detector_settings(gain: int) -> None:
  """PMT sensitivity and standard range occupy the shared optical record tail."""
  packet = encode_luminescence((1, 3, 1, 3), 10, gain=gain, dynamic_range="standard")
  assert packet[-7:-3] == f"{gain:03}0"
  assert packet[-3:] == f"{sum(packet[4:-3].encode()) % 256:03}"


def test_time_resolved_fluorescence_timing_fields() -> None:
  """The RDOP22 layout places both five-digit timing fields before energy and gain."""
  packet = encode_fluorescence((1, 3, 1, 3), 360, 620, 100, 500)
  assert packet == (
    "0084010103010300012001000011001000001350001002002000360000062000000000001000050021001105"
  )
  optics = packet[37:-3]
  assert optics[28:33] == "00000"
  assert optics[33:38] == "00100"
  assert optics[38:43] == "00500"
  assert optics[43:] == "21001"


@pytest.mark.parametrize("delay, collection", [(-1, 300), (2001, 300), (0, 19), (0, 2001), (1, 0)])
def test_invalid_time_resolved_fields(delay: int, collection: int) -> None:
  """Timing limits also protect the low-level encoder."""
  with pytest.raises(ValueError):
    encode_fluorescence((1, 3, 1, 3), 360, 620, delay, collection)


def test_captured_cytation_trf_frame() -> None:
  """Match the complete captured top-read packet, including gain and checksum."""
  reference = TRF_CAPTURE["packet"]
  packet = encode_fluorescence(
    tuple(TRF_CAPTURE["bounds"]),
    TRF_CAPTURE["excitation_wavelength"],
    TRF_CAPTURE["emission_wavelength"],
    TRF_CAPTURE["delay_microseconds"],
    TRF_CAPTURE["collection_microseconds"],
    gain=TRF_CAPTURE["gain"],
  )
  assert packet == reference
  assert parse_assay_response(bytes.fromhex(TRF_CAPTURE["assay_reply_hex"])) == (
    b"000000000000001000000000000"
  )


def test_captured_bottom_trf_frame() -> None:
  """Match bottom optics, unequal bandwidths, seven low-energy flashes and manual gain."""
  capture = BOTTOM_CAPTURE
  packet = encode_fluorescence(
    tuple(capture["bounds"]),
    capture["excitation_wavelength"],
    capture["emission_wavelength"],
    capture["delay_microseconds"],
    capture["collection_microseconds"],
    gain=capture["gain"],
    dynamic_range=capture["dynamic_range"],
    read_from=capture["read_from"],
    excitation_bandwidth=capture["excitation_bandwidth"],
    emission_bandwidth=capture["emission_bandwidth"],
    flashes=capture["flashes"],
    lamp_energy=capture["lamp_energy"],
  )
  assert packet == capture["packet"]
  assert parse_assay_response(bytes.fromhex(capture["assay_reply_hex"])) == (
    b"000000000000001000000000000"
  )


def test_assay_reply() -> None:
  """Accept the recorded D reply used by the existing reader tests."""
  assert parse_assay_response(ASSAY_REPLY) == b"000000000000001000000000049"


@pytest.mark.parametrize(
  "reply",
  [
    b"999" + ASSAY_REPLY[3:],
    ASSAY_REPLY[:10] + b"1" + ASSAY_REPLY[11:],
    ASSAY_REPLY[:-8] + b"999" + ASSAY_REPLY[-5:],
    ASSAY_REPLY[:-1],
    b"0000\x03",
    b"\x03",
    None,
  ],
)
def test_invalid_assay_reply(reply: Optional[bytes]) -> None:
  """Reject corruption and incomplete replies before starting a measurement."""
  with pytest.raises(ValueError):
    parse_assay_response(reply)


def test_instrument_status() -> None:
  """Expose the instrument's hexadecimal error instead of reporting success."""
  with pytest.raises(RuntimeError, match="0x0A01"):
    parse_assay_response(b"0A01\x03")
  with pytest.raises(ValueError, match="invalid status"):
    parse_response(b"GGGG\x03", "z")


class TestReaderNegotiation(unittest.IsolatedAsyncioTestCase):
  """Exercise command sequencing with simulated FTDI reads and writes."""

  def setUp(self) -> None:
    """Replace the transport before any setup or device discovery."""
    pytest.importorskip("pylibftdi")
    from pylabrobot.agilent.biotek.plate_reader_base import BioTekPlateReaderDriver
    from pylabrobot.io.ftdi import FTDI
    from pylabrobot.resources import cellvis_96_wellplate_350uL_Fb

    self.reader = BioTekPlateReaderDriver()
    self.io = create_autospec(FTDI, instance=True)
    self.io.write.side_effect = len
    self.reader.io = self.io
    self.plate = cellvis_96_wellplate_350uL_Fb("plate")

  async def test_captured_legacy_reader(self) -> None:
    """A real firmware-2.24 reader reports no RDOP22; never send it D/O or y."""
    self.io.read.side_effect = [
      bytes.fromhex(record["hex"])
      for record in LEGACY_CAPTURE["records"]
      if record["direction"] == "rx"
    ]
    await self.reader.setup()
    assert self.reader.version == "2.24"
    with pytest.raises(NotImplementedError, match="Legacy BioTek V/S"):
      await self.reader.read_absorbance(self.plate, self.plate.get_all_items(), 600)
    assert self.io.write.call_args_list == [call(b"e"), call(b"z"), call(b"2000\x03")]

  async def test_older_capability_layouts(self) -> None:
    """Simulated 1.12 replies select the negotiated layout, independently of version."""
    for vector in PACKET_VECTORS:
      if vector["wavelength"] != 580 or vector["bounds"] != [1, 1, 1, 1]:
        continue
      with self.subTest(vector=vector):
        self.io.reset_mock()
        cap2056 = SUPPORTED if vector["cap2056"] else UNSUPPORTED
        cap2064 = SUPPORTED if vector["cap2064"] else UNSUPPORTED
        self.io.read.side_effect = [
          b"\x060000000  Version 1.12   0000\x03",  # Synthetic identity
          b"\x06",
          SUPPORTED + b"0000\x03",
          b"\x06",
          cap2056 + b"0000\x03",
          b"\x06",
          cap2064 + b"0000\x03",
          b"\x06",
          b"0000\x03",  # Geometry
          b"\x06",
          ASSAY_REPLY,
          b"\x060000\x03" + b"01,1,\r000:00:00.0,228,01,01,+0.1917\r\n228\x1a088\x1a0000\x03",
          b"\x062360000\x03",
        ]
        await self.reader.setup()
        result = await self.reader.read_absorbance(self.plate, self.plate["A1"], 580)
        assert self.reader.version == "1.12"
        assert result[0].data[0][0] == 0.1917
        assert result[0].data[0][1] is None
        self.io.write.assert_any_call(vector["packet"].encode())
        assert self.io.write.call_args_list.count(call(b"2000\x03")) == 1
        assert self.io.write.call_args_list.count(call(b"2056\x03")) == 1
        assert self.io.write.call_args_list.count(call(b"2064\x03")) == 1

  async def test_assay_error_does_not_start_read(self) -> None:
    """An invalid D response must not be followed by O."""
    for bad_reply in (ASSAY_REPLY[:10] + b"1" + ASSAY_REPLY[11:], b"0A01\x03"):
      with self.subTest(reply=bad_reply):
        self.reader._capabilities.clear()
        self.reader.clear_plate()
        self.io.reset_mock()
        self.io.read.side_effect = [
          b"\x06",
          SUPPORTED + b"0000\x03",
          b"\x06",
          UNSUPPORTED + b"0000\x03",
          b"\x06",
          UNSUPPORTED + b"0000\x03",
          b"\x06",
          b"0000\x03",
          b"\x06",
          bad_reply,
        ]
        with pytest.raises((ValueError, RuntimeError)):
          await self.reader.read_absorbance(self.plate, self.plate["A1"], 580)
        assert call(b"O") not in self.io.write.call_args_list

  def _patch_optical_read(self, plate: Plate) -> Tuple[AsyncMock, AsyncMock]:
    """Bypass geometry and temperature, replying to every acquisition with one well."""
    self.reader._plate = plate
    patches = (
      patch.object(self.reader, "set_plate", new_callable=AsyncMock),
      patch.object(self.reader, "_temperature_after_read", new_callable=AsyncMock),
      patch.object(self.reader, "_read_until", new_callable=AsyncMock),
      patch.object(self.reader, "send_command", new_callable=AsyncMock),
    )
    mocks = tuple(p.start() for p in patches)
    for p in patches:
      self.addCleanup(p.stop)
    mocks[2].return_value = b"01,1,\r000:00:00.0,237,01,01,0000003\r\n237\x1a132\x1a0000\x03"
    return mocks[2], mocks[3]

  async def test_luminescence_duration_conversion(self) -> None:
    """Fractional and whole-second durations use the same 20 ms counter."""
    _, send_command = self._patch_optical_read(self.plate)
    for duration, ticks in ((0.2, 10), (0.4, 20), (1, 50), (1.2, 60), (20, 1000), (60, 3000)):
      with self.subTest(duration=duration):
        send_command.reset_mock()
        send_command.side_effect = [b"0000\x03", ASSAY_REPLY, b"\x060000\x03"]
        result = await self.reader.read_luminescence(self.plate, self.plate["A1"], 6, duration)
        packet = send_command.call_args_list[1].args[1]
        assert packet[40:44] == f"{ticks:04}"
        assert result[0].data[0][0] == 3

  async def test_luminescence_deadline_covers_each_rectangle(self) -> None:
    """Allow the full integration for every well, including a 384-well plate."""
    from pylabrobot.resources import biorad_384_wellplate_50uL_Vb

    plate = biorad_384_wellplate_50uL_Vb("plate")
    read_until, send_command = self._patch_optical_read(plate)
    for selection, counts in ((["A1:P24"], [384]), (["A1:B2", "P24"], [4, 1])):
      with self.subTest(selection=selection):
        send_command.side_effect = [b"0000\x03"] + [ASSAY_REPLY, b"\x060000\x03"] * len(counts)
        read_until.reset_mock()
        wells = [well for region in selection for well in plate[region]]
        await self.reader.read_luminescence(plate, wells, 6, 60)
        deadlines = [c.kwargs["timeout"] for c in read_until.call_args_list]
        assert deadlines == [60 + count * 60 for count in counts]

  async def test_invalid_luminescence_time_does_not_touch_hardware(self) -> None:
    """Reject invalid integration times before geometry or focus can move the instrument."""
    for duration in (0, -1, 0.1, 0.3, 60.2, float("nan"), float("inf")):
      with self.subTest(duration=duration):
        with pytest.raises(ValueError, match="Integration time"):
          await self.reader.read_luminescence(self.plate, self.plate["A1"], 6, duration)
        self.io.write.assert_not_called()

  async def test_fluorescence_checks_each_reply(self) -> None:
    """Stop at the first rejected or malformed command, before reading results."""

    for replies in (
      [b"0A01\x03"],
      [b"0000\x03", ASSAY_REPLY[:10] + b"1" + ASSAY_REPLY[11:]],
      [b"0000\x03", b"0A01\x03"],
      [b"0000\x03", ASSAY_REPLY, b"0000\x03"],
      [b"0000\x03", ASSAY_REPLY, b"\x060A01\x03"],
    ):
      with (
        self.subTest(replies=replies),
        patch.object(self.reader, "set_plate", new_callable=AsyncMock),
        patch.object(self.reader, "send_command", side_effect=replies) as send,
      ):
        with pytest.raises((ValueError, RuntimeError)):
          await self.reader.read_fluorescence(self.plate, self.plate["A1"], 300, 400, 6)
        assert send.await_count == len(replies)
        self.io.read.assert_not_called()

  async def test_invalid_luminescence_optics_before_movement(self) -> None:
    """Reject unsupported wavelengths and incoherent bandwidth selection before I/O."""
    for options in (
      {"emission_wavelength": 249},
      {"emission_wavelength": 701},
      {"emission_wavelength": 620.5},
      {"emission_bandwidth": 30},
      {"emission_wavelength": 620, "emission_bandwidth": 51},
      {"emission_wavelength": 620, "emission_bandwidth": True},
      {"gain": 256},
      {"dynamic_range": "auto"},
    ):
      with self.subTest(options=options):
        with pytest.raises(ValueError):
          await self.reader.read_luminescence(self.plate, self.plate["A3"], 6, 0.2, **options)
        self.io.write.assert_not_called()

  async def test_invalid_optics_do_not_touch_hardware(self) -> None:
    """Reject malformed PMT, slit, flash and path settings before any connection use."""
    for options in (
      {"gain": 24},
      {"gain": 256},
      {"gain": True},
      {"gain": 100.5},
      {"dynamic_range": "auto"},
      {"read_from": "side"},
      {"excitation_bandwidth": 2},
      {"emission_bandwidth": 51},
      {"excitation_bandwidth": 10.5},
      {"flashes": 0},
      {"flashes": 256},
      {"flashes": True},
      {"lamp_energy": "medium"},
    ):
      with self.subTest(options=options):
        with pytest.raises(ValueError):
          await self.reader.read_fluorescence(self.plate, self.plate["A3"], 360, 620, 6, **options)
        self.io.write.assert_not_called()

  async def test_monochromator_luminescence_probe_and_metadata(self) -> None:
    """The selected probe and recorded metadata must agree."""
    _, send = self._patch_optical_read(self.plate)
    send.side_effect = [b"0000\x03", ASSAY_REPLY, b"\x060000\x03"]
    with patch.object(self.reader, "query_capability", return_value=b"11" + b"0" * 15):
      result = await self.reader.read_luminescence(
        self.plate, self.plate["A1"], 6, 0.2, emission_wavelength=620, emission_bandwidth=30
      )
    assert send.call_args_list[0] == call("t", "620220\x03")
    assert result[0].emission_wavelength == 620
    assert result[0].emission_bandwidth == 30
    assert result[0].data[0][0] == 3

  async def test_bottom_read_skips_probe_and_extends_deadline(self) -> None:
    """A bottom read does not position the top probe, even for a full plate."""
    read, send = self._patch_optical_read(self.plate)
    send.side_effect = [ASSAY_REPLY, b"\x060000\x03"]
    await self.reader.read_fluorescence(
      self.plate, self.plate.get_all_items(), 360, 620, 6, read_from="bottom", flashes=255
    )
    assert [c.args[0] for c in send.call_args_list] == ["D", "O"]
    assert send.call_args_list[0].args[1][37:44] == "3400255"
    assert read.call_args.kwargs["timeout"] > 120

  async def test_bandwidth_capability_before_movement(self) -> None:
    """Reject unsupported widths before setting plate geometry."""
    for capability, bandwidth, error in (
      (UNSUPPORTED, 10, NotImplementedError),
      (b"11" + b"0" * 15, 3, ValueError),
    ):
      with (
        self.subTest(capability=capability, bandwidth=bandwidth),
        patch.object(self.reader, "query_capability", return_value=capability),
        patch.object(self.reader, "set_plate") as set_plate,
        pytest.raises(error),
      ):
        await self.reader.read_fluorescence(
          self.plate, self.plate["A3"], 360, 620, 6, excitation_bandwidth=bandwidth
        )
      set_plate.assert_not_awaited()
      self.io.write.assert_not_called()

  async def test_rejected_luminescence_assay_stops_before_start(self) -> None:
    _, send = self._patch_optical_read(self.plate)
    for reply in (ASSAY_REPLY[:10] + b"1" + ASSAY_REPLY[11:], b"0A01\x03"):
      with self.subTest(reply=reply):
        send.side_effect = [b"0000\x03", reply]
        with pytest.raises((ValueError, RuntimeError)):
          await self.reader.read_luminescence(self.plate, self.plate["A1"], 6, 0.2)
        assert call("O") not in send.call_args_list

  async def test_captured_trf_result(self) -> None:
    """The recorded successful A3 read is parsed into the correct plate position."""
    self.reader._plate = self.plate
    acquired = bytes.fromhex(TRF_CAPTURE["acquisition_reply_hex"])
    assert acquired[:6] == b"\x060000\x03"
    data = self.reader._parse_body(acquired[6:])
    assert data[0][2] == 1
    assert sum(value is not None for row in data for value in row) == 1

  async def test_bottom_read_matches_capture(self) -> None:
    """Replay a recorded bottom read without issuing a top-probe command."""
    read, send = self._patch_optical_read(self.plate)
    read.return_value = bytes.fromhex(BOTTOM_CAPTURE["acquisition_reply_hex"])[6:]
    send.side_effect = [bytes.fromhex(BOTTOM_CAPTURE["assay_reply_hex"]), b"\x060000\x03"]
    with patch.object(self.reader, "query_capability", return_value=b"11" + b"0" * 15):
      result = await self.reader._read_fluorescence(
        self.plate,
        self.plate["A3"],
        360,
        620,
        6,
        100,
        500,
        gain=150,
        dynamic_range="standard",
        read_from="bottom",
        excitation_bandwidth=10,
        emission_bandwidth=30,
        flashes=7,
        lamp_energy="low",
      )
    assert send.call_args_list == [call("D", BOTTOM_CAPTURE["packet"]), call("O")]
    assert result[0].data[0][2] == 0

  async def test_capability_cache_resets_on_connection(self) -> None:
    """A reconnect may have a different capability set."""
    self.io.read.side_effect = [
      b"\x06",
      SUPPORTED + b"0000\x03",
      b"\x060000000  Version 1.12   0000\x03",
      b"\x06",
      UNSUPPORTED + b"0000\x03",
    ]
    assert await self.reader.query_capability(2064) == SUPPORTED
    assert await self.reader.query_capability(2064) == SUPPORTED
    await self.reader.setup()
    assert await self.reader.query_capability(2064) == UNSUPPORTED
    assert self.io.write.call_args_list.count(call(b"2064\x03")) == 2

  async def test_read_start_requires_success_and_ack(self) -> None:
    """Reject an O error or malformed acknowledgement before reading well data."""
    for reply in (b"\x060A01\x03", b"0000\x03", b"\x15" + b"0000\x03"):
      with self.subTest(reply=reply):
        self.reader._capabilities.clear()
        self.reader.clear_plate()
        self.io.reset_mock()
        self.io.read.side_effect = [
          b"\x06",
          SUPPORTED + b"0000\x03",
          b"\x06",
          UNSUPPORTED + b"0000\x03",
          b"\x06",
          UNSUPPORTED + b"0000\x03",
          b"\x06",
          b"0000\x03",
          b"\x06",
          ASSAY_REPLY,
          reply,
        ]
        with pytest.raises((ValueError, RuntimeError)):
          await self.reader.read_absorbance(self.plate, self.plate["A1"], 580)
        assert self.io.write.call_args_list[-1] == call(b"O")

  async def test_bad_capability_reply_is_not_cached(self) -> None:
    """Instrument errors and malformed data are distinct from unsupported features."""
    for reply in (b"0A01\x03", b"10000\x03", b"2" + b"0" * 20 + b"\x03"):
      with self.subTest(reply=reply):
        self.io.read.side_effect = [b"\x06", reply]
        with pytest.raises((ValueError, RuntimeError)):
          await self.reader.query_capability(2064)
        assert 2064 not in self.reader._capabilities

  async def test_unsupported_carrier_speed(self) -> None:
    """Default tray movement still works when speed selection is unsupported."""
    self.io.read.side_effect = [b"\x06", UNSUPPORTED + b"0000\x03", b"\x060000\x03"]
    await self.reader.open()
    assert self.io.write.call_args_list == [call(b"z"), call(b"2138\x03"), call(b"J")]
    with pytest.raises(NotImplementedError, match="carrier speed"):
      await self.reader.open(slow=True)
    assert self.io.write.call_count == 3

  async def test_rejected_geometry_is_not_cached(self) -> None:
    """A geometry error must not mark the plate as configured."""
    self.io.read.side_effect = [b"\x06", SUPPORTED + b"0000\x03", b"\x06", b"0A01\x03"]
    with pytest.raises(RuntimeError, match="BioTek y"):
      await self.reader.set_plate(self.plate)
    assert self.reader._plate is None

  async def test_rejected_command_does_not_send_parameters(self) -> None:
    """A NAK fails immediately rather than waiting for an ACK or writing parameters."""
    self.io.read.side_effect = [b"\x15"]
    with pytest.raises(RuntimeError, match="expected ACK"):
      await self.reader.query_capability(2000)
    self.io.write.assert_called_once_with(b"z")

  async def test_synergy_chunk_preserves_following_frame(self) -> None:
    """A chunk containing O's reply and measurement bytes retains both frames."""
    from pylabrobot.agilent.biotek.synergy.synergy_h1 import SynergyH1

    reader = SynergyH1("reader")
    reader.io = self.io
    self.io.read.side_effect = [b"\x060000\x03measurement\x03"]
    assert await reader.send_command("O") == b"\x060000\x03"
    assert await reader._read_until(b"\x03") == b"measurement\x03"
    self.io.read.assert_awaited_once()

  async def test_synergy_chunk_preserves_parameter_response(self) -> None:
    """Fragmented capability data are assembled correctly by the chunked transport."""
    from pylabrobot.agilent.biotek.synergy.synergy_h1 import SynergyH1

    reader = SynergyH1("reader")
    reader.io = self.io
    self.io.read.side_effect = [b"\x06", SUPPORTED[:5], SUPPORTED[5:] + b"0000", b"\x03"]
    assert await reader.query_capability(2000) == SUPPORTED
