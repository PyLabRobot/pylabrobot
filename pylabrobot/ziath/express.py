"""Ziath Express rack scanner, driven directly (no vendor software or licence needed).

The Express is two Raspberry Pi controllers on an isolated subnet, each with two image sensors
looking up at one quadrant of the rack. The PC reaches them through a USB-Ethernet adapter with
a static address on the same subnet (for example ``10.241.100.10/27``).

Wire protocol (checked against a live unit): raw TCP to
port 80 (not HTTP). Each command opens a fresh connection, sends one ASCII command, then reads:

* ``d`` -> one line: the controller's imager id.
* ``c`` -> the factory calibration text (imager id, ``[version2]``, four 3x3 matrices).
* ``o`` / ``f`` -> rack lights on / off. No reply.
* ``e<n>`` padded to 4 bytes (``b"e100"``, ``b"e70 "``) -> set exposure. No reply.
* ``g`` -> one status byte, then ``1280 * 960 * 2`` bytes holding two interleaved 8-bit
  greyscale images: even bytes are one sensor, odd bytes the other.

This driver decodes the Data Matrix tube codes itself. It needs a *well calibration* that says
where each rack position is in each sensor image. Make one with :meth:`ZiathExpress.calibrate`
using a rack that has a tube in every outer position (a full rack is simplest), save it, and load
it again later. Calibration is per scanner unit; it does not change between scans.

Decoding needs ``numpy``, ``opencv-python``, ``pillow`` and ``zxing-cpp``
(``pip install pylabrobot[ziath-express]``). If ``pylibdmtx`` is also installed, tubes zxing cannot
read are retried with libdmtx.

Before each capture the driver sets the camera exposure (``e<n>``; 100 suits the standard 96-vial
rack). Without it the camera keeps whatever exposure it last had, and on the test unit images were
then too bright to read some tubes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from pylabrobot.io.socket import Socket
from pylabrobot.resources.barcode import Barcode
from pylabrobot.ziath.datapaq import RackScanResult, ScanStatus, TubeScanEntry

logger = logging.getLogger(__name__)

DEFAULT_HOSTS: Tuple[str, str] = ("10.241.100.1", "10.241.100.2")
DEFAULT_PORT = 80
SENSOR_WIDTH = 1280
SENSOR_HEIGHT = 960
FRAME_BYTES = SENSOR_WIDTH * SENSOR_HEIGHT * 2

ROWS = "ABCDEFGH"
COLUMNS = 12

# Mean gradient magnitude in the centre of a position. Measured on a live unit: empty positions
# 2-4, tubes 12 and up (including tubes with smudged or damaged codes).
DEFAULT_EMPTY_THRESHOLD = 8.0


class ZiathExpressError(RuntimeError):
  """A communication, calibration or decoding failure of the Ziath Express driver."""


@dataclass(frozen=True)
class SensorLayout:
  """Which part of the rack one sensor sees, and how it is oriented.

  Attributes:
    name: Sensor name: controller number (1 or 2) plus ``even``/``odd`` byte plane.
    controller: Index into the driver's ``hosts``.
    plane: ``"even"`` or ``"odd"`` bytes of that controller's frame.
    columns: Rack columns this sensor reads.
    rows: Rack rows this sensor reads.
    outer_column: The column at the rack's outer edge in this sensor.
    outer_column_at_max_x: Whether that outer column is at the high-x side of the image.
    outer_row: The row at the rack's outer edge in this sensor.
    outer_row_at_max_y: Whether that outer row is at the high-y side of the image.
  """

  name: str
  controller: int
  plane: str
  columns: Tuple[int, ...]
  rows: str
  outer_column: int
  outer_column_at_max_x: bool
  outer_row: str
  outer_row_at_max_y: bool


# Measured on an Express (two controllers). Row D is seen by the top and the bottom sensors.
SENSOR_LAYOUTS: Tuple[SensorLayout, ...] = (
  SensorLayout("2even", 1, "even", tuple(range(7, 13)), "ABCD", 12, False, "A", False),
  SensorLayout("2odd", 1, "odd", tuple(range(1, 7)), "ABCD", 1, False, "A", True),
  SensorLayout("1even", 0, "even", tuple(range(1, 7)), "DEFGH", 1, False, "H", False),
  SensorLayout("1odd", 0, "odd", tuple(range(7, 13)), "DEFGH", 12, False, "H", True),
)
_LAYOUTS = {layout.name: layout for layout in SENSOR_LAYOUTS}


@dataclass
class SensorCalibration:
  """Affine map from rack position to pixel for one sensor.

  ``(x, y) = (column, row_index, 1) @ coefficients`` with ``row_index`` 0 for row A.
  """

  sensor: str
  coefficients: List[List[float]]

  def locate(self, column: int, row_index: int) -> Tuple[float, float]:
    (ax, ay), (bx, by), (cx, cy) = self.coefficients
    return (column * ax + row_index * bx + cx, column * ay + row_index * by + cy)

  @property
  def pitch(self) -> float:
    """Distance between neighbouring positions, in pixels."""
    (ax, ay), (bx, by), _ = self.coefficients
    return float(((ax**2 + ay**2) ** 0.5 + (bx**2 + by**2) ** 0.5) / 2)


@dataclass
class ExpressCalibration:
  """Where every rack position is in the sensor images of one Express unit."""

  sensors: Dict[str, SensorCalibration]
  imager_ids: Optional[List[str]] = None

  def candidates(self, position: str) -> List[Tuple[str, float, float]]:
    """All ``(sensor, x, y)`` views of a position such as ``"A1"``, best first.

    Row D is seen by two sensors; the view where the position lies furthest from the image edge
    comes first.
    """
    row_index, column = _parse_position(position)
    views = []
    for name, cal in self.sensors.items():
      layout = _LAYOUTS[name]
      if column not in layout.columns or ROWS[row_index] not in layout.rows:
        continue
      x, y = cal.locate(column, row_index)
      margin = min(x, y, SENSOR_WIDTH - 1 - x, SENSOR_HEIGHT - 1 - y)
      views.append((margin, name, x, y))
    if not views:
      raise ZiathExpressError(f"No calibrated sensor sees position {position}")
    views.sort(key=lambda v: -v[0])
    return [(name, x, y) for _, name, x, y in views]

  def locate(self, position: str) -> Tuple[str, float, float]:
    """The best ``(sensor, x, y)`` view of a position; see :meth:`candidates`."""
    return self.candidates(position)[0]

  def to_dict(self) -> Dict[str, Any]:
    return {
      "version": 1,
      "imager_ids": self.imager_ids,
      "sensors": {name: cal.coefficients for name, cal in self.sensors.items()},
    }

  @classmethod
  def from_dict(cls, data: Dict[str, Any]) -> "ExpressCalibration":
    if data.get("version") != 1:
      raise ZiathExpressError(f"Unsupported calibration version {data.get('version')!r}")
    sensors = {
      name: SensorCalibration(name, [list(map(float, r)) for r in coef])
      for name, coef in data["sensors"].items()
    }
    unknown = set(sensors) - set(_LAYOUTS)
    if unknown:
      raise ZiathExpressError(f"Unknown sensors in calibration: {sorted(unknown)}")
    return cls(sensors=sensors, imager_ids=data.get("imager_ids"))

  def save(self, path: Union[str, Path]) -> None:
    Path(path).write_text(json.dumps(self.to_dict(), indent=2))

  @classmethod
  def load(cls, path: Union[str, Path]) -> "ExpressCalibration":
    return cls.from_dict(json.loads(Path(path).read_text()))


def _parse_position(position: str) -> Tuple[int, int]:
  row, column = position[:1].upper(), position[1:]
  if row not in ROWS or not column.isdigit() or not 1 <= int(column) <= COLUMNS:
    raise ValueError(f"Invalid rack position {position!r}")
  return ROWS.index(row), int(column)


def split_frame(frame: bytes) -> Dict[str, Any]:
  """Split one controller frame into its two sensor images (``{"even": ..., "odd": ...}``)."""
  np = _import_decode_dependencies()[1]
  if len(frame) != FRAME_BYTES:
    raise ZiathExpressError(f"Expected {FRAME_BYTES} image bytes, got {len(frame)}")
  data = np.frombuffer(frame, np.uint8)
  shape = (SENSOR_HEIGHT, SENSOR_WIDTH)
  return {
    "even": np.ascontiguousarray(data[0::2].reshape(shape)),
    "odd": np.ascontiguousarray(data[1::2].reshape(shape)),
  }


# -- decoding --------------------------------------------------------------------------------------


def _import_decode_dependencies() -> Tuple[Any, Any, Any, Any]:
  try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
    import zxingcpp  # type: ignore
    from PIL import Image  # type: ignore
  except ImportError as exc:
    raise ZiathExpressError(
      "Ziath Express decoding needs numpy, opencv-python, pillow and zxing-cpp "
      "(pip install pylabrobot[ziath-express])."
    ) from exc
  return cv2, np, zxingcpp, Image


def _read_codes(image: Any, downscale: bool = False) -> List[Tuple[float, float, str]]:
  """Decode Data Matrix codes in an image; return ``(x, y, text)`` centres."""
  _, np, zxingcpp, Image = _import_decode_dependencies()
  results = zxingcpp.read_barcodes(
    Image.fromarray(np.ascontiguousarray(image)),
    formats=zxingcpp.BarcodeFormat.DataMatrix,
    try_rotate=True,
    try_invert=True,  # tube codes are light dots on a dark background
    try_downscale=downscale,
  )
  out = []
  for r in results:
    p = r.position
    corners = (p.top_left, p.top_right, p.bottom_right, p.bottom_left)
    out.append((sum(c.x for c in corners) / 4, sum(c.y for c in corners) / 4, r.text))
  return out


def _crop(image: Any, x: float, y: float, half: int) -> Any:
  """Square crop centred on ``(x, y)``, zero-padded where it leaves the image."""
  np = _import_decode_dependencies()[1]
  out = np.zeros((2 * half, 2 * half), np.uint8)
  x0, y0 = int(round(x)) - half, int(round(y)) - half
  sx0, sy0 = max(0, x0), max(0, y0)
  sx1, sy1 = min(image.shape[1], x0 + 2 * half), min(image.shape[0], y0 + 2 * half)
  if sx1 > sx0 and sy1 > sy0:
    out[sy0 - y0 : sy1 - y0, sx0 - x0 : sx1 - x0] = image[sy0:sy1, sx0:sx1]
  return out


def _crop_variants(crop: Any):
  """Yield ``(name, image)`` preprocessing variants, cheapest and most successful first."""
  cv2, np, _, _ = _import_decode_dependencies()
  yield "plain", crop
  clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
  for scale in (2, 3):
    up = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    for angle in (0, 15, 30, 45, 60, 75):
      if angle:
        m = cv2.getRotationMatrix2D((up.shape[1] / 2, up.shape[0] / 2), angle, 1.0)
        img = cv2.warpAffine(up, m, up.shape[::-1], borderMode=cv2.BORDER_REPLICATE)
      else:
        img = up
      tag = f"x{scale}r{angle}"
      yield tag, img
      yield tag + "-clahe", clahe.apply(img)
      yield tag + "-blur", cv2.GaussianBlur(img, (0, 0), scale * 0.7)
      norm = cv2.normalize(
        cv2.GaussianBlur(img, (0, 0), scale * 0.6), None, 0, 255, cv2.NORM_MINMAX
      )
      _, otsu = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
      yield tag + "-otsu", otsu


def _texture(image: Any, x: float, y: float, half: int) -> Optional[float]:
  """Mean gradient magnitude around ``(x, y)``; ``None`` if the window leaves the image."""
  np = _import_decode_dependencies()[1]
  xi, yi = int(round(x)), int(round(y))
  if xi - half < 0 or yi - half < 0 or xi + half > image.shape[1] or yi + half > image.shape[0]:
    return None
  window = image[yi - half : yi + half, xi - half : xi + half].astype(np.float32)
  gy, gx = np.gradient(window)
  return float(np.hypot(gx, gy).mean())


def libdmtx_available() -> bool:
  """Whether the optional libdmtx fallback decoder (``pylibdmtx``) can be loaded."""
  try:
    from pylibdmtx import pylibdmtx  # type: ignore  # noqa: F401
  except (ImportError, OSError):  # OSError: the libdmtx DLL or its C runtime is missing
    return False
  return True


def _read_code_libdmtx(crops: Sequence[Any], timeout_ms: int = 150) -> Optional[str]:
  """Fallback decode with libdmtx; ``None`` unless the read is unanimous.

  libdmtx sometimes returns a wrong string for a code another decoder reads correctly. So a result
  is only accepted when at least two preprocessing variants return it and no variant returns
  anything else.
  """
  cv2, np, _, Image = _import_decode_dependencies()
  from pylibdmtx import pylibdmtx  # type: ignore

  texts = []
  for crop in crops:
    up = cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    for variant in (crop, up, 255 - crop, 255 - up, 255 - cv2.GaussianBlur(up, (0, 0), 1.4)):
      for d in pylibdmtx.decode(
        Image.fromarray(np.ascontiguousarray(variant)), timeout=timeout_ms, max_count=1
      ):
        texts.append(d.data.decode("latin-1"))
  if len(texts) >= 2 and len(set(texts)) == 1:
    return str(texts[0])
  return None


@dataclass
class PositionRead:
  """Decode outcome for one position (also records how it was read, for diagnostics)."""

  position: str
  status: ScanStatus
  code: Optional[str]
  sensor: str
  method: Optional[str]
  texture: Optional[float]


def decode_rack(
  images: Dict[str, Any],
  calibration: ExpressCalibration,
  empty_threshold: float = DEFAULT_EMPTY_THRESHOLD,
  positions: Optional[Sequence[str]] = None,
  use_libdmtx: Optional[bool] = None,
) -> List[PositionRead]:
  """Decode rack positions from the four sensor images.

  Args:
    images: Sensor name (``"1even"``, ``"1odd"``, ``"2even"``, ``"2odd"``) to 1280x960 image.
    calibration: Well calibration of this unit.
    empty_threshold: Positions whose centre texture is below this are ``EMPTY`` and are not
      decoded. Others are ``OK`` when a code is read, otherwise ``NOREAD``.
    positions: Only decode these positions (default: all 96, row-major A1 ... H12).
    use_libdmtx: Retry positions zxing cannot read with libdmtx (needs ``pylibdmtx``). Adds up to
      about 0.8 s per unread tube. Default: use it if it is installed.

  Returns:
    One result per position, in the order of ``positions``.
  """
  if positions is None:
    positions = [f"{row}{column}" for row in ROWS for column in range(1, COLUMNS + 1)]
  if use_libdmtx is None:
    use_libdmtx = libdmtx_available()
  elif use_libdmtx and not libdmtx_available():
    raise ZiathExpressError(
      "use_libdmtx needs pylibdmtx and the libdmtx library (pip install pylibdmtx)."
    )
  reads = []
  for position in positions:
    views = calibration.candidates(position)
    sensor, x, y = views[0]
    texture = _texture(images[sensor], x, y, int(round(0.26 * calibration.sensors[sensor].pitch)))
    if texture is not None and texture < empty_threshold:
      # A blank position: no tube, so no code to look for.
      reads.append(PositionRead(position, "EMPTY", None, sensor, None, texture))
      continue
    code = method = None
    for view_sensor, vx, vy in views:  # fall back to the second view of row D
      crop = _crop(
        images[view_sensor], vx, vy, int(round(0.57 * calibration.sensors[view_sensor].pitch))
      )
      for name, variant in _crop_variants(crop):
        found = _read_codes(variant)
        if found:
          code, method, sensor = found[0][2], name, view_sensor
          break
      if code is not None:
        break
    if code is None and use_libdmtx:
      for view_sensor, vx, vy in views:
        half = int(round(0.57 * calibration.sensors[view_sensor].pitch))
        code = _read_code_libdmtx([_crop(images[view_sensor], vx, vy, half)])
        if code is not None:
          sensor, method = view_sensor, "libdmtx"
          break
    status: ScanStatus = "OK" if code is not None else "NOREAD"
    reads.append(PositionRead(position, status, code, sensor, method, texture))
  return reads


def _cluster_indices(values: Any, pitch: float) -> Any:
  """Integer lattice index of each 1-D coordinate, relative to the lowest cluster."""
  np = _import_decode_dependencies()[1]
  order = np.argsort(values)
  ordered = values[order]
  group = np.concatenate([[0], np.cumsum(np.diff(ordered) > 0.5 * pitch)])
  centres = np.array([ordered[group == g].mean() for g in range(int(group.max()) + 1)])
  index = np.round((centres - centres[0]) / pitch).astype(int)
  out = np.empty(len(values), int)
  out[order] = index[group]
  return out


def fit_calibration(
  images: Dict[str, Any],
  empty_threshold: float = DEFAULT_EMPTY_THRESHOLD,
  imager_ids: Optional[List[str]] = None,
) -> ExpressCalibration:
  """Fit the well calibration from images of a rack.

  Each sensor's codes are decoded and fitted to a regular lattice. The lattice is anchored at the
  rack's outer edge: the outermost lattice column and row that contain a tube. So the rack needs a
  tube in every outer position seen by each sensor (columns 1 and 12, rows A and H); a full rack
  is simplest.

  Raises:
    ZiathExpressError: If a sensor has too few codes to fit a lattice.
  """
  np = _import_decode_dependencies()[1]
  sensors = {}
  for layout in SENSOR_LAYOUTS:
    image = images[layout.name]
    detections = _read_codes(image, downscale=True)
    if len(detections) < 4:
      raise ZiathExpressError(
        f"Sensor {layout.name}: only {len(detections)} codes decoded; calibrate with a full rack."
      )
    points = np.array([(x, y) for x, y, _ in detections])
    dist = np.sqrt(((points[:, None] - points[None]) ** 2).sum(-1))
    np.fill_diagonal(dist, np.inf)
    pitch = float(np.median(dist.min(1)))
    i = _cluster_indices(points[:, 0], pitch)
    j = _cluster_indices(points[:, 1], pitch)
    lattice, *_ = np.linalg.lstsq(np.c_[i, j, np.ones(len(i))], points, rcond=None)
    if len(set(i.tolist())) < 2 or len(set(j.tolist())) < 2:
      raise ZiathExpressError(f"Sensor {layout.name}: codes do not span a 2D lattice.")

    occupied = []
    span = max(len(layout.columns), len(layout.rows)) + 2
    for li in range(-span, span + 1):
      for lj in range(-span, span + 1):
        x, y = np.array([li, lj, 1.0]) @ lattice
        texture = _texture(image, x, y, int(round(0.26 * pitch)))
        if texture is not None and texture >= empty_threshold:
          occupied.append((li, lj))
    if not occupied:
      raise ZiathExpressError(f"Sensor {layout.name}: no tubes found.")
    i_outer = (
      max(o[0] for o in occupied) if layout.outer_column_at_max_x else min(o[0] for o in occupied)
    )
    j_outer = (
      max(o[1] for o in occupied) if layout.outer_row_at_max_y else min(o[1] for o in occupied)
    )
    i_step = -1 if layout.outer_column_at_max_x else 1  # lattice step moving inwards
    j_step = -1 if layout.outer_row_at_max_y else 1

    rack_coords, pixels = [], []
    for column in layout.columns:
      for row in layout.rows:
        di = abs(column - layout.outer_column)
        dj = abs(ROWS.index(row) - ROWS.index(layout.outer_row))
        li, lj = i_outer + i_step * di, j_outer + j_step * dj
        rack_coords.append([column, ROWS.index(row), 1.0])
        pixels.append(np.array([li, lj, 1.0]) @ lattice)
    coef, *_ = np.linalg.lstsq(np.array(rack_coords), np.array(pixels), rcond=None)
    sensors[layout.name] = SensorCalibration(layout.name, coef.tolist())
    logger.info("Calibrated sensor %s: %d codes, pitch %.1f px", layout.name, len(points), pitch)
  return ExpressCalibration(sensors=sensors, imager_ids=imager_ids)


# -- driver ----------------------------------------------------------------------------------------


class ZiathExpress:
  """Ziath Express rack scanner, read directly over its camera socket protocol.

  Args:
    hosts: Addresses of controller 1 and controller 2, each ``"host"`` or ``"host:port"``.
    port: Camera socket port, for hosts given without one.
    calibration: Well calibration (object or path to a saved JSON file). Needed for :meth:`scan`;
      create one with :meth:`calibrate`.
    settle_time: Seconds between switching the lights on and taking the image.
    exposure: Camera exposure set before every capture (1-999; 100 suits 96-vial
      racks). ``None`` leaves the camera's current exposure.
    timeout: Seconds to wait for a controller reply.
    empty_threshold: See :func:`decode_rack`.
    use_libdmtx: See :func:`decode_rack`.

  Example::

    scanner = ZiathExpress(calibration="express_calibration.json")
    await scanner.setup()
    result = await scanner.scan()
    print(result.barcodes())
  """

  def __init__(
    self,
    hosts: Sequence[str] = DEFAULT_HOSTS,
    port: int = DEFAULT_PORT,
    calibration: Union[ExpressCalibration, str, Path, None] = None,
    settle_time: float = 0.6,
    exposure: Optional[int] = 100,
    timeout: float = 20.0,
    empty_threshold: float = DEFAULT_EMPTY_THRESHOLD,
    use_libdmtx: Optional[bool] = None,
  ) -> None:
    if len(hosts) != 2:
      raise ValueError("The Express has two controllers; pass two hosts.")
    if isinstance(calibration, (str, Path)):
      calibration = ExpressCalibration.load(calibration)
    self.calibration: Optional[ExpressCalibration] = calibration
    if exposure is not None and not 1 <= exposure <= 999:
      raise ValueError("exposure must be between 1 and 999")
    self.settle_time = settle_time
    self.exposure = exposure
    self.timeout = timeout
    self.empty_threshold = empty_threshold
    self.use_libdmtx = use_libdmtx
    self.io = []
    for n, address in enumerate(hosts):
      host, _, host_port = address.partition(":")
      self.io.append(
        Socket(
          human_readable_device_name=f"Ziath Express controller {n + 1}",
          host=host,
          port=int(host_port) if host_port else port,
          read_timeout=timeout,
          write_timeout=timeout,
        )
      )
    self._locks = [asyncio.Lock() for _ in hosts]
    self.imager_ids: List[str] = []
    self.last_images: Optional[Dict[str, Any]] = None
    self.last_reads: List[PositionRead] = []

  async def setup(self) -> None:
    """Check both controllers answer and read their imager ids."""
    logger.warning(
      "The Ziath Express driver is new; please report scan results so this warning can be removed."
    )
    self.imager_ids = [await self.get_imager_id(n) for n in range(len(self.io))]
    logger.info("Connected to Ziath Express, imager ids %s", self.imager_ids)
    if self.calibration and self.calibration.imager_ids not in (None, self.imager_ids):
      logger.warning(
        "Well calibration was made on imagers %s but this scanner has %s; recalibrate.",
        self.calibration.imager_ids,
        self.imager_ids,
      )

  async def stop(self) -> None:
    """Switch the lights off. Connections are per command, so nothing else stays open."""
    try:
      await self.lights_off()
    except Exception:
      logger.debug("Could not switch lights off on stop", exc_info=True)

  # -- protocol -----------------------------------------------------------------------------------

  async def _command(self, controller: int, command: bytes, reply: str, size: int = 0) -> bytes:
    """Send one command on a fresh connection.

    ``reply`` is ``"none"``, ``"line"``, ``"eof"`` or ``"frame"`` (status byte + ``size`` bytes).
    """
    io = self.io[controller]
    async with self._locks[controller]:
      try:
        await io.setup()
      except OSError as exc:
        raise ZiathExpressError(
          f"Cannot reach Ziath Express controller {controller + 1}; check the scanner power and "
          f"the PC's network adapter address ({exc})"
        ) from exc
      try:
        await io.write(command)
        if reply == "none":
          return b""
        if reply == "line":
          return await io.readline()
        if reply == "eof":
          return await io.read_until_eof(timeout=5)
        status = await io.read_exact(1)
        logger.debug("Controller %d image status byte %r", controller + 1, status)
        return await io.read_exact(size)
      finally:
        await io.stop()

  async def get_imager_id(self, controller: int = 0) -> str:
    """Imager id of a controller (``0`` or ``1``), e.g. ``"D5263160:4A94F160"``."""
    return (await self._command(controller, b"d", "line")).decode("latin-1").strip()

  async def get_factory_calibration(self, controller: int = 0) -> str:
    """The controller's stored factory calibration text (not used by this driver)."""
    return (await self._command(controller, b"c", "eof")).decode("latin-1").strip()

  async def lights_on(self) -> None:
    await asyncio.gather(*(self._command(n, b"o", "none") for n in range(len(self.io))))

  async def lights_off(self) -> None:
    await asyncio.gather(*(self._command(n, b"f", "none") for n in range(len(self.io))))

  async def set_exposure(self, exposure: int) -> None:
    """Set the camera exposure on both controllers (1-999)."""
    if not 1 <= exposure <= 999:
      raise ValueError("exposure must be between 1 and 999")
    command = f"e{exposure}".ljust(4).encode("ascii")
    await asyncio.gather(*(self._command(n, command, "none") for n in range(len(self.io))))

  async def capture_images(self) -> Dict[str, Any]:
    """Light the rack and capture all four sensor images.

    Returns:
      Sensor name to 1280x960 ``uint8`` numpy array.
    """
    if self.exposure is not None:
      await self.set_exposure(self.exposure)
    await self.lights_on()
    try:
      await asyncio.sleep(self.settle_time)
      frames = await asyncio.gather(
        *(self._command(n, b"g", "frame", FRAME_BYTES) for n in range(len(self.io)))
      )
    finally:
      await self.lights_off()
    images = {}
    for n, frame in enumerate(frames):
      for plane, image in split_frame(frame).items():
        images[f"{n + 1}{plane}"] = image
    self.last_images = images
    return images

  # -- rack ---------------------------------------------------------------------------------------

  async def calibrate(self, images: Optional[Dict[str, Any]] = None) -> ExpressCalibration:
    """Fit and store the well calibration from a rack with tubes in all outer positions.

    Args:
      images: Use these sensor images instead of capturing new ones.

    Returns:
      The calibration (also stored on the driver). Save it with :meth:`ExpressCalibration.save`.
    """
    if images is None:
      images = await self.capture_images()
    loop = asyncio.get_running_loop()
    self.calibration = await loop.run_in_executor(
      None, fit_calibration, images, self.empty_threshold, self.imager_ids or None
    )
    return self.calibration

  async def scan(self, images: Optional[Dict[str, Any]] = None) -> RackScanResult:
    """Image the rack and decode all 96 positions.

    Args:
      images: Decode these sensor images instead of capturing new ones.

    Returns:
      One entry per position (A1 ... H12) with status ``OK``, ``EMPTY`` or ``NOREAD``. The Express
      has no rack barcode reader, so ``rack_barcode`` is ``None``.

    Raises:
      ZiathExpressError: If there is no well calibration.
    """
    if self.calibration is None:
      raise ZiathExpressError("No well calibration; run calibrate() or pass calibration=.")
    if images is None:
      images = await self.capture_images()
    loop = asyncio.get_running_loop()
    reads = await loop.run_in_executor(
      None, decode_rack, images, self.calibration, self.empty_threshold, None, self.use_libdmtx
    )
    self.last_reads = reads
    entries = [
      TubeScanEntry(
        position=r.position,
        barcode=(
          Barcode(data=r.code, symbology="Data Matrix", position_on_resource="bottom")
          if r.code is not None
          else None
        ),
        status=r.status,
        raw=r.code if r.code is not None else r.status,
      )
      for r in reads
    ]
    counts = {s: sum(e.status == s for e in entries) for s in ("OK", "EMPTY", "NOREAD")}
    logger.info("Ziath Express scan: %s", counts)
    return RackScanResult(rack_barcode=None, entries=entries)
