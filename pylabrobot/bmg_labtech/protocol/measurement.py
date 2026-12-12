"""RUN encodings BMG's VANTAstar-platform readers share (the VANTAstar and the CLARIOstar on
firmware 2.x): the plate, its wells, the reading order, the well scan and the fluorescence
monochromator, as Voyager builds them."""

from dataclasses import dataclass, replace
from typing import List, Literal, Optional, Sequence, Tuple

from pylabrobot.resources import CrossSectionType, Plate, Well

# Slits Voyager sets in a fluorescence scan: 2 on the scanned side, 3 on the fixed one.
_SCANNED_SLIT = 2
_FIXED_SLIT = 3

ScanSide = Literal["excitation", "emission"]
WellScan = Literal["point", "orbital", "spiral", "matrix"]
Corner = Literal["top_left", "top_right", "bottom_left", "bottom_right"]
ReadingDirection = Literal["column_major", "row_major"]

# WellScanningMode values (RUN and GainPlateCommand): a point read, orbital, spiral.  Voyager's
# matrix scans (1 standard, 2 user defined) are not supported here.
WELL_SCAN_MODES = {"point": 0, "orbital": 3, "spiral": 4}
# RUN reading-mode bits, as Voyager sets them for its reading directions: column by column, start at
# the right column, start at the bottom row, every row or column in one direction.
_COLUMN_WISE = 0x08
_START_AT_RIGHT_COLUMN = 0x20
_START_AT_BOTTOM_ROW = 0x40
_UNIDIRECTIONAL = 0x80
CORNERS = ("top_left", "top_right", "bottom_left", "bottom_right")
READING_DIRECTIONS = ("column_major", "row_major")


@dataclass(frozen=True)
class PlateGeometry:
  """A plate as the reader sees it, in mm: its size, the centres of its first and last well (from
  the plate's left and back edges), its grid, and its well size (a round well's diameter, a square
  well's width) and shape (0 round, 1 square, as Voyager sends them)."""

  length: float
  width: float
  first_x: float
  first_y: float
  last_x: float
  last_y: float
  columns: int
  rows: int
  well_size: float
  well_shape: int = 0


# Voyager's "STANDARD 96" plate definition.
STANDARD_96 = PlateGeometry(
  length=127.76,
  width=85.48,
  first_x=14.38,
  first_y=11.24,
  last_x=113.38,
  last_y=74.24,
  columns=12,
  rows=8,
  well_size=6.58,
)


@dataclass(frozen=True)
class MonochromatorSettings:
  """The monochromator of one fluorescence chromatic: band edges and dichroic in nm, slit
  positions as the reader numbers them (excitation 3 = 1.0 mm, emission 4 = 2.0 mm, the slits
  BMG's filter software sets for fluorescence)."""

  excitation_lower: float
  excitation_upper: float
  dichroic: float
  emission_lower: float
  emission_upper: float
  excitation_slit: int = 3
  emission_slit: int = 4


# Voyager's luminescence optics with no filter, as BMG's filter software returns them: raw value 1
# for the dichroic and both emission edges, the LUM lens (6) in the emission slit, excitation
# unused.
LUMINESCENCE_NO_FILTER = MonochromatorSettings(
  excitation_lower=0,
  excitation_upper=0,
  dichroic=0.1,
  emission_lower=0.1,
  emission_upper=0.1,
  excitation_slit=0,
  emission_slit=6,
)


def compute_monochromator_settings(
  excitation_wavelength: float,
  excitation_bandwidth: float,
  emission_wavelength: float,
  emission_bandwidth: float,
  dichroic: Optional[float] = None,
) -> MonochromatorSettings:
  """Nominal band edges (centre +/- bandwidth / 2) and, by default, the dichroic Voyager sets
  automatically: midway between the excitation's upper and the emission's lower nominal edge, in
  0.1 nm (rounded half to even).

  Voyager computes the band edges with BMG's filter software, which narrows them symmetrically by
  an amount that depends on the wavelength, the bandwidth and the slit: for excitation 365/8 and
  emission 400/10 it sends 362.9-367.1 and 397.8-402.2 nm, where the nominal edges are 361-369 and
  395-405 nm.  Pass ``MonochromatorSettings`` directly to read with Voyager's edges.
  """
  excitation_upper = excitation_wavelength + excitation_bandwidth / 2
  emission_lower = emission_wavelength - emission_bandwidth / 2
  return MonochromatorSettings(
    excitation_lower=excitation_wavelength - excitation_bandwidth / 2,
    excitation_upper=excitation_upper,
    dichroic=(excitation_upper + emission_lower) / 2 if dichroic is None else dichroic,
    emission_lower=emission_lower,
    emission_upper=emission_wavelength + emission_bandwidth / 2,
  )


def compute_scan_monochromators(
  scan: ScanSide,
  start_wavelength: float,
  end_wavelength: float,
  fixed_wavelength: float,
  *,
  excitation_bandwidth: float,
  emission_bandwidth: float,
  dichroic: Optional[float] = None,
) -> Tuple[MonochromatorSettings, MonochromatorSettings]:
  """The monochromator settings of a fluorescence scan's first and last point: nominal band edges,
  the dichroic as ``compute_monochromator_settings`` sets it for each point unless given, and the
  slits Voyager sets in a scan (2 on the scanned side, 3 on the fixed one).

  Args:
    scan: the scanned side; the other stays at ``fixed_wavelength``.
    start_wavelength: the first point's wavelength in nm.
    end_wavelength: the last point's wavelength in nm.
    fixed_wavelength: nm.
    excitation_bandwidth: nm.
    emission_bandwidth: nm.
    dichroic: nm for every point; None to compute it per point.
  """
  points = []
  for wavelength in (start_wavelength, end_wavelength):
    excitation, emission = (
      (wavelength, fixed_wavelength) if scan == "excitation" else (fixed_wavelength, wavelength)
    )
    settings = compute_monochromator_settings(
      excitation, excitation_bandwidth, emission, emission_bandwidth, dichroic
    )
    points.append(
      replace(
        settings,
        excitation_slit=_SCANNED_SLIT if scan == "excitation" else _FIXED_SLIT,
        emission_slit=_SCANNED_SLIT if scan == "emission" else _FIXED_SLIT,
      )
    )
  return points[0], points[1]


def encode_well_scan(well_scan: WellScan, scan_diameter: int) -> bytes:
  """The RUN well scanning fields: the mode, then for an orbital or spiral scan the matrix width (0)
  and the diameter in mm; a point read is mode 0 alone.

  Raises:
    ValueError: if the well scan is not point, orbital or spiral, or the diameter not 1-255 mm.
  """
  if well_scan not in WELL_SCAN_MODES:
    raise ValueError(f"well_scan must be one of {list(WELL_SCAN_MODES)}, got {well_scan!r}")
  if well_scan == "point":
    return b"\x00"
  if not 1 <= scan_diameter <= 0xFF:
    raise ValueError(f"scan_diameter must be 1-255 mm, got {scan_diameter}")
  return bytes([WELL_SCAN_MODES[well_scan], 0, scan_diameter])


def encode_reading_mode(
  corner: Corner, reading_direction: ReadingDirection, bidirectional: bool
) -> int:
  """The RUN reading-mode bits of a reading order, as Voyager sets them for its reading directions;
  the default (top left, row by row, meander) sets none.

  Raises:
    ValueError: if the corner or the direction is unknown.
  """
  if corner not in CORNERS:
    raise ValueError(f"corner must be one of {list(CORNERS)}, got {corner!r}")
  if reading_direction not in READING_DIRECTIONS:
    raise ValueError(f"reading_direction must be one of {list(READING_DIRECTIONS)}")
  return (
    (_COLUMN_WISE if reading_direction == "column_major" else 0)
    | (_START_AT_RIGHT_COLUMN if corner in ("top_right", "bottom_right") else 0)
    | (_START_AT_BOTTOM_ROW if corner in ("bottom_left", "bottom_right") else 0)
    | (0 if bidirectional else _UNIDIRECTIONAL)
  )


def encode_tenth_nm(wavelength: float) -> bytes:
  """A wavelength in nm as u16 BE in 0.1 nm."""
  return round(wavelength * 10).to_bytes(2, "big")


def encode_hundredth_mm(length: float) -> bytes:
  """A length in mm as u16 BE in 0.01 mm."""
  return round(length * 100).to_bytes(2, "big")


def encode_focal_height(focal_height: float) -> bytes:
  """A focal height in mm as the reader takes it: 0.01 mm units, in Voyager's 0.1 mm steps."""
  return (round(focal_height * 10) * 10).to_bytes(2, "big")


def encode_monochromator(settings: MonochromatorSettings) -> bytes:
  """The 14-byte monochromator block: excitation short-pass (upper edge) and long-pass (lower edge),
  dichroic, emission short-pass and long-pass, in 0.1 nm, then the emission and excitation slit."""
  return (
    encode_tenth_nm(settings.excitation_upper)
    + encode_tenth_nm(settings.excitation_lower)
    + encode_tenth_nm(settings.dichroic)
    + encode_tenth_nm(settings.emission_upper)
    + encode_tenth_nm(settings.emission_lower)
    + settings.emission_slit.to_bytes(2, "big")
    + settings.excitation_slit.to_bytes(2, "big")
  )


def encode_plate_geometry(geometry: PlateGeometry) -> bytes:
  """The 17-byte plate block: lengths in 0.01 mm, columns, rows, well size, well shape."""
  return (
    b"".join(
      encode_hundredth_mm(v)
      for v in (
        geometry.length,
        geometry.width,
        geometry.first_x,
        geometry.first_y,
        geometry.last_x,
        geometry.last_y,
      )
    )
    + bytes([geometry.columns, geometry.rows])
    + encode_hundredth_mm(geometry.well_size)
    + bytes([geometry.well_shape])
  )


def encode_well_mask(
  columns: int, rows: int, wells: Optional[Sequence[Tuple[int, int]]] = None
) -> bytes:
  """The 48-byte well mask.  ``wells`` are 0-based (row, column) pairs; None selects all wells.
  Bit = row * columns + column, most significant bit first.

  Raises:
    ValueError: if the plate has more than 384 wells.
  """
  if columns * rows > 8 * 48:
    raise ValueError(f"the well mask holds up to 384 wells, the plate has {columns * rows}")
  selected = None if wells is None else set(wells)
  mask = bytearray(48)
  for r in range(rows):
    for c in range(columns):
      if selected is None or (r, c) in selected:
        bit = r * columns + c
        mask[bit // 8] |= 0x80 >> (bit % 8)
  return bytes(mask)


def get_plate_geometry(plate: Plate) -> PlateGeometry:
  """The reader's view of ``plate``: well centres from the plate's left and back edges.

  Raises:
    ValueError: if the plate's wells have no location.
  """
  items = plate.get_all_items()
  first, last = items[0], items[-1]
  if first.location is None or last.location is None:
    raise ValueError(f"the wells of {plate.name} have no location")
  first_center = first.location + first.center()
  last_center = last.location + last.center()
  return PlateGeometry(
    length=plate.get_size_x(),
    width=plate.get_size_y(),
    first_x=first_center.x,
    first_y=plate.get_size_y() - first_center.y,
    last_x=last_center.x,
    last_y=plate.get_size_y() - last_center.y,
    columns=plate.num_items_x,
    rows=plate.num_items_y,
    well_size=min(first.get_size_x(), first.get_size_y()),
    well_shape=1 if first.cross_section_type == CrossSectionType.RECTANGLE else 0,
  )


def get_measured_wells(plate: Plate, wells: Optional[Sequence[Well]]) -> List[Tuple[int, int]]:
  """The (row, column) of each measured well, in the reader's data order: row by row.

  Raises:
    ValueError: if a well is not on ``plate``.
  """
  rows = plate.num_items_y
  index = {id(w): i for i, w in enumerate(plate.get_all_items())}  # items are column by column
  if wells is None:
    positions = [(i % rows, i // rows) for i in range(len(index))]
  else:
    unknown = [w.name for w in wells if id(w) not in index]
    if unknown:
      raise ValueError(f"{plate.name} has no wells {unknown}")
    positions = [(index[id(w)] % rows, index[id(w)] // rows) for w in wells]
  return sorted(set(positions))


def get_well_identifier(row: int, column: int) -> str:
  """The well identifier of a 0-based row and column, e.g. ``"B3"``."""
  return f"{chr(ord('A') + row)}{column + 1}"
