import unittest
from collections import deque
from typing import Deque, List, Optional, Tuple
from unittest.mock import patch

from pylabrobot.legacy.only_fans.hamilton_hepa_fan_backend import HamiltonHepaFanBackend


def with_checksum(frame: bytes) -> bytes:
  """Append the byte that makes the XOR of the frame 0xFF."""
  checksum = 0xFF
  for byte in frame:
    checksum ^= byte
  return frame + bytes([checksum])


def ack(command: bytes) -> bytes:
  """The fan's acknowledgment of a write command."""
  return with_checksum(b"\x11" + command[1:3])


class ScriptedFTDI:
  """Checks each written frame against a script and returns the scripted reply in chunks."""

  def __init__(self, exchanges: List[Tuple[bytes, bytes]], stale: bytes = b""):
    self.exchanges: Deque[Tuple[bytes, bytes]] = deque(exchanges)
    self.pending = stale
    self.short_write: Optional[int] = None

  async def write(self, data: bytes) -> int:
    """Check the frame against the script and queue its reply."""
    expected, reply = self.exchanges.popleft()
    if data != expected:
      raise AssertionError(f"expected {expected.hex()}, got {data.hex()}")
    self.pending += reply
    return len(data) if self.short_write is None else self.short_write

  async def read(self, num_bytes: int = 1) -> bytes:
    """Return at most two of the waiting bytes, as a slow serial link does."""
    data, self.pending = self.pending[: min(num_bytes, 2)], self.pending[min(num_bytes, 2) :]
    return data


class HamiltonHepaFanBackendTests(unittest.IsolatedAsyncioTestCase):
  def backend(self, io: ScriptedFTDI) -> HamiltonHepaFanBackend:
    """A backend whose FTDI connection is `io`; every scripted exchange must be used."""
    with patch("pylabrobot.legacy.only_fans.hamilton_hepa_fan_backend.FTDI"):
      backend = HamiltonHepaFanBackend()
    backend.io = io  # type: ignore[assignment]
    self.addCleanup(lambda: self.assertEqual(list(io.exchanges), []))
    return backend

  async def test_turn_on_waits_for_acknowledgments(self):
    on = bytes.fromhex("354101ff75")
    speed = bytes.fromhex("55c10111fe85")
    backend = self.backend(ScriptedFTDI([(on, ack(on)), (speed, ack(speed))]))
    await backend.turn_on(100)

  async def test_missing_acknowledgment_raises(self):
    off = bytes.fromhex("55c10111007b")
    backend = self.backend(ScriptedFTDI([(off, b"")]))
    with self.assertRaises(TimeoutError):
      await backend.send(off, timeout=0.05)

  async def test_invalid_acknowledgment_raises(self):
    off = bytes.fromhex("55c10111007b")
    for reply in (b"\x11\xc1\x01\x00", with_checksum(b"\x11\xc1\x02")):
      with self.subTest(reply=reply.hex()):
        backend = self.backend(ScriptedFTDI([(off, reply)]))
        with self.assertRaisesRegex(OSError, "Invalid HEPA fan reply"):
          await backend.turn_off()

  async def test_incomplete_write_raises(self):
    off = bytes.fromhex("55c10111007b")
    io = ScriptedFTDI([(off, ack(off))])
    io.short_write = 3
    backend = self.backend(io)
    with self.assertRaisesRegex(OSError, "sent 3 of 6 bytes"):
      await backend.turn_off()

  async def test_get_fan_speed(self):
    query = bytes.fromhex("152101ca")
    backend = self.backend(ScriptedFTDI([(query, with_checksum(bytes.fromhex("312101fa")))]))
    self.assertEqual(await backend.get_fan_speed(), 3400)

  async def test_get_motor_status(self):
    query = bytes.fromhex("35010100ca")
    backend = self.backend(ScriptedFTDI([(query, with_checksum(bytes.fromhex("5101010400")))]))
    self.assertEqual(await backend.get_motor_status(), 0x04)

  async def test_stale_bytes_are_not_taken_for_the_reply(self):
    query = bytes.fromhex("152101ca")
    io = ScriptedFTDI([(query, with_checksum(bytes.fromhex("31210164")))], stale=b"\x11\xc1")
    backend = self.backend(io)
    self.assertEqual(await backend.get_fan_speed(), 100 * 3400 // 250)


if __name__ == "__main__":
  unittest.main()
