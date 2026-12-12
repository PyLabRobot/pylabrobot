"""Frame decoding and buffer ownership without a connected camera."""

import asyncio
import threading
import unittest
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("numpy")

import numpy as np

from .aravis_camera import AravisCamera


class TestAravisFrames(unittest.IsolatedAsyncioTestCase):
  """Reject incomplete frames and return every received buffer to the stream."""

  def setUp(self) -> None:
    """Supply a two-by-two camera frame with a mocked Aravis stream."""
    self.driver = AravisCamera()
    self.driver._camera = MagicMock()
    self.driver._device = MagicMock()
    self.driver._stream = MagicMock()
    self.driver._acquiring = True
    self.buffer = MagicMock()
    self.buffer.get_status.return_value = 0
    self.buffer.get_image_pixel_format.return_value = 0x01080001
    self.buffer.get_image_width.return_value = 2
    self.buffer.get_image_height.return_value = 2
    self.buffer.get_image_padding.return_value = (0, 0)
    self.buffer.get_image_data.return_value = bytes([1, 2, 3, 4])
    self.driver._stream.timeout_pop_buffer.return_value = self.buffer
    aravis = MagicMock()
    aravis.BufferStatus.SUCCESS = 0
    self.patch = patch("pylabrobot.agilent.biotek.cytation.microscope.aravis_camera.Aravis", aravis)
    self.patch.start()
    self.addCleanup(self.patch.stop)

  async def test_mono16_retains_pixel_depth_and_skips_row_padding(self) -> None:
    """High-bit-depth frames must not be reshaped as eight-bit pixels."""
    self.buffer.get_image_pixel_format.return_value = 0x01100007
    self.buffer.get_image_padding.return_value = (2, 0)
    self.buffer.get_image_data.return_value = np.array(
      [1000, 4095, 0, 32768, 65535, 0], dtype="<u2"
    ).tobytes()
    frame = await self.driver.trigger()
    np.testing.assert_array_equal(frame, [[1000, 4095], [32768, 65535]])
    self.assertEqual(frame.dtype, np.uint16)
    self.driver.stream.push_buffer.assert_called_once_with(self.buffer)

  async def test_incomplete_frame_is_rejected_and_recycled(self) -> None:
    """An Aravis transport error must not become a plausible scientific image."""
    self.buffer.get_status.return_value = 3
    with self.assertRaisesRegex(RuntimeError, "incomplete frame"):
      await self.driver.trigger()
    self.driver.stream.push_buffer.assert_called_once_with(self.buffer)

  async def test_short_payload_is_rejected_and_recycled(self) -> None:
    """A decoding failure must not exhaust the stream's finite buffer pool."""
    self.buffer.get_image_data.return_value = b"\x01"
    with self.assertRaisesRegex(RuntimeError, "shorter"):
      await self.driver.trigger()
    self.driver.stream.push_buffer.assert_called_once_with(self.buffer)

  async def test_missing_frame_raises_timeout(self) -> None:
    """No buffer is available to return when the camera misses a trigger."""
    self.driver.stream.timeout_pop_buffer.return_value = None
    with self.assertRaises(TimeoutError):
      await self.driver.trigger()
    self.driver.stream.push_buffer.assert_not_called()

  async def test_pixel_format_cannot_change_during_acquisition(self) -> None:
    """Changing payload size while streaming would invalidate allocated buffers."""
    with self.assertRaisesRegex(RuntimeError, "Stop acquisition"):
      await self.driver.set_pixel_format(0x01100007)
    self.driver.camera.set_pixel_format.assert_not_called()

  async def test_grasshopper_big_endian_mono16_is_native_uint16(self) -> None:
    """Grasshopper frames must preserve intensities, not exchange their high and low bytes."""
    self.driver._pixel_byte_order = ">"
    self.buffer.get_image_pixel_format.return_value = 0x01100007
    self.buffer.get_image_data.return_value = np.array(
      [16, 1776, 3792, 65520], dtype=">u2"
    ).tobytes()
    frame = await self.driver.trigger()
    np.testing.assert_array_equal(frame, [[16, 1776], [3792, 65520]])
    self.assertEqual(frame.dtype, np.uint16)

  async def test_unpacked_formats_have_their_own_pixel_maximum(self) -> None:
    """The storage width can be larger than the useful pixel depth."""
    for fmt, maximum in (
      (0x01080001, 255),
      (0x01100003, 1023),
      (0x01100005, 4095),
      (0x01100007, 65535),
    ):
      with self.subTest(fmt=fmt):
        self.driver.camera.get_pixel_format.return_value = fmt
        self.assertEqual(self.driver.get_pixel_max(), maximum)
    self.buffer.get_image_pixel_format.return_value = 0
    with self.assertRaises(NotImplementedError):
      await self.driver.trigger()
    self.driver.stream.push_buffer.assert_called_once_with(self.buffer)

  async def test_cancellation_returns_a_late_buffer_before_another_trigger(self) -> None:
    """An interrupted capture must not leak its buffer to the next caller."""
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def receive(timeout: int) -> MagicMock:
      """Block the worker until its caller has been cancelled."""
      loop.call_soon_threadsafe(started.set)
      if not release.wait(2):
        raise TimeoutError("worker was never released")
      return self.buffer

    self.driver.stream.timeout_pop_buffer.side_effect = receive
    task = asyncio.create_task(self.driver.trigger())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    release.set()
    with self.assertRaises(asyncio.CancelledError):
      await task
    self.driver.stream.push_buffer.assert_called_once_with(self.buffer)
    self.driver.stream.timeout_pop_buffer.side_effect = None
    np.testing.assert_array_equal(await self.driver.trigger(), [[1, 2], [3, 4]])
