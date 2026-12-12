"""Parsers for VANTAstar replies.

A reply is ``[response id] + status header + payload``.  The header's first byte packs its length N
in the low nibble (N counts that byte, so N - 1 status flag bytes follow) with the refused, busy,
error and warning bits (bits 4-7).  The payload starts after the status flag bytes.  Only the
ConfirmationResponse (id 0x01) opens its payload with a device-info section: a count byte, then the
five codes (quit codes of a refused command, warning or error codes, or the busy codes, which are the
id of the command running).  Data replies carry their fields from the first payload byte.

The replies the VANTAstar shares with BMG's other readers on its platform are parsed in
``pylabrobot.bmg_labtech.protocol.responses``; the ones here are the VANTAstar's own.  The layouts
below hold for firmware 1.11 and 1.12.
"""

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from pylabrobot.bmg_labtech.protocol.responses import GainFocus as GainFocus
from pylabrobot.bmg_labtech.protocol.responses import is_measurement_page, split_reply

CONFIRMATION_ID = 0x01

# Fixed fields before the per-channel chromatic counts.
_MD_TOTAL_VALUES = 2  # u32
_MD_VALID_VALUES = 6  # u32
_MD_OVERFLOW = 10  # u32, the count a saturated reading shows
_MD_CHANNELS = 15  # u8
# u16: the chromatics of channel 1 in bits 0-11, the spectrometer reference values in bits 12-15;
# with two channels the second channel's count follows as u16.
_MD_CHROMATICS_1 = 16
_MD_CHROMATICS_MASK = 0x0FFF
# Offsets from the wells count (u16): the well a single-well block holds (column, row; 0, 0 for a
# block of every well), its kinetic cycle (u16), the cycle's start (u32, 0.1 s), then the
# temperature (u16) and a block counter (u16) before the values.
_MD_WELL_COLUMN = 9
_MD_WELL_ROW = 10
_MD_CYCLE = 11
_MD_START_TIME = 15
_MD_VALUES = 23


@dataclass(frozen=True)
class Confirmation:
  """The device-info part of a ConfirmationResponse.

  Attributes:
    codes: the five codes; their meaning follows from the header bits (see ``errors.py``).
    temperatures: the three incubator sensor readings in degrees C, None when the reply carries
      none or the reader reports 0 (as it does for a moment after a temperature command).  The
      first is the one Voyager displays.
  """

  codes: Tuple[int, int, int, int, int]
  temperatures: Optional[Tuple[float, float, float]] = None


def parse_confirmation(reply: bytes) -> Confirmation:
  """Parse a ConfirmationResponse's codes and incubator temperatures.

  After the codes come a byte (observed 0) and the incubator block: its length (9), three u16
  temperatures in 0.1 degrees C, then three bytes not decoded here.

  Raises:
    ValueError: if ``reply`` is not a ConfirmationResponse or is shorter than its header.
  """
  if not reply or reply[0] != CONFIRMATION_ID:
    raise ValueError(f"not a ConfirmationResponse: {reply.hex()}")
  _, _, payload = split_reply(reply)
  count = payload[0] if payload else 0
  info = payload[1 : 1 + count]
  codes = tuple(info[i] if i < len(info) else 0 for i in range(5))
  temperatures: Optional[Tuple[float, float, float]] = None
  incubator = payload[1 + count + 1 :]
  if len(incubator) >= 7 and incubator[0] >= 6:
    raw = [int.from_bytes(incubator[1 + 2 * i : 3 + 2 * i], "big") for i in range(3)]
    if any(raw):
      temperatures = (raw[0] / 10, raw[1] / 10, raw[2] / 10)
  return Confirmation(codes=codes, temperatures=temperatures)  # type: ignore[arg-type]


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
    values: the block's values.
    well: the (column, row), 1-based, of a single-well block; None for a block of every well.
    cycle: the kinetic cycle the block holds, from 1.
    start_time: seconds from the read's start to the cycle's start.
  """

  total_values: int
  valid_values: int
  overflow: int
  chromatics: Tuple[int, ...]
  wells: int
  temperature: Optional[float]
  values: List[int] = field(default_factory=list)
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

  The values fill the payload to its end; the temperature (u16, 0.1 degrees C) is the field four
  bytes before them.

  Raises:
    ValueError: if ``reply`` is not a measurement page or is truncated.
  """
  if not is_measurement_page(reply):
    raise ValueError(f"not a MeasurementDataResponse page: {reply[:16].hex()}")
  _, _, p = split_reply(reply)

  def u32(offset: int) -> int:
    """The u32 BE at ``offset`` of the payload."""
    return int.from_bytes(p[offset : offset + 4], "big")

  total = u32(_MD_TOTAL_VALUES)
  channels = p[_MD_CHANNELS]
  chromatics_1 = int.from_bytes(p[_MD_CHROMATICS_1 : _MD_CHROMATICS_1 + 2], "big")
  chromatics: Tuple[int, ...] = (chromatics_1 & _MD_CHROMATICS_MASK,)
  wells_offset = _MD_CHROMATICS_1 + 2
  if channels == 2:
    chromatics += (int.from_bytes(p[wells_offset : wells_offset + 2], "big"),)
    wells_offset += 2
  wells = int.from_bytes(p[wells_offset : wells_offset + 2], "big")
  start = len(p) - 4 * total
  if start < wells_offset + _MD_VALUES:
    raise ValueError(f"MeasurementDataResponse too short for {total} values")
  raw_temperature = int.from_bytes(p[start - 4 : start - 2], "big")
  column, row = p[wells_offset + _MD_WELL_COLUMN], p[wells_offset + _MD_WELL_ROW]
  return MeasurementData(
    total_values=total,
    valid_values=u32(_MD_VALID_VALUES),
    overflow=u32(_MD_OVERFLOW),
    chromatics=chromatics,
    wells=wells,
    temperature=raw_temperature / 10 if raw_temperature else None,
    values=[u32(start + 4 * i) for i in range(total)],
    well=(column, row) if column and row else None,
    cycle=int.from_bytes(p[wells_offset + _MD_CYCLE : wells_offset + _MD_CYCLE + 2], "big"),
    start_time=u32(wells_offset + _MD_START_TIME) / 10,
  )


def _compute_optical_density(
  sample: int, reference: int, sample_100: int, reference_100: int
) -> float:
  """OD = -log10((sample / sample_100) * (reference_100 / reference)); infinity for a sample of 0.

  Raises:
    ValueError: if a 100% or the reference value is 0.
  """
  if sample_100 == 0 or reference_100 == 0:
    raise ValueError("absorbance block has a 100% value of 0")
  if reference == 0:
    raise ValueError("absorbance block has a reference value of 0")
  transmittance = (sample / sample_100) * (reference_100 / reference)
  return math.inf if transmittance <= 0 else -math.log10(transmittance)


def compute_optical_densities(data: MeasurementData, wavelength_index: int = 0) -> List[float]:
  """The optical density of every well at the ``wavelength_index``-th wavelength.

  OD = -log10((sample / sample_100) * (reference_100 / reference)): the sample is the wavelength's
  group on channel 1, the reference the channel-2 group; the 100% values are the first value of
  their calibration pairs.  A sample of 0 gives infinity.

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
