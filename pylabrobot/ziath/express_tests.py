import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Dict, List

from pylabrobot.ziath.express import (
  FRAME_BYTES,
  ROWS,
  SENSOR_HEIGHT,
  SENSOR_LAYOUTS,
  SENSOR_WIDTH,
  ExpressCalibration,
  SensorCalibration,
  ZiathExpress,
  ZiathExpressError,
  split_frame,
)

try:
  import cv2  # type: ignore
  import numpy as np  # type: ignore
  import zxingcpp  # type: ignore

  HAS_DECODE = True
except ImportError:  # pragma: no cover
  HAS_DECODE = False

PITCH = 175.0
EMPTY = {"F12", "G12", "H12", "C5"}


def code_for(position: str) -> str:
  row, column = ROWS.index(position[0]), int(position[1:])
  return f"21447{row:02d}{column:03d}"


def synthetic_calibration() -> ExpressCalibration:
  """Per-sensor lattices oriented like the real unit: each sensor's outer column and row are on
  the sides given by its SensorLayout."""
  sensors = {}
  for layout in SENSOR_LAYOUTS:
    # step in x per column: moving away from the outer column goes towards +x (outer at min x)
    dx = PITCH if layout.columns[0] == layout.outer_column else -PITCH
    # step in y per row: moving away from the outer row goes towards -y when the outer row is at max y
    away = 1 if layout.rows[0] == layout.outer_row else -1
    dy = (-PITCH if layout.outer_row_at_max_y else PITCH) * away
    c0, r0 = layout.columns[0], ROWS.index(layout.rows[0])
    c1, r1 = layout.columns[-1], ROWS.index(layout.rows[-1])
    # centre the lattice in the image
    cx = SENSOR_WIDTH / 2 - dx * (c0 + c1) / 2
    cy = SENSOR_HEIGHT / 2 - dy * (r0 + r1) / 2
    sensors[layout.name] = SensorCalibration(layout.name, [[dx, 0.0], [0.0, dy], [cx, cy]])
  return ExpressCalibration(sensors=sensors)


def render_images(calibration: ExpressCalibration) -> Dict[str, "np.ndarray"]:
  """Grey rack with dark tubes carrying light Data Matrix codes, one image per sensor."""
  images = {}
  for layout in SENSOR_LAYOUTS:
    img = np.full((SENSOR_HEIGHT, SENSOR_WIDTH), 170, np.uint8)
    cal = calibration.sensors[layout.name]
    for column in layout.columns:
      for row in layout.rows:
        position = f"{row}{column}"
        if position in EMPTY:
          continue
        x, y = cal.locate(column, ROWS.index(row))
        cv2.circle(img, (int(x), int(y)), 62, 20, -1)
        bc = zxingcpp.create_barcode(code_for(position), zxingcpp.BarcodeFormat.DataMatrix)
        sym = 255 - np.array(bc.to_image(scale=4, add_quiet_zones=False))  # light on dark
        h, w = sym.shape
        y0, x0 = int(y) - h // 2, int(x) - w // 2
        if 0 <= y0 and y0 + h <= SENSOR_HEIGHT and 0 <= x0 and x0 + w <= SENSOR_WIDTH:
          img[y0 : y0 + h, x0 : x0 + w] = np.maximum(sym, 20)
    images[layout.name] = img
  return images


def interleave(even: "np.ndarray", odd: "np.ndarray") -> bytes:
  frame = np.empty(FRAME_BYTES, np.uint8)
  frame[0::2] = even.ravel()
  frame[1::2] = odd.ravel()
  return frame.tobytes()


class FakeController:
  """One Express controller on a localhost port."""

  def __init__(self, imager_id: str, frame: bytes) -> None:
    self.imager_id = imager_id
    self.frame = frame
    self.received: List[bytes] = []
    self.port = 0

  async def start(self) -> None:
    self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
    self.port = self.server.sockets[0].getsockname()[1]

  async def close(self) -> None:
    self.server.close()
    await self.server.wait_closed()

  async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    command = await reader.read(1)
    if command == b"e":
      command += await reader.readexactly(3)
    self.received.append(command)
    if command == b"d":
      writer.write(self.imager_id.encode() + b"\n")
    elif command == b"c":
      writer.write(self.imager_id.encode() + b"\n[version2]\n[ 1, 0, 0\n 0, 1, 0\n 0, 0, 1 ]\n")
    elif command == b"g":
      writer.write(b"*" + self.frame)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


@unittest.skipUnless(HAS_DECODE, "needs numpy, opencv-python and zxing-cpp")
class TestZiathExpress(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self) -> None:
    self.truth = synthetic_calibration()
    images = render_images(self.truth)
    self.images = images
    self.controllers = [
      FakeController("AAAA0001:BBBB0001", interleave(images["1even"], images["1odd"])),
      FakeController("AAAA0002:BBBB0002", interleave(images["2even"], images["2odd"])),
    ]
    for c in self.controllers:
      await c.start()
    self.scanner = ZiathExpress(
      hosts=[f"127.0.0.1:{c.port}" for c in self.controllers], settle_time=0, timeout=5
    )

  async def asyncTearDown(self) -> None:
    for c in self.controllers:
      await c.close()

  async def test_setup_reads_imager_ids(self) -> None:
    await self.scanner.setup()
    self.assertEqual(self.scanner.imager_ids, ["AAAA0001:BBBB0001", "AAAA0002:BBBB0002"])

  async def test_factory_calibration_text(self) -> None:
    text = await self.scanner.get_factory_calibration(1)
    self.assertTrue(text.startswith("AAAA0002:BBBB0002\n[version2]"))

  async def test_capture_lights_and_splits_planes(self) -> None:
    images = await self.scanner.capture_images()
    for c in self.controllers:
      self.assertEqual(c.received, [b"e100", b"o", b"g", b"f"])
    for name, image in self.images.items():
      np.testing.assert_array_equal(images[name], image)

  async def test_calibrate_then_scan(self) -> None:
    await self.scanner.setup()
    calibration = await self.scanner.calibrate()
    for name, cal in calibration.sensors.items():
      np.testing.assert_allclose(cal.coefficients, self.truth.sensors[name].coefficients, atol=2)
    self.assertEqual(calibration.imager_ids, ["AAAA0001:BBBB0001", "AAAA0002:BBBB0002"])

    result = await self.scanner.scan()
    self.assertIsNone(result.rack_barcode)
    self.assertEqual(len(result.entries), 96)
    self.assertEqual(result.entries[0].position, "A1")
    for entry in result.entries:
      if entry.position in EMPTY:
        self.assertEqual(entry.status, "EMPTY", entry.position)
        self.assertIsNone(entry.barcode)
      else:
        self.assertEqual(entry.status, "OK", entry.position)
        self.assertEqual(entry.raw, code_for(entry.position))

  async def test_scan_needs_calibration(self) -> None:
    with self.assertRaises(ZiathExpressError):
      await self.scanner.scan(images=self.images)

  async def test_unreachable_controller(self) -> None:
    await self.controllers[0].close()
    with self.assertRaises(ZiathExpressError):
      await self.scanner.get_imager_id(0)


class TestExpressCalibration(unittest.TestCase):
  def calibration(self) -> ExpressCalibration:
    return ExpressCalibration(
      sensors={
        # row D (index 3) is near the bottom edge of the top sensor ...
        "2odd": SensorCalibration("2odd", [[170.0, 0.0], [0.0, 170.0], [0.0, 300.0]]),
        # ... and right at the top edge of the bottom sensor.
        "1even": SensorCalibration("1even", [[170.0, 0.0], [0.0, 170.0], [0.0, -500.0]]),
      },
      imager_ids=["x", "y"],
    )

  def test_round_trip(self) -> None:
    cal = self.calibration()
    with tempfile.TemporaryDirectory() as d:
      path = Path(d) / "cal.json"
      cal.save(path)
      loaded = ExpressCalibration.load(path)
    self.assertEqual(loaded.to_dict(), cal.to_dict())

  def test_row_d_uses_view_furthest_from_edge(self) -> None:
    cal = self.calibration()
    sensor, x, y = cal.locate("D1")
    self.assertEqual((sensor, x, y), ("2odd", 170.0, 810.0))
    self.assertEqual([v[0] for v in cal.candidates("D1")], ["2odd", "1even"])
    self.assertEqual(cal.locate("E1")[0], "1even")

  def test_invalid_position(self) -> None:
    for bad in ("I1", "A0", "A13", "1A"):
      with self.assertRaises(ValueError):
        self.calibration().locate(bad)

  def test_rejects_unknown_version(self) -> None:
    with self.assertRaises(ZiathExpressError):
      ExpressCalibration.from_dict({"version": 2, "sensors": {}})

  @unittest.skipUnless(HAS_DECODE, "needs numpy")
  def test_split_frame_rejects_short_frame(self) -> None:
    with self.assertRaises(ZiathExpressError):
      split_frame(b"\0" * 10)


@unittest.skipUnless(HAS_DECODE, "needs numpy and opencv-python")
class TestLibdmtxFallback(unittest.TestCase):
  """The libdmtx fallback only accepts unanimous reads (it can return wrong strings)."""

  def run_with(self, results: List[List[str]]):
    from pylabrobot.ziath.express import _read_code_libdmtx

    calls = iter(results)

    def decode(image, timeout, max_count):  # one call per preprocessing variant
      return [types.SimpleNamespace(data=t.encode()) for t in next(calls, [])]

    package = types.ModuleType("pylibdmtx")
    module = types.ModuleType("pylibdmtx.pylibdmtx")
    module.decode = decode  # type: ignore[attr-defined]
    package.pylibdmtx = module  # type: ignore[attr-defined]
    saved = {k: sys.modules.get(k) for k in ("pylibdmtx", "pylibdmtx.pylibdmtx")}
    sys.modules.update({"pylibdmtx": package, "pylibdmtx.pylibdmtx": module})
    try:
      return _read_code_libdmtx([np.zeros((40, 40), np.uint8)])
    finally:
      for k, v in saved.items():
        if v is None:
          sys.modules.pop(k, None)
        else:
          sys.modules[k] = v

  def test_unanimous_read_is_accepted(self) -> None:
    self.assertEqual(self.run_with([["123"], [], ["123"], [], []]), "123")

  def test_conflicting_reads_are_rejected(self) -> None:
    self.assertIsNone(self.run_with([["123"], ["123"], ["123"], ["f4473O"], []]))

  def test_single_read_is_rejected(self) -> None:
    self.assertIsNone(self.run_with([["123"], [], [], [], []]))


if __name__ == "__main__":
  unittest.main()
