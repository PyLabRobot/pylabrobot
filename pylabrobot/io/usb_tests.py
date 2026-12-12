"""USB transfer boundaries tested without opening a hardware connection."""

import errno
import unittest
from array import array
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pylabrobot.io import usb as usb_module
from pylabrobot.io.usb import USB, USBValidator


class USBError(OSError):
  """pyusb's `usb.core.USBError`: libusb's message, its error code and the matching errno."""

  def __init__(self, strerror: str, error_code: int, errno_: int) -> None:
    super().__init__(errno_, strerror)
    self.backend_error_code = error_code


class USBTimeoutError(USBError):
  """pyusb's `usb.core.USBTimeoutError`, raised for libusb's LIBUSB_ERROR_TIMEOUT."""


def fake_usb() -> SimpleNamespace:
  """A stand-in for the `usb` package, so no test needs libusb."""
  return SimpleNamespace(
    util=SimpleNamespace(find_descriptor=Mock()),
    core=SimpleNamespace(USBError=USBError, USBTimeoutError=USBTimeoutError),
  )


def timed_out() -> USBTimeoutError:
  """No transfer completed within the read's timeout."""
  return USBTimeoutError("Operation timed out", -7, errno.ETIMEDOUT)


def stalled() -> USBError:
  """The endpoint answered with a STALL (LIBUSB_ERROR_PIPE)."""
  return USBError("Pipe error", -9, errno.EPIPE)


def gone() -> USBError:
  """The device was disconnected (LIBUSB_ERROR_NO_DEVICE)."""
  return USBError("No such device (it may have been disconnected)", -4, errno.ENODEV)


class USBReadTests(unittest.IsolatedAsyncioTestCase):
  """Keep USB transfer completion separate from individual endpoint packets."""

  async def asyncSetUp(self) -> None:
    """Attach a mock device and an executor without device discovery."""
    patcher = patch.object(usb_module, "usb", fake_usb(), create=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.io = USB(1, 2, "mock USB")
    self.device = Mock()
    self.io.dev = self.device
    self.io.read_endpoint = Mock(wMaxPacketSize=64, bEndpointAddress=0x81)
    self.io._read_executor = ThreadPoolExecutor(max_workers=1)

  async def asyncTearDown(self) -> None:
    """Release the fixture worker after all reads finish."""
    self.io._shutdown_executors()

  async def test_packet_aligned_reply_does_not_consume_next_reply(self) -> None:
    """A 64-byte result from a larger request has already consumed its ZLP."""
    self.device.read.side_effect = [b"a" * 64, b"next reply"]
    self.assertEqual(await self.io.read(), b"a" * 64)
    self.device.read.assert_called_once_with(self.io.read_endpoint, 4032, timeout=3000)
    self.assertEqual(await self.io.read(), b"next reply")

  async def test_multiple_packets_fit_one_transfer(self) -> None:
    """Read the complete 384-byte reply and its terminator in one request."""
    self.device.read.return_value = b"a" * 384
    self.assertEqual(await self.io.read(), b"a" * 384)
    self.device.read.assert_called_once_with(self.io.read_endpoint, 4032, timeout=3000)

  async def test_full_transfer_continues_until_short_transfer(self) -> None:
    """A filled buffer is not a response boundary."""
    self.device.read.side_effect = [b"a" * 4032, b"b" * 65]
    self.assertEqual(await self.io.read(), b"a" * 4032 + b"b" * 65)
    self.assertEqual([call.args[1] for call in self.device.read.call_args_list], [4032, 4032])

  async def test_full_transfer_followed_by_zlp(self) -> None:
    """Preserve a response that exactly fills the host buffer."""
    self.device.read.side_effect = [b"a" * 4032, b"", b"next reply"]
    self.assertEqual(await self.io.read(), b"a" * 4032)
    self.assertEqual(self.device.read.call_count, 2)
    self.assertEqual(await self.io.read(), b"next reply")

  async def test_high_speed_endpoint_uses_larger_default_buffer(self) -> None:
    """A 512-byte endpoint uses a packet-aligned buffer without combining responses."""
    self.io.read_endpoint = Mock(wMaxPacketSize=512, bEndpointAddress=0x81)
    self.device.read.side_effect = [b"a" * 512, b"next reply"]
    self.assertEqual(await self.io.read(), b"a" * 512)
    self.device.read.assert_called_once_with(self.io.read_endpoint, 4096, timeout=3000)
    self.assertEqual(await self.io.read(), b"next reply")

  async def test_explicit_size_uses_transfer_length_for_completion(self) -> None:
    """A short transfer must not concatenate the next response to a packet-sized reply."""
    self.device.read.side_effect = [b"a" * 64, b"next reply"]
    self.assertEqual(await self.io.read(size=512), b"a" * 64)
    self.assertEqual(self.device.read.call_count, 1)
    self.assertEqual(await self.io.read(), b"next reply")

  async def test_explicit_size_is_an_upper_bound(self) -> None:
    """An explicitly filled byte limit returns without starting another read."""
    self.device.read.side_effect = [b"a" * 128, b"next reply"]
    self.assertEqual(await self.io.read(size=128), b"a" * 128)
    self.device.read.assert_called_once_with(self.io.read_endpoint, 128, timeout=3000)

  async def test_empty_completion_is_not_an_empty_response(self) -> None:
    """Skip an empty completion before a response has started."""
    self.device.read.side_effect = [b"", b"reply"]
    self.assertEqual(await self.io.read(), b"reply")

  async def test_alternate_endpoint_determines_buffer_alignment(self) -> None:
    """Round the requested buffer for the selected endpoint's packet size."""
    endpoint = Mock(wMaxPacketSize=512, bEndpointAddress=0x83)
    self.device.get_active_configuration.return_value = {(0, 0): [endpoint]}
    self.device.read.return_value = b"reply"
    with patch("pylabrobot.io.usb.usb.util.find_descriptor", return_value=endpoint):
      self.assertEqual(await self.io.read(endpoint=0x83), b"reply")
    self.device.read.assert_called_once_with(0x83, 4096, timeout=3000)

  async def test_drain_uses_default_transfer_size(self) -> None:
    """Draining uses the same buffer and continues until the endpoint times out."""
    self.device.read.side_effect = [b"stale reply", b"a" * 384, timed_out()]
    await self.io.drain()
    self.assertEqual([call.args[1] for call in self.device.read.call_args_list], [4032] * 3)

  async def test_drain_respects_explicit_transfer_size(self) -> None:
    """An explicit drain buffer size overrides the shared default."""
    self.device.read.side_effect = [b"stale reply", timed_out()]
    await self.io.drain(size=128)
    self.assertEqual([call.args[1] for call in self.device.read.call_args_list], [128, 128])

  async def test_timeout_is_no_data(self) -> None:
    """Only a read that timed out means nothing has arrived yet."""
    self.device.read.side_effect = timed_out()
    self.assertIsNone(self.io._read_packet())
    self.device.clear_halt.assert_not_called()

  async def test_stall_clears_the_halt_and_reads_on(self) -> None:
    """A stalled endpoint is cleared, so the next transfer can complete."""
    self.device.read.side_effect = [stalled(), b"reply"]
    self.assertEqual(await self.io.read(), b"reply")
    self.device.clear_halt.assert_called_once_with(self.io.read_endpoint)

  async def test_stall_that_keeps_coming_back_raises(self) -> None:
    """A stall that clearing does not end fails the read instead of retrying it at once."""
    self.device.read.side_effect = stalled()
    with self.assertRaises(USBError) as raised:
      await self.io.read()
    self.assertEqual(raised.exception.errno, errno.EPIPE)
    self.assertEqual(self.device.read.call_count, usb_module._MAX_CONSECUTIVE_STALLS)
    self.assertEqual(self.device.clear_halt.call_count, usb_module._MAX_CONSECUTIVE_STALLS - 1)

  async def test_stalls_between_transfers_do_not_add_up(self) -> None:
    """Only stalls with no transfer between them count toward failing the read."""
    self.device.read.side_effect = [stalled(), stalled(), b"one", stalled(), stalled(), b"two"]
    self.assertEqual(await self.io.read(), b"one")
    self.assertEqual(await self.io.read(), b"two")

  async def test_gone_device_raises_at_once(self) -> None:
    """A disconnected device fails the first read, not after the whole read timeout."""
    self.device.read.side_effect = gone()
    with self.assertRaises(USBError) as raised:
      await self.io.read()
    self.assertEqual(raised.exception.errno, errno.ENODEV)
    self.device.read.assert_called_once()
    self.device.clear_halt.assert_not_called()

  async def test_drain_raises_for_a_gone_device(self) -> None:
    """Draining a disconnected device fails rather than reporting an empty endpoint."""
    self.device.read.side_effect = gone()
    with self.assertRaises(USBError):
      await self.io.drain()


class USBWriteTests(unittest.IsolatedAsyncioTestCase):
  """A packet-aligned write ends with a zero-length packet unless the device rejects them."""

  async def asyncSetUp(self) -> None:
    """Attach a mock device and a write executor without device discovery."""
    patcher = patch.object(usb_module, "usb", fake_usb(), create=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.device = Mock()

  def make_io(self, **kwargs) -> USB:
    """A USB on the mock device with 64-byte endpoints, built with ``kwargs``."""
    io = USB(1, 2, "mock USB", **kwargs)
    io.dev = self.device
    io.read_endpoint = Mock(wMaxPacketSize=64, bEndpointAddress=0x81)
    io.write_endpoint = Mock(wMaxPacketSize=64, bEndpointAddress=0x01)
    io._write_executor = ThreadPoolExecutor(max_workers=1)
    self.addCleanup(io._shutdown_executors)
    return io

  async def test_packet_aligned_write_ends_with_a_zero_length_packet(self) -> None:
    """The default: a 64-byte write on a 64-byte endpoint is followed by an empty write."""
    await self.make_io().write(b"a" * 64)
    self.assertEqual([call.args[1] for call in self.device.write.call_args_list], [b"a" * 64, b""])

  async def test_short_write_has_no_zero_length_packet(self) -> None:
    """A write shorter than a packet ends the transfer by itself."""
    await self.make_io().write(b"a" * 27)
    self.assertEqual([call.args[1] for call in self.device.write.call_args_list], [b"a" * 27])

  async def test_zero_length_packets_off(self) -> None:
    """With zero_length_packets=False a packet-aligned write is sent alone."""
    await self.make_io(zero_length_packets=False).write(b"a" * 64)
    self.assertEqual([call.args[1] for call in self.device.write.call_args_list], [b"a" * 64])

  def test_serialization_keeps_the_setting(self) -> None:
    """Only a device that turns them off records it, so a validator is built the same way."""
    self.assertNotIn("zero_length_packets", self.make_io().serialize())
    serialized = self.make_io(zero_length_packets=False).serialize()
    self.assertIs(serialized["zero_length_packets"], False)
    self.assertFalse(USBValidator(cr=Mock(), **serialized).zero_length_packets)


class USBControlTransferTests(unittest.TestCase):
  """A control transfer reads data, or writes it."""

  def setUp(self) -> None:
    """Attach a mock device without device discovery."""
    patcher = patch.object(usb_module, "usb", fake_usb(), create=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.io = USB(1, 2, "mock USB")
    self.device = Mock()
    self.io.dev = self.device

  def test_read_returns_the_data(self) -> None:
    """pyusb returns the bytes a control read got."""
    self.device.ctrl_transfer.return_value = array("B", [1, 2])
    self.assertEqual(self.io.ctrl_transfer(0xC0, 1, 0, 0, 2), bytearray([1, 2]))

  def test_write_returns_no_data(self) -> None:
    """pyusb returns the number of bytes a control write sent; the transfer returns no data."""
    self.device.ctrl_transfer.return_value = 1
    self.assertEqual(self.io.ctrl_transfer(0x40, 1, 0, 0, b"\x01"), bytearray())
    self.device.ctrl_transfer.assert_called_once_with(
      bmRequestType=0x40, bRequest=1, wValue=0, wIndex=0, data_or_wLength=b"\x01", timeout=30000
    )

  def test_validator_replays_a_write(self) -> None:
    """A recorded control write replays with no data."""
    request = self.io._serialize_ctrl_transfer_request(0x40, 1, 0, 0, b"\x01")
    capture = Mock()
    capture.next_command.side_effect = [
      {"module": "usb", "device_id": self.io._unique_id, "action": action, "data": data}
      for action, data in (("ctrl_transfer_request", request), ("ctrl_transfer_response", ""))
    ]
    validator = USBValidator(capture, "mock USB", 1, 2)
    self.assertEqual(validator.ctrl_transfer(0x40, 1, 0, 0, b"\x01"), bytearray())


class USBDeviceSelectionTests(unittest.TestCase):
  """Pick a device by serial number, reading the descriptor rather than PyUSB's empty cache."""

  def _devices(self, *serials):
    devices = []
    for serial in serials:
      dev = Mock(iSerialNumber=3 if serial else 0, _serial_number=None, serial_number=serial)
      devices.append(dev)
    return devices

  def test_serial_number_is_read_through_the_descriptor(self) -> None:
    devices = self._devices("A", "B")
    with patch.object(usb_module, "libusb_package", create=True) as lib:
      lib.find.return_value = devices
      self.assertEqual(
        USB(1, 2, "mock USB", serial_number="B").get_available_devices(), [devices[1]]
      )

  def test_device_without_serial_number_is_refused(self) -> None:
    with patch.object(usb_module, "libusb_package", create=True) as lib:
      lib.find.return_value = self._devices(None)
      with self.assertRaisesRegex(RuntimeError, "does not have a serial number"):
        USB(1, 2, "mock USB", serial_number="B").get_available_devices()
