"""Plate reads of the CFX Opus: the instrument's ``ReadNNNNN.Plateread`` files.

The instrument writes one file per plate read into its run folder. The file is an index-content
container: the field values back to back, then ``ICFF``, then one index entry per field (name,
offset, size, flag), then the index offset and the entry size as two little-endian int32.
Integer and float fields are big-endian; the two data arrays are a little-endian int32 count
followed by little-endian float32 values.

Data layout: 6 channels x (rows + 1) x columns positions x k values, channel-major, where the
extra last row is the scanner's reference row and k is 1 (average), 2 (average, standard
deviation) or 4 (average, standard deviation, minimum, maximum). Channels are in the
application's order: channels 1 to 5, then the FRET channel.
"""

import email.utils
import re
import struct
from dataclasses import dataclass
from datetime import datetime
from typing import (
  Callable,
  Dict,
  Iterator,
  Literal,
  Mapping,
  Optional,
  Tuple,
  Type,
  TypeVar,
  Union,
)

from pylabrobot.lib.fluorescence import FluorescenceResult

CHANNELS = 6


@dataclass(frozen=True)
class Passband:
  """A filter passband, from ``low`` to ``high`` nm."""

  low: float
  high: float

  @property
  def center(self) -> float:
    """The middle of the passband, in nm."""
    return (self.low + self.high) / 2

  @property
  def width(self) -> float:
    """The width of the passband, in nm."""
    return self.high - self.low


@dataclass(frozen=True)
class ChannelFilters:
  """The excitation and detection passbands of a channel; None where Bio-Rad publishes none."""

  excitation: Optional[Passband]
  detection: Optional[Passband]


# From Bio-Rad Bulletin 7279, CFX Opus Real-Time PCR Systems. Channel 6 is the FRET channel.
CHANNEL_FILTERS: Dict[int, ChannelFilters] = {
  1: ChannelFilters(Passband(450, 490), Passband(515, 530)),
  2: ChannelFilters(Passband(515, 535), Passband(560, 580)),
  3: ChannelFilters(Passband(560, 590), Passband(610, 650)),
  4: ChannelFilters(Passband(620, 650), Passband(675, 690)),
  5: ChannelFilters(Passband(672, 684), Passband(705, 730)),
  6: ChannelFilters(None, None),
}

FieldValue = Union[int, float, str, Tuple[float, ...]]

_MAGIC = b"ICFF"
_TRAILER = struct.Struct("<ii")  # index offset, index entry size
_ENTRY_TAIL = struct.Struct("<iiB")  # value offset, value size, flag; after the name
_INTEGER_FIELDS = (
  "PRFILEVERSION PLATEREADVERSION CRC SCANMODE RETRIEVALTYPE SCANINDEX STEPIDENTIFICATION STEP "
  "CYCLE ERRORNUMBER FANSTATE FANOFFTEMP FANONTEMP LIDSTATE LIDFORCE LIDPOSITION CHANNELMASK "
  "NUMBERCOLUMNS NUMBERROWS DELTATIME LEDCURRENT01 LEDCURRENT02 LEDCURRENT03 LEDCURRENT04 "
  "LEDCURRENT05 LEDCURRENT06"
).split()
_FLOAT_FIELDS = "BLOCKTEMP AMBIENTTEMP SHUTTLETEMP SAMPLETEMP LIDTEMP".split()
# Values per well and channel, by the file's RETRIEVALTYPE.
_VALUES_PER_WELL = {1: 1, 2: 2, 3: 4}
# A plate read downloaded from the instrument was not made inside a `run_cycles` cycle.
_NO_CYCLE = {"run_start_timestamp": None, "cycle": None, "due_timestamp": None}


def _integer(value: bytes) -> int:
  """A field value as a big-endian int32."""
  return int(struct.unpack(">i", value)[0])


def _number(value: bytes) -> float:
  """A field value as a big-endian float32."""
  return float(struct.unpack(">f", value)[0])


def _floats(value: bytes) -> Tuple[float, ...]:
  """A data array: a little-endian int32 count, then that many little-endian float32 values.

  Raises:
    ValueError: if the value's size does not fit its count.
  """
  (count,) = struct.unpack_from("<i", value)
  if len(value) != 4 + 4 * count:
    raise ValueError(f"a data array of {len(value)} bytes cannot hold {count} floats")
  return struct.unpack_from(f"<{count}f", value, 4)


def _text(value: bytes) -> str:
  """A field value as text, up to its first NUL."""
  return value.split(b"\0", 1)[0].decode("ascii", errors="replace")


_DECODERS: Dict[str, Callable[[bytes], FieldValue]] = {
  **{name: _integer for name in _INTEGER_FIELDS},
  **{name: _number for name in _FLOAT_FIELDS},
  "WELLDATA": _floats,
  "DARKDATA": _floats,
}


def _index_entries(data: bytes) -> Iterator[Tuple[str, bytes]]:
  """The name and raw value of each field, in index order.

  Raises:
    ValueError: if ``data`` is not a well-formed container.
  """
  if len(data) < 12:
    raise ValueError("file too short for an index-content container")
  index, entry_size = _TRAILER.unpack_from(data, len(data) - _TRAILER.size)
  name_size = entry_size - _ENTRY_TAIL.size
  if not 0 <= index <= len(data) - 12 or data[index : index + 4] != _MAGIC or name_size <= 0:
    raise ValueError("not an index-content container")
  first, end = index + len(_MAGIC), len(data) - _TRAILER.size
  if (end - first) % entry_size:
    raise ValueError("the index of the container is not a whole number of entries")
  for start in range(first, end, entry_size):
    name = _text(data[start : start + name_size])
    offset, size, _flag = _ENTRY_TAIL.unpack_from(data, start + name_size)
    value = data[offset : offset + size]
    if len(value) != size:
      raise ValueError(f"field {name} runs past the end of the file")
    yield name, value


def parse_container(data: bytes) -> Dict[str, FieldValue]:
  """The fields of an index-content container, decoded by name.

  Integers become ``int``, floats ``float``, the data arrays ``tuple`` of float, everything else
  ``str``.

  Raises:
    ValueError: if ``data`` is not a well-formed container.
  """
  return {name: _DECODERS.get(name, _text)(value) for name, value in _index_entries(data)}


T = TypeVar("T", int, float, str, tuple)


@dataclass(frozen=True)
class _Fields:
  """The decoded fields of a plate read, read by name and type."""

  values: Mapping[str, FieldValue]

  def get(self, name: str, kind: Type[T]) -> T:
    """The field ``name``, which must hold a ``kind``.

    Raises:
      ValueError: if the field is missing or holds another type.
    """
    value = self.values.get(name)
    if not isinstance(value, kind):
      raise ValueError(f"plate read has no valid field {name}")
    return value


def _well_name(row: int, column: int) -> str:
  """The name of the well at ``row`` and ``column``, both from 0: ``A1`` at (0, 0)."""
  return f"{chr(ord('A') + row)}{column + 1}"


@dataclass(frozen=True)
class _Scan:
  """The data arrays of a plate read, and the plate geometry they are laid out in.

  Attributes:
    values: WELLDATA, channel-major.
    dark_values: DARKDATA, ``values_per_well`` values per channel.
    columns: plate columns.
    rows: plate rows plus the reference row, which is last.
    values_per_well: values per well and channel.
  """

  values: Tuple[float, ...]
  dark_values: Tuple[float, ...]
  columns: int
  rows: int
  values_per_well: int

  @classmethod
  def from_fields(cls, fields: _Fields) -> "_Scan":
    """The scan of a plate read, checked against its geometry.

    Raises:
      ValueError: for an unknown retrieval type or data that does not fit the geometry.
    """
    retrieval = fields.get("RETRIEVALTYPE", int)
    if retrieval not in _VALUES_PER_WELL:
      raise ValueError(f"unknown retrieval type {retrieval}")
    scan = cls(
      values=fields.get("WELLDATA", tuple),
      dark_values=fields.get("DARKDATA", tuple),
      columns=fields.get("NUMBERCOLUMNS", int),
      rows=fields.get("NUMBERROWS", int),
      values_per_well=_VALUES_PER_WELL[retrieval],
    )
    shape = (CHANNELS, scan.rows, scan.columns, scan.values_per_well)
    if len(scan.values) != CHANNELS * scan.rows * scan.columns * scan.values_per_well:
      raise ValueError(f"{len(scan.values)} values do not fit {' x '.join(map(str, shape))}")
    return scan

  def average(self, channel: int, row: int, column: int) -> float:
    """The average counts of a channel at a plate position."""
    position = (channel - 1) * self.rows * self.columns + row * self.columns + column
    return self.values[position * self.values_per_well]

  def wells(self, channel: int) -> Dict[str, float]:
    """The average counts of a channel in each well, keyed by well name."""
    return {
      _well_name(row, column): self.average(channel, row, column)
      for row in range(self.rows - 1)
      for column in range(self.columns)
    }

  def reference(self, channel: int) -> Tuple[float, ...]:
    """The average counts of a channel along the reference row."""
    return tuple(self.average(channel, self.rows - 1, column) for column in range(self.columns))

  def dark(self, channel: int) -> Tuple[float, ...]:
    """The dark values of a channel."""
    start = (channel - 1) * self.values_per_well
    return self.dark_values[start : start + self.values_per_well]


@dataclass(frozen=True)
class CFXOpusPlateRead:
  """One plate read.

  Attributes:
    results: one fluorescence result per measured channel, in channel order, holding the average
      counts of each well.
    channels: the measured channels, 1 to 6 (6 is FRET), in the order of ``results``.
    cycle: the cycle the read was made in, from 1.
    step: the temperature step the read follows, counted from 0.
    scan_mode: ``"step_and_repeat"`` for an all-channel read, ``"fly_over"`` for a fast one.
    block_temperature: block temperature in °C at the read.
    sample_temperature: calculated sample temperature in °C at the read.
    lid_temperature: lid temperature in °C at the read.
    timestamp: when the instrument recorded the read.
    reference: average counts of the scanner's reference row for each measured channel.
    dark: the dark values of each measured channel.
  """

  results: Tuple[FluorescenceResult, ...]
  channels: Tuple[int, ...]
  cycle: int
  step: int
  scan_mode: Literal["step_and_repeat", "fly_over"]
  block_temperature: float
  sample_temperature: float
  lid_temperature: float
  timestamp: datetime
  reference: Mapping[int, Tuple[float, ...]]
  dark: Mapping[int, Tuple[float, ...]]


def _center(passband: Optional[Passband]) -> Optional[float]:
  """The middle of ``passband`` in nm, None without one."""
  return passband.center if passband else None


def _width(passband: Optional[Passband]) -> Optional[float]:
  """The width of ``passband`` in nm, None without one."""
  return passband.width if passband else None


def _fluorescence_result(
  scan: _Scan, channel: int, temperature: float, timestamp: datetime
) -> FluorescenceResult:
  """The well averages of one channel as a fluorescence result."""
  filters = CHANNEL_FILTERS[channel]
  return FluorescenceResult(
    data=scan.wells(channel),
    excitation_wavelength=_center(filters.excitation),
    excitation_bandwidth=_width(filters.excitation),
    emission_wavelength=_center(filters.detection),
    emission_bandwidth=_width(filters.detection),
    temperature=temperature,
    start_timestamp=timestamp,
    end_timestamp=timestamp,
    current_cycle=dict(_NO_CYCLE),
  )


def parse_plate_read(data: bytes) -> CFXOpusPlateRead:
  """Decode the bytes of a ``.Plateread`` file.

  Raises:
    ValueError: if the file is malformed or its data does not match its geometry.
  """
  fields = _Fields(parse_container(data))
  if fields.get("PLATEREADVERSION", int) != 2:
    raise ValueError("plate read is not in application channel order (PLATEREADVERSION 2)")
  scan = _Scan.from_fields(fields)
  mask = fields.get("CHANNELMASK", int)
  channels = tuple(channel for channel in range(1, CHANNELS + 1) if mask & 1 << (channel - 1))
  timestamp = email.utils.parsedate_to_datetime(fields.get("DATETIME", str))
  temperature = fields.get("SAMPLETEMP", float)
  return CFXOpusPlateRead(
    results=tuple(_fluorescence_result(scan, c, temperature, timestamp) for c in channels),
    channels=channels,
    cycle=fields.get("CYCLE", int),
    step=fields.get("STEP", int),
    scan_mode="fly_over" if fields.get("SCANMODE", int) == 1 else "step_and_repeat",
    block_temperature=fields.get("BLOCKTEMP", float),
    sample_temperature=temperature,
    lid_temperature=fields.get("LIDTEMP", float),
    timestamp=timestamp,
    reference={channel: scan.reference(channel) for channel in channels},
    dark={channel: scan.dark(channel) for channel in channels},
  )


def plate_read_number(name: str) -> Optional[int]:
  """The read number of a ``ReadNNNNN.Plateread`` file name, None for any other file."""
  match = re.fullmatch(r"Read(\d+)\.Plateread", name)
  return int(match.group(1)) if match else None
