"""Parsers for the replies of a CLARIOstar on firmware 2.x.

A reply is ``[response id] + status header + payload``.  The header's first byte packs its length N
in the low nibble (N counts that byte, so N - 1 status flag bytes follow) with the refused, busy,
error and warning bits (bits 4-7).  The payload starts after the status flag bytes.  Only the
ConfirmationResponse (id 0x01) opens its payload with a device-info section: a count byte, then the
five codes (quit codes of a refused command, warning or error codes, or the busy codes, which are the
id of the command running).  Data replies carry their fields from the first payload byte.

The replies the reader shares with the VANTAstar are parsed in
``pylabrobot.bmg_labtech.protocol.responses``; the ones here are the CLARIOstar's own.  The layouts
are BMG's for the CLARIOstar (Voyager's protocol table for the reader); each parser below was
checked against replies of a CLARIOstar Plus on firmware 2.11.
"""

import dataclasses
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pylabrobot.bmg_labtech.protocol.responses import is_measurement_page, split_reply

CONFIRMATION_ID = 0x01
EEPROM_DATA_ID = 0x07
FIRMWARE_INFO_ID = 0x0A
FIRMWARE_LIMITS_ID = 0x1F


# ConfirmationResponse incubator block, after the device-info text: its length (7), the bottom and
# top temperatures (u16, 0.1 degrees C, 0 for no value), a state byte (bit 7 heating on; bits 0-1:
# 0 every target reached, 1 the bottom's not, 2 the top's not, 3 neither), the relative humidity
# (u16, 0.1 %).
_INCUBATOR_BYTES = 7
_HEATING_ON = 0x80
_TARGET_NOT_REACHED = {1: ("bottom",), 2: ("top",), 3: ("bottom", "top")}

# MeasurementDataResponse payload: its flags (bit 3: the humidity is included; bit 6: the block is
# invalid).
_MD_FLAGS = 1
_MD_HUMIDITY = 0x08
_MD_BLOCK_INVALID = 0x40
# Fixed fields before the per-channel chromatic counts.
_MD_TOTAL_VALUES = 2  # u32
_MD_VALID_VALUES = 6  # u32
_MD_OVERFLOW = 10  # u32, the count a saturated reading shows
_MD_SUB_BLOCKS = 14  # u8, the sub-blocks the block is sent in
_MD_CHANNELS = 15  # u8
# u16: the chromatics of channel 1 in bits 0-11, the spectrometer reference values in bits 12-15;
# with two channels the second channel's count follows as u16.
_MD_CHROMATICS_1 = 16
_MD_CHROMATICS_MASK = 0x0FFF
# Offsets from the wells count (u16): the well a single-well block holds (column, row; 0, 0 for a
# block of every well), its kinetic cycle (u16), the cycle's start (u32, 0.1 s), the temperature
# (u16, 0.1 degrees C), then the humidity (u16, 0.1 %) when the flags say so, and any gas
# concentrations.  The values end the payload.
_MD_WELL_COLUMN = 9
_MD_WELL_ROW = 10
_MD_CYCLE = 11
_MD_START_TIME = 15
_MD_TEMPERATURE = 19
_MD_HUMIDITY_VALUE = 21


# EEPROMDataResponse payload: data type (1), start address (u16), length (u16), the bytes.
_EE_ADDRESS = 1
_EE_LENGTH = 3
_EE_DATA = 5


@dataclass(frozen=True)
class Incubator:
  """What a ConfirmationResponse reports of the incubator.

  Attributes:
    temperatures: the bottom and top sensor readings in degrees C; None for a sensor reporting no
      value (0), as both do until monitoring or heating is started.
    heating: whether the incubator heats.
    not_reached: the sensors, "bottom" and "top", whose target is not reached; empty when every
      target is (or nothing heats).
    humidity: the relative humidity in percent; None when the reader reports none.
  """

  temperatures: Tuple[Optional[float], Optional[float]]
  heating: bool
  not_reached: Tuple[str, ...]
  humidity: Optional[float]


@dataclass(frozen=True)
class Confirmation:
  """The device-info part of a ConfirmationResponse.

  Attributes:
    codes: the five codes; their meaning follows from the header bits (see ``errors.py``).
    text: the device-info text (empty on the tested reader).
    incubator: the incubator block; None when the reply carries none.
  """

  codes: Tuple[int, int, int, int, int]
  text: str = ""
  incubator: Optional[Incubator] = None


def parse_confirmation(reply: bytes) -> Confirmation:
  """Parse a ConfirmationResponse: its codes, its device-info text and its incubator block.

  After the codes come the device-info text (NUL-terminated) and the incubator block (its length,
  7 bytes: ``_INCUBATOR_BYTES``).  The text's length varies, so the block has no fixed offset.

  Raises:
    ValueError: if ``reply`` is not a ConfirmationResponse, is shorter than its header, or its
      text has no end.
  """
  if not reply or reply[0] != CONFIRMATION_ID:
    raise ValueError(f"not a ConfirmationResponse: {reply.hex()}")
  _, _, payload = split_reply(reply)
  count = payload[0] if payload else 0
  info = payload[1 : 1 + count]
  codes = tuple(info[i] if i < len(info) else 0 for i in range(5))
  rest = payload[1 + count :]
  if not rest:
    return Confirmation(codes=codes)  # type: ignore[arg-type]
  end = rest.find(b"\x00")
  if end == -1:
    raise ValueError(f"ConfirmationResponse text has no end: {reply.hex()}")
  text = rest[:end].decode("ascii", errors="replace")
  block = rest[end + 1 :]
  incubator: Optional[Incubator] = None
  if block and block[0] >= _INCUBATOR_BYTES and len(block) >= 1 + _INCUBATOR_BYTES:
    bottom, top = (int.from_bytes(block[1 + 2 * i : 3 + 2 * i], "big") for i in range(2))
    state = block[5]
    humidity = int.from_bytes(block[6:8], "big")
    incubator = Incubator(
      temperatures=(bottom / 10 if bottom else None, top / 10 if top else None),
      heating=bool(state & _HEATING_ON),
      not_reached=_TARGET_NOT_REACHED.get(state & 0x03, ()),
      humidity=humidity / 10 if humidity else None,
    )
  return Confirmation(codes=codes, text=text, incubator=incubator)  # type: ignore[arg-type]


@dataclass
class MeasurementData:
  """A MeasurementDataResponse page: the reader's current data block of a read.

  Each page carries the whole block; ``valid_values`` counts how much of it is measured so far.
  The values are grouped by channel and chromatic, each group one value per measured well in row
  order (A1, A2, ..., B1, ...), then any calibration values (absorbance: per chromatic of channel 1
  and for channel 2, a 100% and a dark value).  A chromatic is a wavelength of an absorbance read
  or spectrum, a fluorescence chromatic, or a point of a fluorescence scan.  An absorbance spectrum
  comes as one block per well, the first with the calibration values.

  Attributes:
    total_values: values in the finished block.
    valid_values: values measured so far.
    overflow: the count a saturated reading shows.
    chromatics: chromatics per channel: absorbance reads every wavelength plus two reference
      wavelengths on channel 1 and one value on the reference channel 2; fluorescence one per
      chromatic or scan point.
    wells: measured wells in the block.
    temperature: degrees C, None when the reader did not monitor it.
    humidity: relative humidity in percent, None when the block carries none.
    values: the block's values.
    well: the (column, row), 1-based, of a single-well block; None for a block of every well.
    cycle: the kinetic cycle the block holds, from 1.
    start_time: seconds from the read's start to the cycle's start.
    sub_blocks: the sub-blocks the reader sends the block in (1: the page holds it whole).
  """

  total_values: int
  valid_values: int
  overflow: int
  chromatics: Tuple[int, ...]
  wells: int
  temperature: Optional[float]
  values: List[int] = field(default_factory=list)
  humidity: Optional[float] = None
  sub_blocks: int = 1
  well: Optional[Tuple[int, int]] = None
  cycle: int = 1
  start_time: float = 0.0

  @property
  def complete(self) -> bool:
    """Whether every value of the block is measured."""
    return self.valid_values >= self.total_values

  def group(self, index: int) -> List[int]:
    """The ``index``-th group of one value per well (channel 1's chromatics first)."""
    return self.values[index * self.wells : (index + 1) * self.wells]

  @property
  def calibration(self) -> List[int]:
    """The values after the per-well groups."""
    return self.values[sum(self.chromatics) * self.wells :]


def parse_measurement_data(reply: bytes) -> MeasurementData:
  """Parse a MeasurementDataResponse page.

  The values fill the payload to its end; the temperature, and the humidity when the flags say it
  is included, come at fixed offsets from the wells count.

  Raises:
    ValueError: if ``reply`` is not a measurement page, is truncated, or the reader marks the
      block invalid.
  """
  if not is_measurement_page(reply):
    raise ValueError(f"not a MeasurementDataResponse page: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) <= _MD_CHROMATICS_1 + 2:
    raise ValueError(f"MeasurementDataResponse too short: {reply.hex()}")
  if p[_MD_FLAGS] & _MD_BLOCK_INVALID:
    raise ValueError("the reader marks the measurement data block invalid")

  def u32(offset: int) -> int:
    """The u32 BE at ``offset`` of the payload."""
    return int.from_bytes(p[offset : offset + 4], "big")

  def u16(offset: int) -> int:
    """The u16 BE at ``offset`` of the payload."""
    return int.from_bytes(p[offset : offset + 2], "big")

  total = u32(_MD_TOTAL_VALUES)
  channels = p[_MD_CHANNELS]
  chromatics: Tuple[int, ...] = (u16(_MD_CHROMATICS_1) & _MD_CHROMATICS_MASK,)
  wells_offset = _MD_CHROMATICS_1 + 2
  if channels == 2:
    chromatics += (u16(wells_offset),)
    wells_offset += 2
  wells = u16(wells_offset)
  humidity_included = bool(p[_MD_FLAGS] & _MD_HUMIDITY)
  header_end = wells_offset + _MD_TEMPERATURE + 2 + (2 if humidity_included else 0)
  start = len(p) - 4 * total
  if start < header_end:
    raise ValueError(f"MeasurementDataResponse too short for {total} values")
  raw_temperature = u16(wells_offset + _MD_TEMPERATURE)
  raw_humidity = u16(wells_offset + _MD_HUMIDITY_VALUE) if humidity_included else 0
  column, row = p[wells_offset + _MD_WELL_COLUMN], p[wells_offset + _MD_WELL_ROW]
  return MeasurementData(
    total_values=total,
    valid_values=u32(_MD_VALID_VALUES),
    overflow=u32(_MD_OVERFLOW),
    chromatics=chromatics,
    wells=wells,
    temperature=raw_temperature / 10 if raw_temperature else None,
    humidity=raw_humidity / 10 if raw_humidity else None,
    values=[u32(start + 4 * i) for i in range(total)],
    well=(column, row) if column and row else None,
    cycle=u16(wells_offset + _MD_CYCLE),
    start_time=u32(wells_offset + _MD_START_TIME) / 10,
    sub_blocks=p[_MD_SUB_BLOCKS],
  )


# TimeDataResponse payload (the reply to RUN): TestRunTime, the run time the reader expects in s.


# Voyager reports an optical density above this, and one of a well that lets no measurable light
# through, as this.
MAXIMUM_OPTICAL_DENSITY = 3.5


def _compute_optical_density(
  sample: int, reference: int, sample_100: int, reference_100: int
) -> float:
  """OD = min(3.5, -log10((sample * reference_100) / (sample_100 * reference))), as Voyager
  computes it; 3.5 for a sample of 0.

  Raises:
    ValueError: if a 100% or the reference value is 0.
  """
  if sample_100 == 0 or reference_100 == 0:
    raise ValueError("absorbance block has a 100% value of 0")
  if reference == 0:
    raise ValueError("absorbance block has a reference value of 0")
  transmittance = (sample * reference_100) / (sample_100 * reference)
  if transmittance <= 0:
    return MAXIMUM_OPTICAL_DENSITY
  return min(MAXIMUM_OPTICAL_DENSITY, -math.log10(transmittance))


def compute_optical_densities(data: MeasurementData, wavelength_index: int = 0) -> List[float]:
  """The optical density of every well at the ``wavelength_index``-th wavelength.

  OD = min(3.5, -log10((sample * reference_100) / (sample_100 * reference))), Voyager's formula:
  the sample is the wavelength's group on channel 1, the reference the channel-2 group; the 100%
  values are the first value of their calibration pairs.  A sample of 0 gives 3.5.

  Raises:
    ValueError: if the block has no reference channel or a 100% or reference value is 0.
  """
  if len(data.chromatics) != 2:
    raise ValueError("not an absorbance block: no reference channel")
  reference_index = data.chromatics[0]
  calibration = data.calibration
  return [
    _compute_optical_density(
      sample, reference, calibration[2 * wavelength_index], calibration[2 * reference_index]
    )
    for sample, reference in zip(data.group(wavelength_index), data.group(reference_index))
  ]


def compute_spectrum_optical_densities(
  blocks: Sequence[MeasurementData], wavelengths: int
) -> List[List[float]]:
  """The optical densities of an absorbance spectrum: per block (one well each), one per
  wavelength, against the calibration values the first block carries
  (``compute_optical_densities``).

  Raises:
    ValueError: if a block is not a single-well absorbance block, the first carries no calibration
      values, or a 100% or reference value is 0.
  """
  if not blocks or len(blocks[0].chromatics) != 2:
    raise ValueError("not an absorbance spectrum: no blocks or no reference channel")
  reference_index = blocks[0].chromatics[0]
  calibration = blocks[0].calibration
  if len(calibration) < 2 * reference_index + 1:
    raise ValueError("the first block of an absorbance spectrum carries no calibration values")
  densities = []
  for block in blocks:
    if block.wells != 1 or block.chromatics != blocks[0].chromatics:
      raise ValueError("an absorbance spectrum block holds one well of the same chromatics")
    reference = block.values[reference_index]
    densities.append(
      [
        _compute_optical_density(
          block.values[i], reference, calibration[2 * i], calibration[2 * reference_index]
        )
        for i in range(wavelengths)
      ]
    )
  return densities


def parse_eeprom_data(reply: bytes) -> Tuple[int, bytes]:
  """Parse an EEPROMDataResponse: the start address and the bytes read.

  Raises:
    ValueError: if ``reply`` is not an EEPROMDataResponse or is shorter than the length it states.
  """
  if not reply or reply[0] != EEPROM_DATA_ID:
    raise ValueError(f"not an EEPROMDataResponse: {reply[:16].hex()}")
  _, _, p = split_reply(reply)
  if len(p) < _EE_DATA:
    raise ValueError(f"EEPROMDataResponse too short: {reply.hex()}")
  address = int.from_bytes(p[_EE_ADDRESS : _EE_ADDRESS + 2], "big")
  length = int.from_bytes(p[_EE_LENGTH : _EE_LENGTH + 2], "big")
  data = p[_EE_DATA : _EE_DATA + length]
  if len(data) < length:
    raise ValueError(f"EEPROMDataResponse holds {len(data)} of the {length} bytes it states")
  return address, bytes(data)


def _get_modules(payload: bytes, what: str) -> Dict[int, bytes]:
  """The modules of a module-structured payload (the hardware info and the firmware limits): each a
  module number (u8), its length (u16) and its fields, by module number.

  Raises:
    ValueError: if a module runs past the end of the payload.
  """
  modules: Dict[int, bytes] = {}
  i = 0
  while i + 3 <= len(payload):
    number = payload[i]
    length = int.from_bytes(payload[i + 1 : i + 3], "big")
    if i + 3 + length > len(payload):
      raise ValueError(f"module {number} runs past the end of the {what}")
    modules[number] = payload[i + 3 : i + 3 + length]
    i += 3 + length
  return modules


def get_reply_modules(reply: bytes, reply_id: int, what: str) -> Dict[int, bytes]:
  """The modules of a module-structured reply with id ``reply_id`` (``_get_modules``).

  Raises:
    ValueError: if ``reply`` is not that reply, or is malformed.
  """
  if not reply or reply[0] != reply_id:
    raise ValueError(f"not a {what}: {reply[:16].hex()}")
  _, _, payload = split_reply(reply)
  return _get_modules(payload, what)


@dataclass(frozen=True)
class FirmwareLimits:
  """The limits the firmware sets on a read and the incubator (FirmwareConstraintsResponse).

  A field is None when the reply has no module for it.

  Attributes:
    kinetic_windows: kinetic windows in one read.
    kinetic_points: kinetic points (cycles) in one read.
    discrete_chromatics: discrete chromatics (wavelengths) in a read's first loop.
    scan_chromatics: chromatics of a spectrum or scan.
    flashes: flashes per well.
    temperature_range: the incubator's lowest and highest target, degrees C.
    shake_speed: the fastest shaking speed per pattern, rpm.
    shake_duration_range: the shortest and longest shake, s.
    plate_size: the longest and widest plate, mm.
    plate_grid: the most columns and rows of a plate.
    gain: the highest detector gain.
  """

  kinetic_windows: Optional[int] = None
  kinetic_points: Optional[int] = None
  discrete_chromatics: Optional[int] = None
  scan_chromatics: Optional[int] = None
  flashes: Optional[int] = None
  temperature_range: Optional[Tuple[float, float]] = None
  shake_speed: Optional[Dict[str, int]] = None
  shake_duration_range: Optional[Tuple[int, int]] = None
  plate_size: Optional[Tuple[float, float]] = None
  plate_grid: Optional[Tuple[int, int]] = None
  gain: Optional[int] = None

  def to_json(self) -> Dict[str, Any]:
    """The limits as JSON values, as ``save_configuration`` writes them."""
    return dict(json.loads(json.dumps(dataclasses.asdict(self))))

  @classmethod
  def from_json(cls, fields: Dict[str, Any]) -> "FirmwareLimits":
    """Limits from the JSON values ``to_json`` wrote, with JSON's lists turned back to pairs."""

    def pair(name: str) -> Optional[Tuple[Any, Any]]:
      """The pair ``fields[name]``, or None."""
      value = fields.get(name)
      return None if value is None else (value[0], value[1])

    return cls(
      kinetic_windows=fields.get("kinetic_windows"),
      kinetic_points=fields.get("kinetic_points"),
      discrete_chromatics=fields.get("discrete_chromatics"),
      scan_chromatics=fields.get("scan_chromatics"),
      flashes=fields.get("flashes"),
      temperature_range=pair("temperature_range"),
      shake_speed=fields.get("shake_speed"),
      shake_duration_range=pair("shake_duration_range"),
      plate_size=pair("plate_size"),
      plate_grid=pair("plate_grid"),
      gain=fields.get("gain"),
    )


# FirmwareConstraintsResponse modules and the fields read from them.
_FL_RUN_MODULE = 5  # kinetic windows (low nibble), kinetic points (u16 at 1), chromatics
_FL_MEASURE_MODULE = 9  # flashes (u16)
_FL_INCUBATOR_MODULE = 14  # lowest, highest target (s16, 0.1 C)
_FL_PLATE_MODULE = 66  # length, width (u16, 0.01 mm), columns, rows (u16)
_FL_SHAKE_MODULE = 68  # positions (4 x u16), then speed codes per pattern, then min/max time
_FL_GAIN_MODULE = 113  # highest gain (u16)
# The shaking patterns of the shake module's speed codes, in its order (orbital, linear, double
# orbital, then three Voyager does not offer), and how a speed code becomes rpm.
_FL_SHAKE_PATTERNS = ("orbital", "linear", "double_orbital")


def parse_firmware_limits(reply: bytes) -> FirmwareLimits:
  """Parse a FirmwareConstraintsResponse (``05 1e`` request) into the limits a driver checks.

  Raises:
    ValueError: if ``reply`` is not a FirmwareConstraintsResponse, is malformed, or a module read
      is shorter than its fields.
  """
  modules = get_reply_modules(reply, FIRMWARE_LIMITS_ID, "FirmwareConstraintsResponse")

  def module(number: int, length: int) -> Optional[bytes]:
    """Module ``number``, checked to hold ``length`` bytes; None when missing."""
    data = modules.get(number)
    if data is not None and len(data) < length:
      raise ValueError(f"firmware limits module {number} is {len(data)} bytes, under {length}")
    return data

  def u16(data: bytes, offset: int, signed: bool = False) -> int:
    """The u16 BE at ``offset`` of ``data``."""
    return int.from_bytes(data[offset : offset + 2], "big", signed=signed)

  run = module(_FL_RUN_MODULE, 10)
  measure = module(_FL_MEASURE_MODULE, 2)
  incubator = module(_FL_INCUBATOR_MODULE, 4)
  plate = module(_FL_PLATE_MODULE, 8)
  shake = module(_FL_SHAKE_MODULE, 18)
  gain = module(_FL_GAIN_MODULE, 2)
  return FirmwareLimits(
    kinetic_windows=run[0] & 0x0F if run is not None else None,
    kinetic_points=u16(run, 1) if run is not None else None,
    discrete_chromatics=run[7] & 0x0F if run is not None else None,
    scan_chromatics=u16(run, 8) if run is not None else None,
    flashes=u16(measure, 0) if measure is not None else None,
    temperature_range=(
      (u16(incubator, 0, signed=True) / 10, u16(incubator, 2, signed=True) / 10)
      if incubator is not None
      else None
    ),
    shake_speed=(
      {name: (shake[8 + i] + 1) * 100 for i, name in enumerate(_FL_SHAKE_PATTERNS)}
      if shake is not None
      else None
    ),
    shake_duration_range=(u16(shake, 14), u16(shake, 16)) if shake is not None else None,
    plate_size=(u16(plate, 0) / 100, u16(plate, 2) / 100) if plate is not None else None,
    plate_grid=(u16(plate, 4), u16(plate, 6)) if plate is not None else None,
    gain=u16(gain, 0) if gain is not None else None,
  )
