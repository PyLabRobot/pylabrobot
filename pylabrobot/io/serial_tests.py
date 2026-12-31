import json
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from pylabrobot.io.capture import CaptureReader, start_capture, stop_capture
from pylabrobot.io.errors import ValidationError
from pylabrobot.io.serial import Serial, SerialValidator, find_serial_ports


class TestSerialWrites(unittest.IsolatedAsyncioTestCase):
  """A short host write is not reported as a complete device command."""

  async def test_short_write_raises_before_recording_success(self) -> None:
    """The failure reaches the caller, which can close the incomplete exchange."""
    connection = Serial("test device", port="test-port")
    connection._ser = MagicMock()
    connection._ser.write.return_value = 2
    with ThreadPoolExecutor(max_workers=1) as executor:
      connection._executor = executor
      with patch("pylabrobot.io.serial.capturer.record") as record:
        with self.assertRaisesRegex(OSError, "sent 2 of 4 bytes"):
          await connection.write(b"test")
        record.assert_not_called()
    connection._executor = None


class TestSerialCapture(unittest.IsolatedAsyncioTestCase):
  """A capture holds each frame's bytes, so validation replays them unchanged."""

  async def test_binary_data_is_captured_and_replayed_as_the_bytes_it_was(self) -> None:
    """Bytes of a binary frame: above 0x7F, and backslashes that read as escape sequences, as valid
    ones (``\\n``, ``\\x41``) and as broken ones (``\\N``, ``\\x4G``, a last backslash)."""
    sent = b"\x80\x03\\n\\x41\xff"
    received = b"\x80\x06\x00\\N\\x4G\\"
    connection = Serial("test device", port="test-port")
    connection._ser = MagicMock()
    connection._ser.write.return_value = len(sent)
    connection._ser.read.return_value = received
    with tempfile.TemporaryDirectory() as directory:
      path = Path(directory) / "serial.json"
      start_capture(path)
      try:
        with ThreadPoolExecutor(max_workers=1) as executor:
          connection._executor = executor
          await connection.write(sent)
          self.assertEqual(await connection.read(len(received)), received)
      finally:
        connection._executor = None
        stop_capture()
      recorded = [command["data"] for command in json.loads(path.read_text())["commands"]]
      self.assertEqual([data.encode("latin-1") for data in recorded], [sent, received])
      reader = CaptureReader(str(path))
      validator = SerialValidator(reader, "test device", port="test-port")
      await validator.write(sent)
      self.assertEqual(await validator.read(len(received)), received)
      reader.done()

  async def test_validation_refuses_a_write_with_other_bytes(self) -> None:
    """A write whose bytes differ from the captured frame fails validation."""
    with tempfile.TemporaryDirectory() as directory:
      path = Path(directory) / "serial.json"
      command = {"module": "serial", "device_id": "test-port", "action": "write", "data": "A\r"}
      path.write_text(json.dumps({"version": "0", "commands": [command]}))
      reader = CaptureReader(str(path))
      validator = SerialValidator(reader, "test device", port="test-port")
      with patch("builtins.print"), self.assertRaises(ValidationError):
        await validator.write(b"A\\r")
      reader.reset()
      await validator.write(b"A\r")
      reader.done()


class TestSerialDiscovery(unittest.TestCase):
  def test_find_serial_ports_matches_multiple_vid_pid_pairs(self) -> None:
    ports = [
      types.SimpleNamespace(device="/dev/tty-one", vid=0x1234, pid=0x0001),
      types.SimpleNamespace(device="/dev/tty-two", vid=0x1234, pid=0x0002),
      types.SimpleNamespace(device="/dev/tty-other", vid=0x9999, pid=0x0001),
    ]
    serial_module = types.SimpleNamespace(
      tools=types.SimpleNamespace(
        list_ports=types.SimpleNamespace(comports=lambda: ports),
      )
    )

    with (
      patch("pylabrobot.io.serial.HAS_SERIAL", True),
      patch("pylabrobot.io.serial.serial", serial_module, create=True),
    ):
      discovered = find_serial_ports({(0x1234, 0x0001), (0x1234, 0x0002)})

    self.assertEqual(discovered, ["/dev/tty-one", "/dev/tty-two"])

  def test_find_serial_ports_reports_missing_pyserial(self) -> None:
    with patch("pylabrobot.io.serial.HAS_SERIAL", False):
      with self.assertRaisesRegex(RuntimeError, "pyserial is not installed"):
        find_serial_ports({(0x1234, 0x0001)})


class TestSerialReplay(unittest.IsolatedAsyncioTestCase):
  """What a driver does with a port, it can do with the capture of one."""

  def _validator(self, directory: str, commands: list) -> tuple:
    path = Path(directory) / "serial.json"
    path.write_text(json.dumps({"version": "0", "commands": commands}))
    reader = CaptureReader(str(path))
    return reader, SerialValidator(reader, "test device", port="test-port", timeout=1)

  async def test_a_read_that_came_back_short_replays(self) -> None:
    """A driver asks for up to 128 bytes and the port returned the 4 that arrived."""
    command = {"module": "serial", "device_id": "test-port", "action": "read", "data": "OK\r\n"}
    with tempfile.TemporaryDirectory() as directory:
      reader, validator = self._validator(directory, [command])
      self.assertEqual(await validator.read(128), b"OK\r\n")
      reader.done()

  async def test_a_read_longer_than_asked_for_is_refused(self) -> None:
    command = {"module": "serial", "device_id": "test-port", "action": "read", "data": "OK\r\n"}
    with tempfile.TemporaryDirectory() as directory:
      reader, validator = self._validator(directory, [command])
      with self.assertRaises(ValidationError):
        await validator.read(2)
      with self.assertRaises(ValidationError):
        reader.done()

  async def test_a_temporary_read_timeout_is_kept_and_restored(self) -> None:
    with tempfile.TemporaryDirectory() as directory:
      reader, validator = self._validator(directory, [])
      with validator.temporary_timeout(0.25):
        self.assertEqual(validator.get_read_timeout(), 0.25)
      self.assertEqual(validator.get_read_timeout(), 1.0)
      reader.done()
